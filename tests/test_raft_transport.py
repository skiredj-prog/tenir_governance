"""Mutual authentication between Raft members, seen from the outside.

One real member runs; the test plays strangers, impostors and members that
break the protocol, with a TLS client written by hand. After each attempt the
member must still run, say why it closed the connection, and accept an honest
peer.
"""
import functools
import json
import os
import pickle
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

import pytest

pytest.importorskip("pysyncobj")
pytest.importorskip("cryptography")

from raft_pki import Authority, ClusterPKI, fingerprint

from tenir_governance.operations import raft_backend, raft_transport
from tenir_governance.operations.raft_backend import RaftConsensusBackend, _RaftStateMachine
from tenir_governance.operations.raft_codec import MAX_FRAME_BYTES, MAX_HELLO_BYTES, encode_frame
from tenir_governance.operations.raft_engine import RaftUnavailable
from tenir_governance.operations.raft_transport import (
    RaftCredentialsError, TLSTransport, raft_node_uri,
)

STORE = "ab" * 16


@pytest.fixture(autouse=True)
def _explicit_raft_test_scope(monkeypatch):
    monkeypatch.setenv("TENIR_ENV", "test")
    for name in ("ENVIRONMENT", "HOST_SCOPE", "TENIR_HOST_SCOPE"):
        monkeypatch.delenv(name, raising=False)


def _free_addresses(count):
    sockets = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
    addresses = sorted(f"127.0.0.1:{item.getsockname()[1]}" for item in sockets)
    for item in sockets:
        item.close()
    return addresses


def _until(condition, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


def _dial(address, credentials=None, *, alpn=raft_transport.PROTOCOL_V1, version=None):
    """Open a TLS connection to a member with any credentials, or none."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    if version is not None:
        context.maximum_version = version
    if alpn is not None:
        context.set_alpn_protocols([alpn])
    if credentials is not None:
        context.load_cert_chain(credentials.certificate_file, credentials.private_key_file)
    host, _, port = address.rpartition(":")
    return context.wrap_socket(socket.create_connection((host, int(port)), timeout=8))


class Target:
    """One member whose peers do not run: the test takes their place."""

    def __init__(self, directory):
        self.address, self.peer, self.other = _free_addresses(3)
        self.pki = ClusterPKI(directory / "pki")
        self.member = self.start(directory / "store")

    def start(self, store_dir):
        return RaftConsensusBackend(
            self.address, [self.peer, self.other], store_dir=store_dir,
            credentials=self.pki.credentials(self.address),
        )

    def closed(self, code):
        return self.member.get_status()["closed_connections"].get(code, 0)

    def dial(self, credentials=None, **options):
        return _dial(self.address, credentials, **options)

    def hello(self, **changes):
        fields = {
            "cluster": self.pki.cluster_id, "node": self.peer, "peer": self.address,
            "store": STORE, "commands": [1], **changes,
        }
        return encode_frame("hello", **fields)

    def greet(self, credentials=None, **changes):
        connection = self.dial(credentials or self.pki.credentials(self.peer))
        _send(connection, self.hello(**changes))
        assert _receive(connection)["type"] == "hello"
        return connection

    def join(self, credentials=None, **changes):
        """Connect as the honest peer would, up to its accepted greeting."""
        connection = self.greet(credentials, **changes)
        assert _until(lambda: self.peer in self.member.get_status()["authenticated_peers"])
        return connection


def _send(connection, *frames):
    for frame in frames:
        connection.sendall(len(frame).to_bytes(4, "big") + frame)


def _receive(connection):
    """Read one frame, or return None once the member has closed."""
    data = b""
    try:
        while len(data) < 4 or len(data) < 4 + int.from_bytes(data[:4], "big"):
            wanted = 4 - len(data) if len(data) < 4 else 4 + int.from_bytes(data[:4], "big") - len(data)
            part = connection.recv(wanted)
            if not part:
                return None
            data += part
    except (ssl.SSLError, ConnectionError):
        return None
    return json.loads(data[4:])


def _is_closed(connection):
    while _receive(connection) is not None:
        pass
    return True


@pytest.fixture(scope="module")
def target(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TENIR_ENV", "test")
        running = Target(tmp_path_factory.mktemp("target"))
    yield running
    running.member.destroy()


@pytest.fixture
def refusal(target):
    """Check that the member refused for the expected reason and goes on."""
    before = target.member.get_status()["closed_connections"]

    def check(code):
        assert _until(lambda: target.closed(code) > before.get(code, 0)), (
            target.member.get_status()["closed_connections"]
        )

    yield check
    assert target.member._raft.fault is None
    target.join().close()
    assert _until(lambda: target.peer not in target.member.get_status()["authenticated_peers"])


# ---------------------------------------------------------------------------
# Who may connect
# ---------------------------------------------------------------------------

def test_bytes_that_are_not_tls_are_refused(target, refusal):
    host, _, port = target.address.rpartition(":")
    for data in (b"GET / HTTP/1.1\r\n\r\n", pickle.dumps(["status"]), b"\x00\x00\x00\x02{}"):
        with socket.create_connection((host, int(port)), timeout=8) as connection:
            connection.sendall(data)
            try:
                connection.shutdown(socket.SHUT_WR)
            except OSError:
                # The member rejects non-TLS bytes as it reads them and closes
                # the connection; our half-close then races with its reset and
                # may raise ENOTCONN. The refusal below is what this test checks.
                pass
            refusal("tls")


def test_a_client_without_certificate_is_refused(target, refusal):
    assert _is_closed(target.dial())
    refusal("tls")


@pytest.mark.parametrize("options", [
    {"authority": Authority()},                                            # not our authority
    {"lifetime": timedelta(minutes=1), "age": timedelta(minutes=5)},       # expired
    {"lifetime": timedelta(days=1), "age": -timedelta(hours=1)},           # not valid yet
], ids=["unknown authority", "expired", "not yet valid"])
def test_a_certificate_that_does_not_verify_is_refused(target, refusal, options):
    assert _is_closed(target.dial(target.pki.credentials(target.peer, **options)))
    refusal("tls")


def test_older_tls_versions_are_refused(target, refusal):
    with pytest.raises((ssl.SSLError, ConnectionError)):
        target.dial(target.pki.credentials(target.peer), version=ssl.TLSVersion.TLSv1_2)
    refusal("tls")


@pytest.mark.parametrize("alpn", [None, "tenir-raft/2", "h2"])
def test_another_protocol_version_is_refused(target, refusal, alpn):
    assert _is_closed(target.dial(target.pki.credentials(target.peer), alpn=alpn))
    refusal("version")


@pytest.mark.parametrize("identity", [
    "none", "a web name", "two members", "not a member", "the member itself", "another cluster",
    "another spelling",
])
def test_a_valid_certificate_with_another_identity_is_refused(target, refusal, identity):
    """The authority is the right one: only the identity decides."""
    cluster = target.pki.cluster_id
    uris = {
        "none": [],
        "a web name": [f"https://{target.peer}"],
        "two members": [raft_node_uri(cluster, target.peer), raft_node_uri(cluster, target.other)],
        "not a member": [raft_node_uri(cluster, "127.0.0.1:1")],
        "the member itself": [raft_node_uri(cluster, target.address)],
        "another cluster": [raft_node_uri("other-cluster", target.peer)],
        "another spelling": [raft_node_uri(cluster, target.peer) + "/"],
    }[identity]
    assert _is_closed(target.dial(target.pki.credentials(target.peer, uris=uris)))
    refusal("identity")


def test_an_authority_certificate_is_not_a_member(target, refusal):
    assert _is_closed(target.dial(target.pki.credentials(target.peer, authority_certificate=True)))
    refusal("identity")


def test_a_member_cannot_speak_for_another_one(target, refusal):
    """What the shared password of 5.7.x allowed: any holder is any member."""
    connection = target.dial(target.pki.credentials(target.peer))
    _send(connection, target.hello(node=target.other))
    assert _is_closed(connection)
    refusal("protocol")


def test_recorded_traffic_cannot_be_replayed(target, refusal):
    """Send the exact bytes of a successful connection a second time."""
    credentials = target.pki.credentials(target.peer)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    context.set_alpn_protocols([raft_transport.PROTOCOL_V1])
    context.load_cert_chain(credentials.certificate_file, credentials.private_key_file)
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = context.wrap_bio(incoming, outgoing)
    host, _, port = target.address.rpartition(":")
    recorded = b""
    with socket.create_connection((host, int(port)), timeout=8) as connection:
        def exchange(step):
            nonlocal recorded
            while True:
                try:
                    result = step()
                except ssl.SSLWantReadError:
                    result = None
                data = outgoing.read()
                recorded += data
                connection.sendall(data)
                if result is not None:
                    return result
                incoming.write(connection.recv(65536))

        exchange(lambda: tls.do_handshake() or True)
        greeting = target.hello()
        exchange(lambda: tls.write(len(greeting).to_bytes(4, "big") + greeting))
        assert _until(lambda: target.peer in target.member.get_status()["authenticated_peers"])
    assert _until(lambda: target.peer not in target.member.get_status()["authenticated_peers"])
    with socket.create_connection((host, int(port)), timeout=8) as connection:
        connection.sendall(recorded)
        refusal("tls")
    assert target.peer not in target.member.get_status()["authenticated_peers"]


def test_the_member_only_listens_on_its_own_address(target):
    """5.7.x accepted a loopback address and listened on every interface."""
    port = int(target.address.rpartition(":")[2])
    socket.create_connection(("127.0.0.1", port), timeout=2).close()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.2", port), timeout=2).close()


# ---------------------------------------------------------------------------
# What a member may say
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("changes,code", [
    ({"peer": "127.0.0.1:1"}, "protocol"), ({"cluster": "other-cluster"}, "protocol"),
    ({"commands": [2]}, "version"), ({"commands": [2, 3]}, "version"),
])
def test_a_wrong_greeting_is_refused(target, refusal, changes, code):
    connection = target.dial(target.pki.credentials(target.peer))
    _send(connection, target.hello(**changes))
    assert _is_closed(connection)
    refusal(code)


def test_a_newer_member_that_still_applies_our_commands_is_accepted(target, refusal):
    """First step of a rolling upgrade: understand the next version, send this one."""
    target.join(commands=[1, 2]).close()


@pytest.mark.parametrize("data", [
    len(encode_frame("ping")).to_bytes(4, "big") + encode_frame("ping"),
    b"\x00\x00\x00\x00", (MAX_HELLO_BYTES + 1).to_bytes(4, "big"), b"\xff\xff\xff\xff",
    b"\x00\x00\x00\x02{}", len(pickle.dumps({})).to_bytes(4, "big") + pickle.dumps({}),
], ids=["not a greeting", "empty", "too long", "far too long", "no type", "pickle"])
def test_nothing_but_a_greeting_comes_first(target, refusal, data):
    connection = target.dial(target.pki.credentials(target.peer))
    connection.sendall(data)
    assert _is_closed(connection)
    refusal("protocol")


@pytest.mark.parametrize("data", [
    b"\x00\x00\x00\x00", (MAX_FRAME_BYTES + 1).to_bytes(4, "big"), b"\x00\x00\x00\x04null",
    b"\x00\x00\x00\x04\x80\x04N.",
], ids=["empty", "too long", "not an object", "pickle"])
def test_a_malformed_frame_ends_the_connection(target, refusal, data):
    connection = target.join()
    connection.sendall(data)
    assert _is_closed(connection)
    refusal("protocol")


def test_a_second_greeting_ends_the_connection(target, refusal):
    connection = target.join()
    _send(connection, target.hello())
    assert _is_closed(connection)
    refusal("protocol")


def test_a_command_that_is_not_in_the_closed_set_never_reaches_the_engine(target, refusal):
    connection = target.join()
    raw = json.dumps({"type": "submit", "request": 1, "command": json.dumps(
        {"args": {}, "op": "destroy", "v": 1}, sort_keys=True, separators=(",", ":"),
    )}).encode()
    _send(connection, raw)
    assert _is_closed(connection)
    refusal("protocol")


def test_a_member_that_lost_its_store_is_not_readmitted(target, refusal):
    """It has forgotten its votes: counting it again could elect two leaders."""
    target.join().close()
    assert _until(lambda: target.peer not in target.member.get_status()["authenticated_peers"])
    connection = target.dial(target.pki.credentials(target.peer))
    _send(connection, target.hello(store="cd" * 16))
    assert _is_closed(connection)
    refusal("store")


def test_a_silent_stranger_is_disconnected(target, refusal, monkeypatch):
    monkeypatch.setattr(raft_transport, "OPENING_SECONDS", 0.3)
    host, _, port = target.address.rpartition(":")
    with socket.create_connection((host, int(port)), timeout=8) as connection:
        assert connection.recv(1) == b""
    refusal("timeout")


def test_a_silent_member_is_disconnected(target, refusal, monkeypatch):
    monkeypatch.setattr(raft_transport, "SILENCE_SECONDS", 0.3)
    assert _is_closed(target.join())
    refusal("silent")
    monkeypatch.undo()


def test_strangers_cannot_keep_a_member_out(target, refusal):
    """Many idle connections are held open; the oldest ones make room."""
    host, _, port = target.address.rpartition(":")
    crowd = [socket.create_connection((host, int(port)), timeout=8) for _ in range(150)]
    refusal("crowded")
    assert len(target.member._raft.transport._opening) <= raft_transport.MAX_OPENING
    target.join().close()
    for connection in crowd:
        connection.close()


def test_the_direction_of_connections_is_fixed(tmp_path):
    """Two crossing connections could otherwise replace each other for ever."""
    target = Target(tmp_path)
    target.member.destroy()
    low, middle, high = target.address, target.peer, target.other
    member = RaftConsensusBackend(
        middle, [low, high], store_dir=tmp_path / "middle", credentials=target.pki.credentials(middle),
    )
    target.address, target.peer, target.member = middle, low, member
    try:
        assert _is_closed(target.dial(target.pki.credentials(low)))
        assert _until(lambda: target.closed("direction") == 1)
    finally:
        member.destroy()


def test_a_connection_ends_when_the_certificate_expires(target, refusal):
    connection = target.join(target.pki.credentials(
        target.peer, age=timedelta(minutes=5), lifetime=timedelta(minutes=5, seconds=2),
    ))
    for _ in range(100):
        try:
            _send(connection, encode_frame("ping"))
        except (ssl.SSLError, OSError):
            break
        time.sleep(0.1)
    refusal("expired")


class SteppedTarget(Target):
    """The same member without its thread: the test runs it step by step."""

    def start(self, store_dir):
        return _RaftStateMachine(
            self.address, [self.peer, self.other], cluster_id=self.pki.cluster_id,
            store_dir=os.fspath(store_dir),
            transport=functools.partial(TLSTransport, credentials=self.pki.credentials(self.address)),
        )


def test_a_peer_that_does_not_read_is_given_up(tmp_path, monkeypatch):
    """What waits for a slow peer is bounded: entries first, then the peer."""
    monkeypatch.setattr(raft_transport, "ROOM_FOR_LOG", 100_000)
    monkeypatch.setattr(raft_transport, "ROOM_FOR_ANYTHING", 300_000)
    target = SteppedTarget(tmp_path)
    node, transport = target.member, target.member.transport
    with ThreadPoolExecutor(1) as pool:
        greeting = pool.submit(target.greet)
        while not greeting.done() or not transport.is_connected(target.peer):
            node.step(0.01)
    frame = encode_frame("snapshot", term=1, index=1, index_term=0, size=60_000, data=b"x" * 60_000,
                         first=True, last=True)
    assert _until(lambda: not transport.transmit(target.peer, frame, droppable=True))
    assert transport.is_connected(target.peer), "entries are repeated later: dropping them is enough"
    assert _until(lambda: not transport.transmit(target.peer, frame))
    assert not transport.is_connected(target.peer)
    assert transport.status()["closed_connections"] == {"stalled": 1}
    node.destroy()
    greeting.result().close()


# ---------------------------------------------------------------------------
# Our own credentials
# ---------------------------------------------------------------------------

def _other_key(pki, address):
    good = pki.credentials(address)
    return replace(good, private_key_file=pki.credentials("127.0.0.1:1").private_key_file)


def _public_key_file(pki, address):
    good = pki.credentials(address)
    os.chmod(good.private_key_file, 0o644)
    return good


def _encrypted_key(pki, address):
    good = pki.credentials(address, passphrase=b"secret")
    return good


def _bad_list(pki, address):
    good = pki.credentials(address)
    pki.revoke(address, ["not a fingerprint"])
    return good


def _revoked_self(pki, address):
    good = pki.credentials(address)
    pki.revoke(address, [fingerprint(pki.certificates[address])])
    return good


def _empty_bundle(pki, address):
    good = pki.credentials(address)
    pki.trust(address, [])
    return good


@pytest.mark.parametrize("make,reason", [
    (lambda pki, a: pki.credentials("127.0.0.1:1"), "identifies"),
    (lambda pki, a: pki.credentials(a, uris=[raft_node_uri("other", a)]), "identifies"),
    (lambda pki, a: pki.credentials(a, uris=[]), "no usable member identity"),
    (lambda pki, a: pki.credentials(a, authority=Authority()), "cannot be used"),
    (lambda pki, a: pki.credentials(a, lifetime=timedelta(minutes=1)), "cannot be used"),
    (_other_key, "cannot be used"), (_public_key_file, "every user"), (_encrypted_key, "encrypted"),
    (_bad_list, "not a SHA-256"), (_revoked_self, "revoked"), (_empty_bundle, "cannot be used"),
    (lambda pki, a: replace(pki.credentials(a), certificate_file="/nonexistent"), "cannot be used"),
])
def test_a_member_does_not_start_with_unusable_credentials(tmp_path, make, reason):
    address, = _free_addresses(1)
    pki = ClusterPKI(tmp_path / "pki")
    with pytest.raises(RaftCredentialsError, match=reason):
        RaftConsensusBackend(address, [], store_dir=tmp_path / "store", credentials=make(pki, address))
    # Nothing is left behind: the port and the store are free.
    RaftConsensusBackend(
        address, [], store_dir=tmp_path / "store", credentials=pki.credentials(address),
    ).destroy()


def test_an_address_in_use_is_an_error_and_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(raft_transport, "BIND_SECONDS", 0.2)
    address, = _free_addresses(1)
    credentials = ClusterPKI(tmp_path / "pki").credentials(address)
    host, _, port = address.rpartition(":")
    with socket.create_server((host, int(port))):
        with pytest.raises(OSError):
            RaftConsensusBackend(address, [], store_dir=tmp_path / "store", credentials=credentials)
    RaftConsensusBackend(address, [], store_dir=tmp_path / "store", credentials=credentials).destroy()


# ---------------------------------------------------------------------------
# Rotation and revocation in a running cluster
# ---------------------------------------------------------------------------

class Cluster:
    def __init__(self, directory, count=3):
        self.addresses = _free_addresses(count)
        self.pki = ClusterPKI(directory / "pki")
        self.nodes = {
            address: RaftConsensusBackend(
                address, [peer for peer in self.addresses if peer != address],
                store_dir=directory / f"store-{number}", credentials=self.pki.credentials(address),
            )
            for number, address in enumerate(self.addresses)
        }

    def connected(self, address):
        return set(self.nodes[address].get_status()["authenticated_peers"])

    def complete(self):
        everyone = set(self.addresses)
        return all(self.connected(address) == everyone - {address} for address in everyone)

    def write(self, node, key):
        """Reserve once, whatever happens to the first answers."""
        for _ in range(20):
            if node.reserve(key, 1, "budget").status == "RESERVED":
                return True
        return False


@pytest.fixture
def cluster(tmp_path):
    running = Cluster(tmp_path)
    try:
        assert all(node.wait_ready() for node in running.nodes.values())
        assert next(iter(running.nodes.values())).register_resource("budget", 1000) == "REGISTERED"
        yield running
    finally:
        for node in running.nodes.values():
            node.destroy()


def test_keys_and_authority_are_replaced_while_the_cluster_works(cluster):
    """The documented procedure, one member at a time, under constant writes."""
    pki, old, new = cluster.pki, cluster.pki.authority, Authority("new authority")
    written, stop = [], threading.Event()

    def keep_writing():
        nodes = list(cluster.nodes.values())
        while not stop.is_set():
            assert cluster.write(nodes[len(written) % 3], f"key-{len(written)}")
            written.append(None)

    trust_both = functools.partial(pki.trust, authorities=[old, new])
    new_certificate = functools.partial(pki.credentials, authority=new, trusted=[old, new])
    trust_new = functools.partial(pki.trust, authorities=[new])
    with ThreadPoolExecutor(1) as pool:
        writer = pool.submit(keep_writing)
        try:
            for step in (trust_both, new_certificate, trust_new):
                for address, node in cluster.nodes.items():
                    certificate, count = node.get_status()["certificate_sha256"], len(written)
                    step(address)
                    node.reload_credentials()
                    changed = node.get_status()["certificate_sha256"] != certificate
                    assert changed == (step is new_certificate)
                    assert _until(cluster.complete)
                    assert _until(lambda: len(written) > count + 1)
        finally:
            stop.set()
        writer.result()
    for node in cluster.nodes.values():
        assert node.get_state("budget").reserved == len(written)
    # From now on, what the old authority signs is worth nothing.
    first, second, _ = cluster.addresses
    status = cluster.nodes[first].get_status
    refused = status()["closed_connections"].get("tls", 0)
    impostor = pki.credentials(second, authority=old)
    assert _is_closed(_dial(first, impostor))
    assert _until(lambda: status()["closed_connections"].get("tls", 0) == refused + 1)


def test_a_revoked_member_is_cut_off_at_once_and_can_get_a_new_key(cluster, monkeypatch):
    """A stolen key: the others refuse it, and go on with a majority."""
    pki, stolen = cluster.pki, cluster.addresses[2]
    others = [address for address in cluster.addresses if address != stolen]
    revoked = [fingerprint(pki.certificates[stolen])]
    for address in others:
        pki.revoke(address, revoked)
        cluster.nodes[address].reload_credentials()
    assert _until(lambda: cluster.connected(stolen) == set())
    assert cluster.write(cluster.nodes[others[0]], "after revocation")
    with monkeypatch.context() as patch, pytest.raises(RaftUnavailable):
        patch.setattr(raft_backend, "READ_TIMEOUT_SECONDS", 1.0)
        cluster.nodes[stolen].get_state("budget")

    pki.credentials(stolen)
    cluster.nodes[stolen].reload_credentials()
    assert _until(cluster.complete)
    state = cluster.nodes[stolen].get_state("budget")
    assert "after revocation" in [record["key"] for record in state.reservations]


def test_unusable_new_credentials_change_nothing(cluster):
    address = cluster.addresses[0]
    before = cluster.nodes[address].get_status()
    with open(cluster.nodes[address]._raft.transport._credentials.certificate_file, "w") as handle:
        handle.write("half a cert")
    with pytest.raises(RaftCredentialsError):
        cluster.nodes[address].reload_credentials()
    after = cluster.nodes[address].get_status()
    for name in ("certificate_sha256", "authenticated_peers", "closed_connections"):
        assert after[name] == before[name]
    assert cluster.write(cluster.nodes[address], "still working")

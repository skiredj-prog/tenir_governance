"""Mutually authenticated transport between the members of a Raft cluster.

Every connection is TLS 1.3 with certificates on both sides. A member is
recognized by the certificate it proves to hold, never by what it says about
itself: the certificate carries exactly one identity of the form
``tenir-raft://<cluster id>/<member address>`` and is signed by an authority of
the cluster's trust bundle. There is no shared secret and no fallback.

Before a connection is authenticated it can make this member hold one socket,
a bounded buffer and a deadline, and nothing it sends is interpreted beyond the
TLS handshake. After that, frames have a length limit that is checked before
their content is read.

Keys are rotated without stopping the cluster: replace the files, then call
``reload_credentials()`` on the member. Every connection is then closed and
authenticated again with the new certificate, trust bundle and revocations.
"""
# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
from __future__ import annotations

import errno
import functools
import hashlib
import logging
import os
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, NamedTuple
from urllib.parse import quote

from cryptography import x509

from tenir_governance.operations.raft_codec import (
    COMMAND_VERSION,
    MAX_FRAME_BYTES,
    MAX_HELLO_BYTES,
    PROTOCOL_V1,
    RaftProtocolError,
    decode_frame,
    encode_frame,
    valid_cluster_id,
    valid_text,
)
from tenir_governance.operations.raft_engine import RaftTransport, RaftUnavailable
from tenir_governance.operations.raft_store import RaftStoreError

logger = logging.getLogger(__name__)

IDENTITY_SCHEME = "tenir-raft"

OPENING_SECONDS = 5.0            # connect, handshake and greeting, all together
PING_SECONDS = 1.0
SILENCE_SECONDS = 3.5            # a member that says nothing for so long is gone
RECONNECT_SECONDS = 1.0
BIND_SECONDS = 5.0
MAX_OPENING = 64                 # connections that are not authenticated yet
ACCEPTS_PER_EVENT = 8
READ_BYTES = 64 * 1024
READ_BYTES_PER_EVENT = 1024 * 1024
ROOM_FOR_SNAPSHOT = 1024 * 1024
ROOM_FOR_LOG = 4 * 1024 * 1024
ROOM_FOR_ANYTHING = 16 * 1024 * 1024

_READ, _WRITE, _ERROR = 1, 2, 4  # the engine's poller masks
_PING = encode_frame("ping")
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


class RaftCredentialsError(ValueError):
    """The certificate, key, trust bundle or revocation list is not usable."""


@dataclass(frozen=True)
class RaftNodeCredentials:
    """Files that identify one member. They are read again on every reload.

    Args:
        cluster_id: name of the cluster, part of every member's identity
        certificate_file: PEM certificate of this member, then any intermediate
        private_key_file: PEM private key, not encrypted, not readable by others
        trust_bundle_file: PEM certificates of the authorities that may sign
            members; two of them while an authority is being replaced
        revoked_certificates_file: optional list of SHA-256 certificate
            fingerprints, one per line, that are refused although still valid
    """

    cluster_id: str
    certificate_file: str
    private_key_file: str
    trust_bundle_file: str
    revoked_certificates_file: str | None = None

    def __post_init__(self):
        valid_cluster_id(self.cluster_id)


def raft_node_uri(cluster_id: str, node_id: str) -> str:
    """Identity that the certificate of a member must carry as its URI name."""
    return f"{IDENTITY_SCHEME}://{valid_cluster_id(cluster_id)}/{quote(valid_text(node_id), safe=':')}"


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

class _Identity(NamedTuple):
    uri: str
    fingerprint: str
    expires_at: float


class _Material(NamedTuple):
    server: ssl.SSLContext
    client: ssl.SSLContext
    revoked: frozenset
    own: _Identity


def _identity_of(certificate_der: bytes) -> _Identity:
    """Read the identity of a certificate that TLS has already verified."""
    try:
        certificate = x509.load_der_x509_certificate(certificate_der)
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        uris = names.get_values_for_type(x509.UniformResourceIdentifier)
        expires_at = certificate.not_valid_after_utc.timestamp()
        try:
            constraints = certificate.extensions.get_extension_for_class(x509.BasicConstraints).value
            authority = constraints.ca
        except x509.ExtensionNotFound:
            authority = False
    except Exception as exc:
        raise RaftCredentialsError("certificate has no usable member identity") from exc
    members = [uri for uri in uris if uri.startswith(f"{IDENTITY_SCHEME}://")]
    if len(members) != 1:
        raise RaftCredentialsError("certificate must name exactly one cluster member")
    if authority:
        raise RaftCredentialsError("an authority certificate cannot identify a member")
    return _Identity(members[0], hashlib.sha256(certificate_der).hexdigest(), expires_at)


def _no_passphrase() -> str:
    raise RaftCredentialsError("the private key of a Raft member must not be encrypted")


def _context(protocol: int, credentials: RaftNodeCredentials) -> ssl.SSLContext:
    context = ssl.SSLContext(protocol)
    context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
    # The peer is identified by the member identity in its certificate, which
    # is checked after the handshake. A host name would not say which cluster
    # it belongs to.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_REQUIRED
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    context.set_alpn_protocols([PROTOCOL_V1])
    context.load_cert_chain(
        credentials.certificate_file, credentials.private_key_file, password=_no_passphrase,
    )
    context.load_verify_locations(cafile=credentials.trust_bundle_file)
    if not context.cert_store_stats()["x509_ca"]:
        raise RaftCredentialsError("the trust bundle contains no authority certificate")
    if protocol == ssl.PROTOCOL_TLS_SERVER:
        context.num_tickets = 0  # no resumption: every connection proves its key
    return context


def _own_certificate(server: ssl.SSLContext, client: ssl.SSLContext) -> bytes:
    """Shake hands with ourselves, and return the certificate that was used.

    This finds out now, and not when a peer refuses us, that a certificate has
    expired, does not match its key, or is not signed by our own trust bundle.
    """
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    client_side = client.wrap_bio(to_client, to_server)
    server_side = server.wrap_bio(to_server, to_client, server_side=True)
    for _ in range(8):
        pending = 0
        for side in (client_side, server_side):
            try:
                side.do_handshake()
            except ssl.SSLWantReadError:
                pending += 1
        if not pending:
            return server_side.getpeercert(binary_form=True)
    raise RaftCredentialsError("the certificate cannot complete a TLS handshake")


def _revoked(path: str | None) -> frozenset:
    if path is None:
        return frozenset()
    fingerprints = set()
    with open(path, encoding="ascii") as handle:
        for line in handle:
            text = line.split("#", 1)[0].strip().replace(":", "").lower()
            if not text:
                continue
            if not _FINGERPRINT.fullmatch(text):
                raise RaftCredentialsError("the revocation list has a line that is not a SHA-256 fingerprint")
            fingerprints.add(text)
    return frozenset(fingerprints)


def _load_material(credentials: RaftNodeCredentials, node_uri: str) -> _Material:
    """Read and verify all credential files, or raise RaftCredentialsError."""
    try:
        if os.name != "nt" and os.stat(credentials.private_key_file).st_mode & 0o007:
            raise RaftCredentialsError("the private key file is accessible to every user of this host")
        server = _context(ssl.PROTOCOL_TLS_SERVER, credentials)
        client = _context(ssl.PROTOCOL_TLS_CLIENT, credentials)
        own = _identity_of(_own_certificate(server, client))
        revoked = _revoked(credentials.revoked_certificates_file)
    except RaftCredentialsError:
        raise
    except (OSError, ValueError) as exc:  # ssl.SSLError is an OSError
        raise RaftCredentialsError(f"Raft credentials cannot be used: {exc}") from exc
    if own.uri != node_uri:
        raise RaftCredentialsError(f"the certificate identifies {own.uri!r}, but this member is {node_uri!r}")
    if own.fingerprint in revoked:
        raise RaftCredentialsError("the certificate of this member is revoked")
    return _Material(server, client, revoked, own)


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------

def _endpoint(address: str, *, listening: bool = False):
    """Resolve host:port, preferring IPv4 so that all members read a name alike."""
    host, _, port = address.rpartition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    candidates = socket.getaddrinfo(
        host, int(port), type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE if listening else 0,
    )
    family, _, _, _, location = min(candidates, key=lambda item: item[0] != socket.AF_INET)
    return family, location


class _Refused(Exception):
    """Close this connection. ``code`` is one of a few fixed words, for counting."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


_EXPECTED = ("replaced", "reloaded", "stopped")  # our own doing, not an anomaly
_CONNECTING, _HANDSHAKE, _GREETING, _READY, _CLOSED = range(5)


class _Connection:
    __slots__ = (
        "sock", "peer", "state", "outgoing", "deadline", "expires_at",
        "inbox", "outbox", "mask", "received_at", "sent_at",
    )

    def __init__(self, sock, peer: str | None, state: int, now: float):
        self.sock = sock
        self.peer = peer
        self.state = state
        self.outgoing = peer is not None
        self.deadline = now + OPENING_SECONDS
        self.expires_at = 0.0
        self.inbox = bytearray()
        self.outbox = bytearray()
        self.mask = 0
        self.received_at = self.sent_at = now


class TLSTransport(RaftTransport):
    """TLS 1.3 connections of one member, driven by the engine's poller.

    Of two members, the one with the greater address opens the connection.
    Everything except :meth:`reload_credentials` and :meth:`status` runs in the
    tick thread of the member.
    """

    def __init__(self, engine, self_node, other_nodes, *, credentials: RaftNodeCredentials):
        super().__init__(engine, self_node, other_nodes)
        self._poller = engine._poller
        self._credentials = credentials
        self._uri = raft_node_uri(credentials.cluster_id, self._self_id)
        self._identities = {
            raft_node_uri(credentials.cluster_id, peer): peer for peer in self._peers
        }
        self._material = _load_material(credentials, self._uri)
        self._replacement: tuple[_Material, threading.Event] | None = None
        self._reload_lock = threading.Lock()
        self._links: dict[str, _Connection] = {}
        self._opening: list[_Connection] = []
        self._unread: list[_Connection] = []
        self._outgoing = [peer for peer in self._peers if self._self_id > peer]
        self._next_attempt = {peer: 0.0 for peer in self._outgoing}
        self._next_check = 0.0
        self._listener_paused_until: float | None = None
        self._refused: dict[str, int] = {}
        self._last_report = 0.0
        self._unreported = 0
        self._listener = self._bind()
        self._watch_listener()
        self._store.transfer_ready = lambda node: self._room(node.id, ROOM_FOR_SNAPSHOT)
        engine.addOnTickCallback(self._on_tick)

    # -- listening -----------------------------------------------------------

    def _bind(self) -> socket.socket:
        """Listen on this member's own address, never on every interface."""
        family, location = _endpoint(self._self_id, listening=True)
        deadline = time.monotonic() + BIND_SECONDS
        while True:
            listener = socket.socket(family, socket.SOCK_STREAM)
            try:
                if os.name != "nt":
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(location)
                listener.listen(MAX_OPENING)
                listener.setblocking(False)
                return listener
            except OSError as exc:
                listener.close()
                if exc.errno != errno.EADDRINUSE or time.monotonic() > deadline:
                    raise
                time.sleep(0.1)

    def _watch_listener(self) -> None:
        self._listener_paused_until = None
        self._poller.subscribe(self._listener.fileno(), self._on_listener, _READ | _ERROR)

    def _on_listener(self, _descriptor, _mask) -> None:
        for _ in range(ACCEPTS_PER_EVENT):
            if self._listener is None:
                return
            try:
                sock, _address = self._listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            except ConnectionError:
                continue
            except OSError as exc:
                # Out of descriptors or memory: stop accepting for a moment
                # instead of spinning or closing the listener for good.
                logger.warning("Raft member %s cannot accept connections: %s", self._self_id, exc)
                self._poller.unsubscribe(self._listener.fileno())
                self._listener_paused_until = time.monotonic() + 1.0
                return
            accepted = [connection for connection in self._opening if not connection.outgoing]
            if len(accepted) >= MAX_OPENING:
                self._close(accepted[0], _Refused("crowded", "too many unauthenticated connections"))
            connection = _Connection(sock, None, _CONNECTING, time.monotonic())
            self._opening.append(connection)
            self._guarded(connection, self._start_tls)

    # -- opening a connection ------------------------------------------------

    def _connect(self, peer: str, now: float) -> None:
        self._next_attempt[peer] = now + RECONNECT_SECONDS
        try:
            family, location = _endpoint(peer)
            sock = socket.socket(family, socket.SOCK_STREAM)
        except OSError:
            return
        sock.setblocking(False)
        if sock.connect_ex(location) not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK):
            sock.close()
            return
        connection = _Connection(sock, peer, _CONNECTING, now)
        self._opening.append(connection)
        self._watch(connection, _WRITE | _ERROR)

    def _start_tls(self, connection: _Connection) -> None:
        sock = connection.sock
        self._unwatch(connection)  # wrapping may close the descriptor
        try:
            sock.setblocking(False)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            context = self._material.client if connection.outgoing else self._material.server
            connection.sock = context.wrap_socket(
                sock, server_side=not connection.outgoing, do_handshake_on_connect=False,
            )
        except (OSError, ValueError) as exc:
            raise _Refused("network", f"connection lost: {exc}") from exc
        connection.state = _HANDSHAKE
        self._handshake(connection)

    def _handshake(self, connection: _Connection) -> None:
        try:
            connection.sock.do_handshake()
        except ssl.SSLWantReadError:
            return self._watch(connection, _READ | _ERROR)
        except ssl.SSLWantWriteError:
            return self._watch(connection, _READ | _WRITE | _ERROR)
        except ssl.SSLError as exc:
            raise _Refused("tls", f"TLS handshake failed: {exc}") from exc
        except (OSError, ValueError) as exc:
            raise _Refused("network", f"connection lost during the handshake: {exc}") from exc
        self._authenticate(connection)
        connection.state = _GREETING
        self._queue(connection, encode_frame(
            "hello", cluster=self._credentials.cluster_id, node=self._self_id,
            peer=connection.peer, store=self._store.store_id, commands=[COMMAND_VERSION],
        ))

    def _authenticate(self, connection: _Connection) -> None:
        """Decide who is at the other end, from its verified certificate only."""
        sock = connection.sock
        if sock.version() != "TLSv1.3" or sock.selected_alpn_protocol() != PROTOCOL_V1:
            raise _Refused("version", "peer does not speak this protocol version")
        try:
            identity = _identity_of(sock.getpeercert(binary_form=True) or b"")
        except RaftCredentialsError as exc:
            raise _Refused("identity", str(exc)) from exc
        if identity.fingerprint in self._material.revoked:
            raise _Refused("revoked", f"certificate {identity.fingerprint} is revoked")
        peer = self._identities.get(identity.uri)
        if peer is None:
            raise _Refused("identity", f"{identity.uri[:200]!r} is not a member of this cluster")
        if connection.outgoing:
            if peer != connection.peer:
                raise _Refused("identity", f"{connection.peer!r} answers with the identity of {peer!r}")
        elif peer in self._next_attempt:
            raise _Refused("direction", f"{peer!r} must wait for this member to connect")
        connection.peer = peer
        connection.expires_at = identity.expires_at

    def _greet(self, connection: _Connection, frame: bytes) -> None:
        kind, hello = decode_frame(frame)
        if kind != "hello":
            raise RaftProtocolError("connection does not start with a greeting")
        if (hello["cluster"], hello["node"], hello["peer"]) != (
            self._credentials.cluster_id, connection.peer, self._self_id,
        ):
            raise RaftProtocolError("greeting does not match the certificate")
        if COMMAND_VERSION not in hello["commands"]:
            raise _Refused("version", f"{connection.peer!r} does not apply commands of version {COMMAND_VERSION}")
        if not self._store.pin_peer(connection.peer, hello["store"]):
            raise _Refused("store", (
                f"{connection.peer!r} came back with another store. A member that lost its votes "
                "and its log cannot rejoin"
            ))
        previous = self._links.get(connection.peer)
        if previous is not None:
            self._close(previous, _Refused("replaced", "replaced by a newer connection"))
        self._opening.remove(connection)
        connection.state = _READY
        self._links[connection.peer] = connection
        logger.info("Raft member %s is connected to %s", self._self_id, connection.peer)
        self.connected(connection.peer)

    # -- reading and writing -------------------------------------------------

    def _guarded(self, connection: _Connection, action) -> None:
        """Run one step of a connection; its errors end that connection only.

        Once a peer is authenticated its frames reach the engine and the store.
        An unexpected error there is not the peer's and must stop the member.
        """
        try:
            action(connection)
        except _Refused as refusal:
            self._close(connection, refusal)
        except RaftProtocolError as exc:
            self._close(connection, _Refused("protocol", f"protocol violation: {exc}"))
        except RaftStoreError:
            raise
        except Exception as exc:
            if connection.state == _READY:
                raise
            logger.exception("Raft member %s: unexpected error on a new connection", self._self_id)
            self._close(connection, _Refused("error", f"unexpected error: {exc}"))

    def _on_event(self, connection: _Connection, _descriptor, _mask) -> None:
        if connection.state != _CLOSED:
            self._guarded(connection, self._progress)

    def _progress(self, connection: _Connection) -> None:
        if connection.state == _CONNECTING:
            error = connection.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if error:
                raise _Refused("network", os.strerror(error))
            self._start_tls(connection)
        elif connection.state == _HANDSHAKE:
            self._handshake(connection)
        if connection.state in (_GREETING, _READY):
            self._flush(connection)
            self._read(connection)

    def _read(self, connection: _Connection) -> None:
        remaining = READ_BYTES_PER_EVENT
        while connection.state in (_GREETING, _READY):
            if remaining <= 0:
                # TLS may hold decrypted bytes that no socket event announces.
                self._unread.append(connection)
                return
            try:
                data = connection.sock.recv(READ_BYTES)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                return
            except ssl.SSLError as exc:
                raise _Refused("tls", f"TLS error: {exc}") from exc
            except (OSError, ValueError) as exc:
                raise _Refused("network", f"connection lost: {exc}") from exc
            if not data:
                raise _Refused("network", "closed by the peer")
            remaining -= len(data)
            connection.received_at = time.monotonic()
            connection.inbox += data
            self._consume(connection)

    def _consume(self, connection: _Connection) -> None:
        inbox = connection.inbox
        while connection.state in (_GREETING, _READY) and len(inbox) >= 4:
            size = int.from_bytes(inbox[:4], "big")
            if not 0 < size <= (MAX_FRAME_BYTES if connection.state == _READY else MAX_HELLO_BYTES):
                raise RaftProtocolError("frame length out of bounds")
            if len(inbox) < 4 + size:
                return
            frame = bytes(inbox[4:4 + size])
            del inbox[:4 + size]
            if connection.state == _GREETING:
                self._greet(connection, frame)
            elif frame != _PING:
                self.receive(connection.peer, frame)

    def _queue(self, connection: _Connection, frame: bytes) -> None:
        connection.outbox += len(frame).to_bytes(4, "big") + frame
        self._flush(connection)

    def _flush(self, connection: _Connection) -> None:
        outbox = connection.outbox
        while outbox:
            try:
                sent = connection.sock.send(bytes(outbox[:READ_BYTES]))
            except (ssl.SSLWantWriteError, ssl.SSLWantReadError):
                break
            except (OSError, ValueError) as exc:
                raise _Refused("network", f"connection lost: {exc}") from exc
            del outbox[:sent]
            connection.sent_at = time.monotonic()
        self._watch(connection, _READ | _ERROR | (_WRITE if outbox else 0))

    def _watch(self, connection: _Connection, mask: int) -> None:
        if mask != connection.mask:
            connection.mask = mask
            self._poller.subscribe(
                connection.sock.fileno(), functools.partial(self._on_event, connection), mask,
            )

    def _unwatch(self, connection: _Connection) -> None:
        if connection.mask:
            connection.mask = 0
            self._poller.unsubscribe(connection.sock.fileno())

    def _close(self, connection: _Connection, reason: _Refused) -> None:
        if connection.state == _CLOSED:
            return
        ready = connection.state == _READY
        connection.state = _CLOSED
        self._unwatch(connection)
        connection.sock.close()
        connection.inbox.clear()
        connection.outbox.clear()
        if connection in self._opening:
            self._opening.remove(connection)
        if self._links.get(connection.peer) is connection:
            del self._links[connection.peer]
        self._refused[reason.code] = self._refused.get(reason.code, 0) + 1
        self._report(connection, reason, ready)
        if ready:
            if connection.peer in self._next_attempt:
                self._next_attempt[connection.peer] = 0.0
            self.disconnected(connection.peer)

    def _report(self, connection: _Connection, reason: _Refused, ready: bool) -> None:
        """Log at most one line per second: a stranger must not fill the log."""
        now = time.monotonic()
        if not ready and now - self._last_report < 1.0:
            self._unreported += 1
            return
        self._last_report = now
        logger.log(
            logging.INFO if reason.code in _EXPECTED else logging.WARNING,
            "Raft member %s closes a connection with %s: %s%s",
            self._self_id, connection.peer or "an unauthenticated peer", reason,
            f" ({self._unreported} similar lines not shown)" if self._unreported else "",
        )
        self._unreported = 0

    # -- interface of the engine ---------------------------------------------

    def is_connected(self, peer: str) -> bool:
        return peer in self._links

    def _room(self, peer: str, limit: int) -> bool:
        connection = self._links.get(peer)
        return connection is not None and len(connection.outbox) <= limit

    def transmit(self, peer: str, frame: bytes, *, droppable: bool = False) -> bool:
        connection = self._links.get(peer)
        if connection is None:
            return False
        if droppable and not self._room(peer, ROOM_FOR_LOG):
            return False
        if not self._room(peer, ROOM_FOR_ANYTHING):
            self._close(connection, _Refused("stalled", "the peer does not read what it is sent"))
            return False
        try:
            self._queue(connection, frame)
        except _Refused as refusal:
            self._close(connection, refusal)
            return False
        return True

    def _on_tick(self) -> None:
        if self._replacement is not None:
            self._adopt_replacement()
        if self._unread:
            unread, self._unread = self._unread, []
            for connection in unread:
                self._guarded(connection, self._read)
        now = time.monotonic()
        if now < self._next_check:
            return
        self._next_check = now + 0.05
        if self._listener_paused_until is not None and now >= self._listener_paused_until:
            self._watch_listener()
        for connection in list(self._opening):
            if now > connection.deadline:
                self._close(connection, _Refused("timeout", "not authenticated in time"))
        for connection in list(self._links.values()):
            if now - connection.received_at > SILENCE_SECONDS:
                self._close(connection, _Refused("silent", "nothing received for too long"))
            elif time.time() >= connection.expires_at:
                self._close(connection, _Refused("expired", "the certificate of the peer has expired"))
            elif now - connection.sent_at >= PING_SECONDS and not connection.outbox:
                self.transmit(connection.peer, _PING)
        opening = {connection.peer for connection in self._opening if connection.outgoing}
        for peer, not_before in list(self._next_attempt.items()):
            if peer not in self._links and peer not in opening and now >= not_before:
                self._connect(peer, now)

    def destroy(self) -> None:
        if self._listener is not None:
            if self._listener_paused_until is None:
                self._poller.unsubscribe(self._listener.fileno())
            self._listener.close()
            self._listener = None
        for connection in [*self._opening, *self._links.values()]:
            self._close(connection, _Refused("stopped", "this member stops"))
        if self._replacement is not None:
            self._replacement[1].set()

    # -- called from other threads -------------------------------------------

    def reload_credentials(self, timeout: float = 5.0) -> None:
        """Verify the current credential files, then authenticate again with them."""
        with self._reload_lock:
            material = _load_material(self._credentials, self._uri)
            adopted = threading.Event()
            self._replacement = (material, adopted)
            if not adopted.wait(timeout) or self._material is not material:
                raise RaftUnavailable("the Raft member did not adopt the new credentials")

    def _adopt_replacement(self) -> None:
        self._material, adopted = self._replacement
        self._replacement = None
        for connection in [*self._opening, *self._links.values()]:
            self._close(connection, _Refused("reloaded", "credentials were reloaded"))
        adopted.set()

    def status(self) -> dict[str, Any]:
        expires = datetime.fromtimestamp(self._material.own.expires_at, timezone.utc)
        return {
            "authenticated_peers": sorted(list(self._links)),
            "certificate_sha256": self._material.own.fingerprint,
            "certificate_expires_at": expires.isoformat(),
            "closed_connections": dict(self._refused),
        }

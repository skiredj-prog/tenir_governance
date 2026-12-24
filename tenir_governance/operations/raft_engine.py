"""The PySyncObj Raft engine, isolated from everything that made FM-20.

PySyncObj provides the consensus algorithm: elections, log replication, commit
rule. It also comes with a network transport, a journal, a snapshot format and
a command encoding, and all four are built on ``pickle``. Only the algorithm is
used here:

* a private copy of ``pysyncobj/syncobj.py`` is compiled from the installed
  package, after checking that its source is the one that was reviewed. The
  public ``pysyncobj`` module is left untouched;
* in that copy, ``pickle`` is replaced by the closed command codec, and the
  journal and snapshot factories by :class:`~.raft_store.RaftStore`;
* the transport is always supplied by the caller. It implements the small
  interface below and never sees administrative messages.

The node runs its own tick loop. It is fail-stop: an error that the engine did
not expect ends the member instead of being logged and retried forever.
"""
# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
from __future__ import annotations

import functools
import hashlib
import importlib.util
import inspect
import logging
import os
import threading
import types
from decimal import Decimal
from typing import Any, Callable, Iterable, Mapping

from tenir_governance.operations.raft_codec import (
    RaftProtocolError,
    decode_command,
    decode_frame,
    encode_command,
)
from tenir_governance.operations.raft_link import RaftLinkRules
from tenir_governance.operations.raft_store import OsFiles, RaftStore, RaftStoreError

logger = logging.getLogger(__name__)

ENGINE_VERSION = "0.3.17"
# SHA-256 of the sources of the package that run here, once it is imported. A
# new upstream version must be reviewed before its digests are recorded.
REVIEWED_ENGINE_SOURCES = {
    "syncobj.py": "e8bdf06797085d734df86e24ab4802fe87893dff77268565ec036f7ad4a1cfe4",
    "config.py": "fbbc7ff9f18e4d15a7fd563376e42f5bd192956879d4b810b056d5248b955698",
    "dns_resolver.py": "4b88da2b45e20fbb299fb7a21f2595369b6314700b687fb8858891999bce14e0",
    "fast_queue.py": "8477fe5fdf36d9766df933310d3d66ee953d1afc195b1e6482b3a1498fc517bd",
    "monotonic.py": "d116df70e1f81bcab1fb89191fe2fe18486bc25187401d73fd6101cfe686e0a3",
    "node.py": "e4a3f027cd8291f558334bb9c977e952f6b6989e7e1fa1588d3005ef0b990e2c",
    "poller.py": "f69ac749fb410670282fd9520c5805ffc684c8a5f762a927127753d9be8551e6",
}

TICK_SECONDS = 0.05
MAX_PENDING_COMMANDS = 4096
# A leader that no longer hears a majority stops leading after this delay.
LEADER_FALLBACK_SECONDS = 3.0


class RaftUnavailable(RuntimeError):
    """The cluster gave no answer. A submitted command may still be applied."""


class _ClosedCodec:
    """Stands where the engine expects ``pickle``."""

    @staticmethod
    def loads(raw: bytes):
        # Called with the payload of one committed command, without its type
        # byte. The engine reads the result as (method id, arguments).
        return 0, (decode_command(b"\x00" + raw),)

    @staticmethod
    def dumps(_value):
        raise RaftProtocolError("the Raft engine must not serialize Python objects")


def _load_engine() -> types.ModuleType:
    try:
        package = importlib.util.find_spec("pysyncobj")
    except (ImportError, ValueError):
        package = None
    if package is None or not package.submodule_search_locations:
        raise ImportError(
            f"The Raft backend needs pysyncobj=={ENGINE_VERSION} and cryptography. "
            'Install them with: pip install "tenir-governance[raft]"'
        )
    directory = package.submodule_search_locations[0]
    sources = {}
    for name, digest in REVIEWED_ENGINE_SOURCES.items():
        path = os.path.join(directory, name)
        try:
            with open(path, "rb") as handle:
                sources[name] = handle.read()
        except OSError as exc:
            raise ImportError(f"The Raft engine source {name} cannot be read") from exc
        if hashlib.sha256(sources[name]).hexdigest() != digest:
            raise ImportError(
                f"The installed pysyncobj/{name} is not the reviewed source of version "
                f"{ENGINE_VERSION}; the Raft backend does not run on an unreviewed engine"
            )
    path = os.path.join(directory, "syncobj.py")
    engine = types.ModuleType("pysyncobj._tenir_engine")
    engine.__package__ = "pysyncobj"
    engine.__file__ = path
    exec(compile(sources["syncobj.py"], path, "exec"), engine.__dict__)
    engine.pickle = _ClosedCodec()
    engine.createJournal = lambda store: store
    engine.Serializer = lambda store, *_unused: store
    return engine


_ENGINE = _load_engine()
_REFUSALS = {
    value: name.lower().replace("_", " ")
    for name, value in vars(_ENGINE.FAIL_REASON).items() if type(value) is int
}


class RaftTransport:
    """Transport interface of the engine, reduced to authenticated members.

    A subclass moves frames. This class makes sure that a frame is only sent
    once the state it reveals is durable, and only delivered once it is valid.
    """

    ready = True

    def __init__(self, engine: "RaftNode", self_node, other_nodes):
        engine.transport = self
        self._engine = engine
        self._store = engine.store
        self._rules = RaftLinkRules(engine, engine.store)
        self._self_id = self_node.id
        self._peers = {node.id: node for node in other_nodes}
        self._deliver: Callable | None = None
        self._connected: Callable | None = None
        self._disconnected: Callable | None = None

    # -- called by the engine ------------------------------------------------

    def setOnMessageReceivedCallback(self, callback) -> None:
        self._deliver = callback

    def setOnNodeConnectedCallback(self, callback) -> None:
        self._connected = callback

    def setOnNodeDisconnectedCallback(self, callback) -> None:
        self._disconnected = callback

    def setOnReadonlyNodeConnectedCallback(self, callback) -> None:
        """There are no read-only nodes: every connection is an identified member."""

    def setOnReadonlyNodeDisconnectedCallback(self, callback) -> None:
        """See setOnReadonlyNodeConnectedCallback."""

    def setOnUtilityMessageCallback(self, message, callback) -> None:
        """Administrative commands cannot be sent over the network."""

    def tryGetReady(self) -> None:
        """Open the listener. Called once, by the constructor of the engine."""

    def waitReady(self) -> None:
        """The constructor returns only once the transport is ready."""

    def addNode(self, node) -> None:
        raise RuntimeError("the membership of a Raft cluster is fixed")

    def dropNode(self, node) -> None:
        raise RuntimeError("the membership of a Raft cluster is fixed")

    def send(self, node, message) -> bool:
        if not self.is_connected(node.id):
            return False
        self._store.sync()
        # The engine repeats log entries that are not acknowledged: under
        # back-pressure they are dropped rather than piled up. The parts of a
        # snapshot are only useful together, and are paced by the store.
        return self.transmit(
            node.id, self._rules.outbound(message), droppable="prevLogIdx" in message,
        )

    def destroy(self) -> None:
        """Close every connection."""

    # -- used by subclasses --------------------------------------------------

    def is_connected(self, peer: str) -> bool:
        raise NotImplementedError

    def transmit(self, peer: str, frame: bytes, *, droppable: bool = False) -> bool:
        raise NotImplementedError

    def connected(self, peer: str) -> None:
        """Report a new authenticated connection to the engine."""
        node = self._peers[peer]
        self._store.restart_transfers(node)
        self._connected(node)

    def disconnected(self, peer: str) -> None:
        node = self._peers[peer]
        self._disconnected(node)
        self._engine.lost_contact(node)

    def receive(self, peer: str, frame: bytes) -> None:
        """Validate one frame of an authenticated peer and act on it.

        Raises RaftProtocolError if the peer broke the protocol; the caller
        then closes the connection. Any other error is fatal for this member.
        """
        kind, fields = decode_frame(frame)
        node = self._peers[peer]
        answer = self._rules.inbound(
            peer, kind, fields, lambda message: self._deliver(node, message),
        )
        if answer is not None:
            self._store.sync()
            self.transmit(peer, answer)


def replicated(operation):
    """Turn a state machine method into an operation of the replicated log.

    Calling the method submits a command and waits for its result. The method
    body runs on every member when the command is applied. Parameters whose name
    starts with an underscore are local and are not replicated.
    """
    signature = inspect.signature(operation)

    @functools.wraps(operation)
    def submit(self, *args, sync: bool = True, timeout: float = 10.0, **kwargs):
        if not sync:
            raise ValueError("replicated operations are synchronous")
        bound = signature.bind(self, *args, **kwargs)
        arguments = {
            name: str(value) if isinstance(value, Decimal) else value
            for name, value in list(bound.arguments.items())[1:] if not name.startswith("_")
        }
        return self.submit(operation.__name__, arguments, timeout=timeout)

    submit.replicated_operation = operation
    return submit


class _Outcome:
    """Result of one submitted command, resolved by the tick thread."""

    def __init__(self):
        self._done = threading.Event()
        self.result: Any = None
        self.error: str | None = None

    def resolve(self, result, reason) -> None:
        if reason != _ENGINE.FAIL_REASON.SUCCESS:
            self.error = _REFUSALS.get(reason, "unknown reason")
        self.result = result
        self._done.set()

    def fail(self, reason: str) -> None:
        self.error = reason
        self._done.set()

    def wait(self, timeout: float) -> bool:
        return self._done.wait(timeout)


class RaftNode(_ENGINE.SyncObj):
    """One member of a cluster of fixed membership.

    Subclasses hold the replicated state. They mark their operations with
    :func:`replicated` and implement the ``ReplicatedState`` methods that the
    store uses for snapshots.
    """

    def __init__(
        self,
        node_id: str,
        peer_ids: Iterable[str],
        *,
        cluster_id: str,
        store_dir: str,
        transport: Callable[..., RaftTransport],
        files: OsFiles | None = None,
        background_snapshots: bool = True,
        engine_settings: Mapping[str, Any] | None = None,
    ):
        # Everything the engine may call back is set before it starts: it can
        # replay the whole log as soon as it ticks.
        self._state_lock = threading.RLock()
        self._operations = {
            name: member.replicated_operation
            for name, member in inspect.getmembers(type(self))
            if hasattr(member, "replicated_operation")
        }
        self._waiting: set[_Outcome] = set()
        self._waiting_lock = threading.Lock()
        self._closed: str | None = None
        self.fault: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.transport: RaftTransport | None = None
        self.store = RaftStore(
            store_dir, cluster_id=cluster_id, node_id=node_id, state=self,
            files=files, background_snapshots=background_snapshots,
        )
        try:
            super().__init__(
                _ENGINE.Node(node_id),
                [_ENGINE.Node(peer) for peer in peer_ids],
                conf=_ENGINE.SyncObjConf(**{
                    "autoTick": False,
                    "commandsQueueSize": MAX_PENDING_COMMANDS,
                    "leaderFallbackTimeout": LEADER_FALLBACK_SECONDS,
                    **(engine_settings or {}),
                    "dynamicMembershipChange": False,
                    "journalFile": self.store,
                    "fullDumpFile": self.store,
                    # Only their presence matters: the store does the work.
                    "serializer": self.store,
                    "deserializer": self.store,
                }),
                transportClass=transport,
            )
        except BaseException:
            self.store._destroy()
            raise
        self._idToMethod = {0: self._apply}
        # The leader's answers to forwarded commands are matched by number. If
        # every run of a member counted from zero, a late answer to a command
        # of the previous run could be taken for the answer to a new one.
        self._SyncObj__commandsLocalCounter = _ENGINE.random.getrandbits(52)

    # -- running -------------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name=f"tenir-raft-{self.selfNode.id}", daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self.step(TICK_SECONDS)
        except Exception as exc:
            self.fault = f"{type(exc).__name__}: {exc}"
            logger.critical(
                "Raft member %s stops: %s", self.selfNode.id, self.fault, exc_info=True,
            )
        finally:
            self._release(self.fault or "the Raft member is stopped")

    def step(self, wait: float = 0.0) -> None:
        """Run one tick of the engine and check what it leaves behind."""
        self.doTick(wait)
        # The engine logs and ignores a failure to load a snapshot.
        if self.raftLastApplied < self.store.snapshot_index:
            raise RaftStoreError("the engine did not adopt the snapshot of its store")

    def _release(self, reason: str) -> None:
        with self._waiting_lock:
            self._closed = reason
            waiting, self._waiting = self._waiting, set()
        try:
            self._doDestroy()  # the transport first, then the store
        finally:
            for outcome in waiting:
                outcome.fail(reason)

    def destroy(self) -> None:
        """Stop the member; on return its port and its store are free."""
        self._stop.set()
        if self._thread is None:
            if self._closed is None:
                self._release("the Raft member is stopped")
        elif self._thread is not threading.current_thread():
            self._thread.join()

    # -- commands ------------------------------------------------------------

    def lost_contact(self, node) -> None:
        """The connection to a member has ended. Matters only if it leads us.

        The answers to the commands it was sent will not come: say so now
        instead of when they time out. New commands wait until a leader, the
        same or another one, is heard again.
        """
        if self._getLeader() == node:
            self._SyncObj__raftLeader = None
            self._SyncObj__onLeaderChanged()

    def submit(self, op: str, arguments: Mapping[str, Any], *, timeout: float) -> Any:
        """Replicate one operation and return the result of applying it here."""
        payload = encode_command(op, arguments)
        outcome = _Outcome()
        with self._waiting_lock:
            if self._closed is not None:
                raise RaftUnavailable(self._closed)
            self._waiting.add(outcome)
        try:
            self._applyCommand(payload, outcome.resolve)
            if not outcome.wait(timeout):
                raise RaftUnavailable(f"no outcome within {timeout} seconds")
        finally:
            with self._waiting_lock:
                self._waiting.discard(outcome)
        if outcome.error is not None:
            raise RaftUnavailable(outcome.error)
        return outcome.result

    def _apply(self, command, _doApply: bool = True):
        """Apply one committed command. An exception here stops the member.

        Refusals are ordinary results. An exception means that this member can
        no longer compute the state the others have: going on would diverge.
        """
        with self._state_lock:
            return self._operations[command.op](self, **command.args)

"""Durable state of one Raft member: log, term, vote, commit index, snapshot.

Replaces the journal and dump files of PySyncObj, which are pickled, are not
synchronized to disk before an entry is acknowledged, and can be left truncated
by a crash. The rules enforced here are the ones Raft safety rests on:

* nothing leaves the member before the state it reveals is on disk. The
  transport calls :meth:`RaftStore.sync` before every send, so an acknowledged
  entry, a vote and a term survive a power loss;
* a damaged tail that was never acknowledged is dropped; damage to data that
  had been made durable stops the member instead of shortening its log;
* log compaction and snapshot installation replace whole files atomically;
* a store belongs to one member of one cluster and to one running process.

An error in this module means that the member can no longer be trusted to keep
its promises. :class:`RaftStoreError` is therefore always fatal for the member.
"""
# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
import uuid
import zlib
from typing import Any, NamedTuple, Protocol

from tenir_governance.operations.raft_codec import (
    MAX_SNAPSHOT_BYTES,
    MAX_SNAPSHOT_CHUNK_BYTES,
    LogEntry,
    RaftProtocolError,
    _checked_fields,
    _natural,
    _positive,
    dump_json,
    entry_from_json,
    entry_to_json,
    load_json,
    valid_cluster_id,
    valid_store_id,
    valid_text,
)

logger = logging.getLogger(__name__)

STORE_FORMAT = 1
LOG_FILE = "raft.log"
SNAPSHOT_FILE = "raft.snapshot"
LOCK_FILE = "raft.lock"
# Written by TENIR-Gov 5.7.x and earlier through PySyncObj. They are pickled:
# they are never opened, not even to migrate them.
LEGACY_FILES = ("raft_journal.json", "raft_journal.json.meta", "raft_dump.json")
SNAPSHOT_RETRY_SECONDS = 30.0


class RaftStoreError(RuntimeError):
    """Durable state cannot be read, written or trusted: the member must stop."""


class OsFiles:
    """The few file operations the store needs, with their durability rules."""

    def __init__(self, directory: str):
        self.directory = os.path.abspath(directory)
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        self._handles: dict[str, int] = {}
        self._lock_handle = self._lock(self.path(LOCK_FILE))

    @staticmethod
    def _lock(path: str) -> int:
        """Hold the store for the life of the process, without waiting."""
        handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":  # pragma: no cover - exercised on Windows only
                import msvcrt

                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(handle)
            raise RaftStoreError(
                "Raft store is already used by another node process; two processes "
                "with the same identity could vote twice"
            ) from exc
        return handle

    def path(self, name: str) -> str:
        return os.path.join(self.directory, name)

    def exists(self, name: str) -> bool:
        return os.path.exists(self.path(name))

    def read(self, name: str) -> bytes | None:
        try:
            with open(self.path(name), "rb") as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    def append(self, name: str, data: bytes) -> None:
        handle = self._handles.get(name)
        if handle is None:
            handle = os.open(self.path(name), os.O_WRONLY | os.O_APPEND)
            self._handles[name] = handle
        view = memoryview(data)
        while view:
            view = view[os.write(handle, view):]

    def sync(self, name: str) -> None:
        handle = self._handles.get(name)
        if handle is None:
            handle = os.open(self.path(name), os.O_WRONLY | os.O_APPEND)
            self._handles[name] = handle
        os.fsync(handle)

    def truncate(self, name: str, size: int) -> None:
        self._forget(name)
        handle = os.open(self.path(name), os.O_WRONLY)
        try:
            os.ftruncate(handle, size)
            os.fsync(handle)
        finally:
            os.close(handle)

    def replace(self, name: str, data: bytes) -> None:
        """Atomically replace a file; the new content is durable on return."""
        self._forget(name)
        temporary = self.path(name + ".tmp")
        handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(handle, view):]
            os.fsync(handle)
        finally:
            os.close(handle)
        os.replace(temporary, self.path(name))
        self._sync_directory()

    def _sync_directory(self) -> None:
        if os.name == "nt":  # pragma: no cover - directories cannot be synced there
            return
        handle = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)

    def _forget(self, name: str) -> None:
        handle = self._handles.pop(name, None)
        if handle is not None:
            os.close(handle)

    def close(self) -> None:
        for name in list(self._handles):
            self._forget(name)
        if self._lock_handle is not None:
            os.close(self._lock_handle)
            self._lock_handle = None


# ---------------------------------------------------------------------------
# Snapshot format
# ---------------------------------------------------------------------------

class ReplicatedState(Protocol):
    """What the store needs from the state machine it takes snapshots of."""

    def copy_state(self) -> Any:
        """Return an independent copy of the state; called between two entries."""

    def encode_state(self, state: Any) -> bytes:
        """Encode such a copy. May run in a worker thread."""

    def decode_state(self, raw: bytes) -> Any:
        """Validate encoded state completely, or raise RaftProtocolError."""

    def replace_state(self, state: Any) -> None:
        """Adopt a state returned by decode_state. Must not fail."""


class Snapshot(NamedTuple):
    previous: LogEntry
    last: LogEntry
    state: bytes


class SnapshotChunk(NamedTuple):
    """One part of a snapshot in transit. The engine reads only ``last``."""

    data: bytes
    first: bool
    last: bool
    index: int
    index_term: int
    size: int
    source: str = ""  # the member that sent it, once received


def encode_snapshot(cluster_id: str, previous: LogEntry, last: LogEntry, state: bytes) -> bytes:
    header = dump_json({
        "format": STORE_FORMAT, "cluster": cluster_id,
        "previous": entry_to_json(previous), "last": entry_to_json(last),
    })
    body = header + b"\n" + state
    raw = hashlib.sha256(body).hexdigest().encode("ascii") + b"\n" + body
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise RaftProtocolError("replicated state exceeds the snapshot size limit")
    return raw


def decode_snapshot(raw: bytes, cluster_id: str) -> Snapshot:
    """Check the digest, the cluster and the log boundary of a snapshot."""
    digest, _, body = raw.partition(b"\n")
    if hashlib.sha256(body).hexdigest().encode("ascii") != digest:
        raise RaftProtocolError("snapshot digest does not match its content")
    header, separator, state = body.partition(b"\n")
    if not separator:
        raise RaftProtocolError("snapshot has no state")
    fields = _checked_fields(load_json(header), {
        "format": _positive, "cluster": valid_cluster_id,
        "previous": entry_from_json, "last": entry_from_json,
    }, "snapshot")
    if fields["format"] != STORE_FORMAT:
        raise RaftProtocolError("unsupported snapshot format")
    if fields["cluster"] != cluster_id:
        raise RaftProtocolError("snapshot belongs to another cluster")
    previous, last = fields["previous"], fields["last"]
    if last.index != previous.index + 1 or last.term < previous.term:
        raise RaftProtocolError("snapshot boundary is inconsistent")
    return Snapshot(previous, last, state)


# ---------------------------------------------------------------------------
# Log records
# ---------------------------------------------------------------------------

def _vote(value: Any) -> str | None:
    return None if value is None else valid_text(value)


# Every record also carries its sequence number ("n") and the number of bytes
# that were already durable when it was written ("d"). The latter tells a torn
# tail, which was never acknowledged, from damage to acknowledged data.
_RECORD_FIELDS = {
    "identity": {
        "format": _positive, "cluster": valid_cluster_id,
        "node": valid_text, "store": valid_store_id,
    },
    "entry": {"entry": entry_from_json},
    "cut": {"index": _positive},
    "term": {"term": _natural, "vote": _vote},
    "commit": {"index": _positive},
    "peer": {"peer": valid_text, "store": valid_store_id},
    "mark": {},
}


_RECORD_START = re.compile(rb"[0-9a-f]{8} \{")


class _Record(NamedTuple):
    number: int
    durable: int
    kind: str
    fields: dict[str, Any]


def _encode_record(number: int, durable: int, kind: str, fields: dict[str, Any]) -> bytes:
    body = dump_json({"n": number, "d": durable, "k": kind, **fields})
    return b"%08x %s\n" % (zlib.crc32(body), body)


def _decode_record(line: bytes) -> _Record | None:
    """Return the record, or None when the line is not one we wrote."""
    checksum, separator, body = line.partition(b" ")
    if not separator or checksum != b"%08x" % zlib.crc32(body):
        return None
    try:
        value = load_json(body)
        if type(value) is not dict:
            return None
        kind = value.pop("k", None)
        number, durable = _positive(value.pop("n", None)), _natural(value.pop("d", None))
        if kind not in _RECORD_FIELDS:
            return None
        return _Record(number, durable, kind, _checked_fields(value, _RECORD_FIELDS[kind], kind))
    except RaftProtocolError:
        return None


class RaftStore:
    """Log, term, vote and snapshot of one member.

    The methods in camelCase and the sequence protocol are the journal
    interface that the PySyncObj engine calls; entries are handed to it as
    ``(payload, index, term)`` tuples. The remaining methods serve the
    transport and the snapshot logic.
    """

    def __init__(
        self,
        directory: str,
        *,
        cluster_id: str,
        node_id: str,
        state: ReplicatedState,
        files: OsFiles | None = None,
        background_snapshots: bool = True,
    ):
        self.cluster_id = valid_cluster_id(cluster_id)
        self.node_id = valid_text(node_id)
        self._state = state
        self._background = background_snapshots
        self._files = OsFiles(directory) if files is None else files
        self._failed: str | None = None
        self._entries: list[tuple[bytes, int, int]] = []
        self._term = 0
        self._vote: str | None = None
        self._commit = 1
        self._peers: dict[str, str] = {}
        self.store_id = ""
        self._records = 0        # sequence number of the last record
        self._size = 0           # bytes in the log file
        self._durable = 0        # bytes known to be on disk
        self._dirty = False      # something not on disk must precede any send
        self._rewrite = False    # the log file must be rewritten as a whole
        self._snapshot: Snapshot | None = None
        self._snapshot_lock = threading.Lock()
        self._job: dict[str, Any] | None = None
        self._job_not_before = 0.0
        self.snapshot_error: str | None = None
        self._transfers: dict[Any, dict[str, Any]] = {}
        self._incoming: dict[str, Any] | None = None
        self.transfer_ready = lambda _peer: True
        try:
            self._open()
        except BaseException:
            self._files.close()
            raise

    # -- opening and recovery ------------------------------------------------

    def _open(self) -> None:
        legacy = [name for name in LEGACY_FILES if self._files.exists(name)]
        if legacy:
            raise RaftStoreError(
                "Raft store contains pickled files written by TENIR-Gov 5.7.x or earlier "
                f"({', '.join(legacy)}). They are never read; start from an empty directory."
            )
        try:
            raw_snapshot = self._files.read(SNAPSHOT_FILE)
            raw_log = self._files.read(LOG_FILE)
        except OSError as exc:
            raise RaftStoreError(f"Raft store cannot be read: {exc}") from exc
        if raw_log is None:
            if raw_snapshot is not None:
                raise RaftStoreError("Raft store has a snapshot but no log")
            self.store_id = uuid.uuid4().hex
            self._rewrite_log()
            return
        self._replay(raw_log)
        if raw_snapshot is not None:
            try:
                snapshot = decode_snapshot(raw_snapshot, self.cluster_id)
                state = self._state.decode_state(snapshot.state)
            except RaftProtocolError as exc:
                raise RaftStoreError(f"Raft snapshot is not usable: {exc}") from exc
            self._align_with_snapshot(snapshot)
            self._snapshot = snapshot._replace(state=b"")
            self._state.replace_state(state)
        elif self._entries and self._entries[0][1] != 1:
            raise RaftStoreError("Raft log was compacted but its snapshot is missing")
        self.sync()

    def _replay(self, raw: bytes) -> None:
        records, offset = [], 0
        while offset < len(raw):
            end = raw.find(b"\n", offset)
            record = _decode_record(raw[offset:end]) if end >= 0 else None
            if record is None or record.number != len(records) + 1:
                self._drop_torn_tail(raw, offset, records)
                break
            records.append(record)
            offset = end + 1
        if not records or records[0].kind != "identity":
            raise RaftStoreError("Raft log does not start with its identity")
        for record in records:
            self._apply_record(record)
        self._records, self._size = len(records), offset
        # A process crash can leave written records that never reached the disk.
        self._dirty = True

    def _drop_torn_tail(self, raw: bytes, offset: int, records: list[_Record]) -> None:
        """Cut an unacknowledged tail; refuse damage below the durable end."""
        proven = max((record.durable for record in records), default=0)
        for match in _RECORD_START.finditer(raw, offset):
            later = _decode_record(raw[match.start():raw.find(b"\n", match.start())])
            if later is not None:
                proven = max(proven, later.durable)
        if proven > offset:
            raise RaftStoreError(
                f"Raft log is damaged at byte {offset}, inside data that had been "
                f"made durable up to byte {proven}"
            )
        logger.warning(
            "Raft log of %s ends with an incomplete record: %d unacknowledged bytes dropped",
            self.node_id, len(raw) - offset,
        )
        try:
            self._files.truncate(LOG_FILE, offset)
        except OSError as exc:
            raise RaftStoreError(f"Raft log cannot be repaired: {exc}") from exc

    def _apply_record(self, record: _Record) -> None:
        kind, fields = record.kind, record.fields
        if kind == "identity":
            if record.number != 1 or fields["format"] != STORE_FORMAT:
                raise RaftStoreError("Raft log has an unexpected identity record or format")
            if (fields["cluster"], fields["node"]) != (self.cluster_id, self.node_id):
                raise RaftStoreError(
                    f"Raft store belongs to node {fields['node']!r} of cluster "
                    f"{fields['cluster']!r}, not to {self.node_id!r} of {self.cluster_id!r}"
                )
            self.store_id = fields["store"]
        elif kind == "entry":
            entry = fields["entry"]
            self._check_next(entry.index, entry.term)
            self._entries.append((entry.payload, entry.index, entry.term))
        elif kind == "cut":
            position = fields["index"] - self.first_index
            if not self._entries or position < 0 or fields["index"] <= self._commit:
                raise RaftStoreError("Raft log cuts entries that were committed")
            del self._entries[position:]
        elif kind == "term":
            if fields["term"] < self._term:
                raise RaftStoreError("Raft log goes back to an older term")
            self._term, self._vote = fields["term"], fields["vote"]
        elif kind == "commit":
            if fields["index"] > self.last_index:
                raise RaftStoreError("Raft log commits an entry it does not contain")
            self._commit = max(self._commit, fields["index"])
        elif kind == "peer":
            self._peers[fields["peer"]] = fields["store"]

    def _align_with_snapshot(self, snapshot: Snapshot) -> None:
        """Finish a compaction or an installation that a crash interrupted.

        The snapshot is replaced first and the log second. In between, the log
        may still start earlier than the snapshot (drop the covered prefix and
        keep everything after it) or may not reach it (start from it).
        """
        previous, last = snapshot.previous, snapshot.last
        if self._entries and self.first_index > previous.index:
            raise RaftStoreError("Raft snapshot is older than the start of the log")
        if (
            self._entries and self.last_index >= last.index
            and self.entry_at(previous.index) == previous
            and self.entry_at(last.index) == last
        ):
            if self.first_index < previous.index:
                self._entries = self._entries[previous.index - self.first_index:]
                self._rewrite = True
        else:
            self._entries = [
                (previous.payload, previous.index, previous.term),
                (last.payload, last.index, last.term),
            ]
            self._rewrite = True
        self._commit = max(self._commit, last.index)

    # -- writing -------------------------------------------------------------

    def _fail(self, message: str, cause: BaseException) -> RaftStoreError:
        self._failed = message
        error = RaftStoreError(message)
        error.__cause__ = cause
        return error

    def _check_usable(self) -> None:
        if self._failed is not None:
            raise RaftStoreError(self._failed)

    def _append(self, kind: str, fields: dict[str, Any], *, dirty: bool) -> None:
        self._check_usable()
        if self._rewrite:
            return  # the pending rewrite writes the resulting state instead
        record = _encode_record(self._records + 1, self._durable, kind, fields)
        try:
            self._files.append(LOG_FILE, record)
        except OSError as exc:
            raise self._fail(f"Raft log cannot be written: {exc}", exc) from exc
        self._records += 1
        self._size += len(record)
        self._dirty = self._dirty or dirty

    def _rewrite_log(self) -> None:
        records: list[tuple[str, dict[str, Any]]] = [("identity", {
            "format": STORE_FORMAT, "cluster": self.cluster_id,
            "node": self.node_id, "store": self.store_id,
        })]
        records += [
            ("peer", {"peer": peer, "store": store}) for peer, store in sorted(self._peers.items())
        ]
        records.append(("term", {"term": self._term, "vote": self._vote}))
        records += [
            ("entry", {"entry": entry_to_json(LogEntry(index, term, payload))})
            for payload, index, term in self._entries
        ]
        if self._entries and self._commit <= self.last_index:
            records.append(("commit", {"index": self._commit}))
        data = b"".join(
            _encode_record(number, 0, kind, fields)
            for number, (kind, fields) in enumerate(records, start=1)
        )
        # The file becomes visible only once it is durable as a whole, so it
        # can state that itself: damage below this last record is damage to
        # acknowledged data, not a torn tail.
        data += _encode_record(len(records) + 1, len(data), "mark", {})
        try:
            self._files.replace(LOG_FILE, data)
        except OSError as exc:
            raise self._fail(f"Raft log cannot be rewritten: {exc}", exc) from exc
        self._records, self._size, self._durable = len(records) + 1, len(data), len(data)
        self._dirty = self._rewrite = False

    def sync(self) -> None:
        """Make the current state durable. Called before anything is sent."""
        self._check_usable()
        if self._rewrite:
            self._rewrite_log()
            return
        if not self._dirty:
            return
        try:
            self._files.sync(LOG_FILE)
        except OSError as exc:
            # After a failed fsync the kernel may have dropped the data: the
            # member can no longer know what is on disk.
            raise self._fail(f"Raft log cannot be synchronized: {exc}", exc) from exc
        self._durable = self._size
        self._dirty = False
        # Tells recovery that the bytes before this record were durable. It is
        # not synchronized itself: losing it only loses that information.
        self._append("mark", {}, dirty=False)

    # -- reading -------------------------------------------------------------

    @property
    def first_index(self) -> int:
        return self._entries[0][1] if self._entries else 0

    @property
    def last_index(self) -> int:
        return self._entries[-1][1] if self._entries else 0

    def entry_at(self, index: int) -> LogEntry | None:
        position = index - self.first_index
        if not self._entries or not 0 <= position < len(self._entries):
            return None
        payload, entry_index, term = self._entries[position]
        return LogEntry(entry_index, term, payload)

    def _check_next(self, index: int, term: int) -> None:
        if self._entries and (index != self.last_index + 1 or term < self._entries[-1][2]):
            raise RaftStoreError(
                f"entry {index} of term {term} does not follow entry {self.last_index} "
                f"of term {self._entries[-1][2]}"
            )

    def pin_peer(self, peer: str, store_id: str) -> bool:
        """Remember which store a peer runs on; False if it now has another one.

        A member that lost its store has forgotten its votes and the entries it
        acknowledged. Counting it as the same member could elect two leaders or
        lose committed entries, so it is refused, not silently readmitted.
        """
        known = self._peers.get(peer)
        if known is None:
            self._peers[peer] = store_id
            self._append("peer", {"peer": peer, "store": store_id}, dirty=True)
            return True
        return known == store_id

    # -- journal interface of the engine -------------------------------------

    def __len__(self) -> int:
        return len(self._entries)

    def __getitem__(self, item):
        return self._entries[item]

    def add(self, command: bytes, idx: int, term: int) -> None:
        self._check_next(idx, term)
        self._entries.append((command, idx, term))
        self._append("entry", {"entry": entry_to_json(LogEntry(idx, term, command))}, dirty=True)

    def deleteEntriesFrom(self, entryFrom: int) -> None:
        if entryFrom >= len(self._entries):
            return
        index = self._entries[entryFrom][1]
        if index <= self._commit:
            raise RaftStoreError(f"refusing to cut committed entry {index}")
        del self._entries[entryFrom:]
        self._append("cut", {"index": index}, dirty=True)

    def deleteEntriesTo(self, entryTo: int) -> None:
        if entryTo > 0:
            self._entries = self._entries[entryTo:]
            self._rewrite = True

    def clear(self) -> None:
        self._entries = []
        self._rewrite = True

    def setRaftCommitIndex(self, raftCommitIndex: int) -> None:
        if raftCommitIndex <= self._commit or raftCommitIndex > self.last_index:
            return
        # An entry is applied right after this call: it must be durable here.
        self.sync()
        self._commit = raftCommitIndex
        self._append("commit", {"index": raftCommitIndex}, dirty=False)

    def getRaftCommitIndex(self) -> int:
        return self._commit

    def setCurrentTerm(self, term: int, votedForNodeId: str | None) -> None:
        if (term, votedForNodeId) == (self._term, self._vote):
            return
        if term < self._term:
            raise RaftStoreError("refusing to go back to an older term")
        self._term, self._vote = term, votedForNodeId
        self._append("term", {"term": term, "vote": votedForNodeId}, dirty=True)

    def getCurrentTerm(self) -> int:
        return self._term

    def getVotedForNodeId(self) -> str | None:
        return self._vote

    def onOneSecondTimer(self) -> None:
        """The engine's hook for lazy persistence. Nothing here is lazy."""

    def _destroy(self) -> None:
        job = self._job
        if job is not None and job.get("thread") is not None:
            job["thread"].join()
        self._files.close()

    # -- snapshot interface of the engine ------------------------------------

    def __fspath__(self) -> str:
        """The engine tests whether this path exists to know if there is a snapshot."""
        return self._files.path(SNAPSHOT_FILE)

    @property
    def snapshot_index(self) -> int:
        return self._snapshot.last.index if self._snapshot is not None else 0

    def serialize(self, data, id_) -> None:
        """Start a snapshot of the state after the two given applied entries."""
        if self._job is not None or time.monotonic() < self._job_not_before:
            return
        _, last, previous, _ = data
        job = {
            "id": id_,
            "last": LogEntry(last[1], last[2], last[0]),
            "previous": LogEntry(previous[1], previous[2], previous[0]),
            "state": self._state.copy_state(),
            "done": False, "error": None, "thread": None,
        }
        self._job = job
        if self._background:
            job["thread"] = threading.Thread(
                target=self._write_snapshot, args=(job,), name="tenir-raft-snapshot", daemon=True,
            )
            job["thread"].start()
        else:
            self._write_snapshot(job)

    def _write_snapshot(self, job: dict[str, Any]) -> None:
        try:
            raw = encode_snapshot(
                self.cluster_id, job["previous"], job["last"],
                self._state.encode_state(job["state"]),
            )
            with self._snapshot_lock:
                # A newer snapshot may have been installed from the leader.
                if job["last"].index > self.snapshot_index:
                    self._files.replace(SNAPSHOT_FILE, raw)
                    self._snapshot = Snapshot(job["previous"], job["last"], b"")
        except Exception as exc:
            job["error"] = exc
        finally:
            job["state"] = None
            job["done"] = True

    def checkSerializing(self):
        """Report a finished snapshot to the engine, which then compacts the log."""
        job = self._job
        if job is None:
            return 0, None                # NOT_SERIALIZING
        if not job["done"]:
            return 1, job["id"]           # SERIALIZING
        self._job = None
        if job["error"] is not None:
            # The log is kept as it is, so nothing is lost: try again later.
            self.snapshot_error = str(job["error"])
            self._job_not_before = time.monotonic() + SNAPSHOT_RETRY_SECONDS
            logger.error("Raft snapshot of %s failed: %s", self.node_id, job["error"])
            return 3, job["id"]           # FAILED
        self.snapshot_error = None
        return 2, job["id"]               # SUCCESS

    def deserialize(self):
        """Return the log boundary of the snapshot that has just been adopted."""
        previous, last = self._snapshot.previous, self._snapshot.last
        return (
            None,
            (last.payload, last.index, last.term),
            (previous.payload, previous.index, previous.term),
            (),
        )

    def getTransmissionData(self, transmissionID) -> SnapshotChunk | None:
        """Next part of the snapshot for a peer that is behind the log."""
        if not self.transfer_ready(transmissionID):
            return None
        transfer = self._transfers.get(transmissionID)
        if transfer is None:
            with self._snapshot_lock:
                if self._snapshot is None:
                    return None
                try:
                    raw = self._files.read(SNAPSHOT_FILE) or b""
                    boundary = decode_snapshot(raw, self.cluster_id).last
                except (OSError, RaftProtocolError) as exc:
                    raise self._fail(f"Raft snapshot cannot be read back: {exc}", exc) from exc
            transfer = {"raw": raw, "sent": 0, "index": boundary.index, "term": boundary.term}
            self._transfers[transmissionID] = transfer
        sent, raw = transfer["sent"], transfer["raw"]
        data = raw[sent:sent + MAX_SNAPSHOT_CHUNK_BYTES]
        transfer["sent"] = sent + len(data)
        last = transfer["sent"] >= len(raw)
        if last:
            del self._transfers[transmissionID]
        return SnapshotChunk(data, sent == 0, last, transfer["index"], transfer["term"], len(raw))

    def cancelTransmisstion(self, id_) -> None:  # the engine's spelling
        self._transfers.pop(id_, None)

    def restart_transfers(self, peer) -> None:
        """A new connection to a peer: parts sent over the old one may be lost."""
        self.cancelTransmisstion(peer)
        if self._incoming is not None and self._incoming["identity"][0] == peer.id:
            self._incoming = None

    def setTransmissionData(self, chunk: SnapshotChunk | None) -> bool:
        """Collect a snapshot sent by the leader; adopt it once it is complete."""
        if chunk is None:
            return False
        identity = (chunk.source, chunk.index, chunk.index_term, chunk.size)
        if chunk.first:
            self._incoming = {"identity": identity, "raw": bytearray()}
        incoming = self._incoming
        if incoming is None:
            return False  # we joined in the middle of a transfer: wait for a new one
        if incoming["identity"] != identity or len(incoming["raw"]) + len(chunk.data) > chunk.size:
            self._incoming = None
            raise RaftProtocolError("snapshot parts do not belong together")
        incoming["raw"] += chunk.data
        if not chunk.last:
            return False
        self._incoming = None
        raw = bytes(incoming["raw"])
        if len(raw) != chunk.size:
            raise RaftProtocolError("snapshot is incomplete")
        snapshot = decode_snapshot(raw, self.cluster_id)
        if (snapshot.last.index, snapshot.last.term) != (chunk.index, chunk.index_term):
            raise RaftProtocolError("snapshot is not the one that was announced")
        if snapshot.last.index <= self._commit:
            raise RaftProtocolError("snapshot would roll back committed entries")
        state = self._state.decode_state(snapshot.state)
        with self._snapshot_lock:
            try:
                self._files.replace(SNAPSHOT_FILE, raw)
            except OSError as exc:
                raise self._fail(f"Raft snapshot cannot be installed: {exc}", exc) from exc
            self._snapshot = snapshot._replace(state=b"")
        self._state.replace_state(state)
        # Everything a snapshot contains is committed. The engine replaces the
        # log entries with this boundary right after this call.
        self._commit = snapshot.last.index
        return True

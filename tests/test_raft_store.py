"""Durable state of a Raft member: crashes, damage, misuse.

These tests need no Raft engine and no cryptography package. Crashes combined
with elections and network faults are covered by test_raft_simulation.py.
"""
import errno
import os
import pickle
import random
import shutil

import pytest

from tenir_governance.operations.raft_codec import (
    NOOP_PAYLOAD, LogEntry, RaftProtocolError, encode_command,
)
from tenir_governance.operations.raft_store import (
    LOG_FILE, SNAPSHOT_FILE, OsFiles, RaftStore, RaftStoreError, SnapshotChunk,
)

COMMAND = encode_command("read_barrier", {})


class Words:
    """A minimal replicated state: a string."""

    def __init__(self, text="empty"):
        self.text = text

    def copy_state(self):
        return self.text

    def encode_state(self, state):
        return state.encode()

    def decode_state(self, raw):
        if not raw.isalpha():
            raise RaftProtocolError("not a word")
        return raw.decode()

    def replace_state(self, state):
        self.text = state


def _open(directory, *, node="n1", cluster="c1", state=None, files=None):
    return RaftStore(
        os.fspath(directory), cluster_id=cluster, node_id=node, state=state or Words(),
        files=files, background_snapshots=False,
    )


def _fill(store, last, first=1, term=1):
    for index in range(first, last + 1):
        store.add(NOOP_PAYLOAD if index % 3 == 1 else COMMAND, index, term)


def _content(store):
    return store.getCurrentTerm(), store.getVotedForNodeId(), store[:], store.getRaftCommitIndex()


def _snapshot(store, last):
    """Take a snapshot after entry ``last`` the way the engine does."""
    entries = {entry[1]: entry for entry in store[:]}
    store.serialize((None, entries[last], entries[last - 1], None), last - 1)
    assert store.checkSerializing() == (2, last - 1)
    store.deleteEntriesTo(last - 1 - store.first_index)


# ---------------------------------------------------------------------------
# Restart
# ---------------------------------------------------------------------------

def test_everything_revealed_to_others_survives_a_restart(tmp_path):
    store = _open(tmp_path)
    _fill(store, 5)
    store.setCurrentTerm(4, "n2")
    store.setRaftCommitIndex(3)
    assert store.pin_peer("n2", "a" * 32)
    store.sync()
    before, identity = _content(store), store.store_id
    store._destroy()

    again = _open(tmp_path)
    assert _content(again) == before
    assert again.store_id == identity
    assert again.pin_peer("n2", "a" * 32)
    assert not again.pin_peer("n2", "b" * 32), "a peer that lost its store is not the same member"
    again._destroy()


def test_a_cut_tail_stays_cut(tmp_path):
    store = _open(tmp_path)
    _fill(store, 6)
    store.setRaftCommitIndex(3)
    store.deleteEntriesFrom(4)
    store.add(COMMAND, 5, 2)
    store.sync()
    before = _content(store)
    store._destroy()
    again = _open(tmp_path)
    assert _content(again) == before
    assert [(index, term) for _, index, term in again[:]] == [(1, 1), (2, 1), (3, 1), (4, 1), (5, 2)]
    again._destroy()


def test_a_snapshot_replaces_the_beginning_of_the_log(tmp_path):
    state = Words("before")
    store = _open(tmp_path, state=state)
    _fill(store, 9)
    store.setRaftCommitIndex(8)
    state.text = "after"
    _snapshot(store, 7)
    store.sync()
    before = _content(store)
    assert (store.first_index, store.last_index, store.snapshot_index) == (6, 9, 7)
    store._destroy()

    restored = Words()
    again = _open(tmp_path, state=restored)
    assert _content(again) == before
    assert restored.text == "after"
    again._destroy()


@pytest.mark.parametrize("log_state", ["not rewritten", "rewritten"])
def test_a_crash_between_snapshot_and_compaction_loses_nothing(tmp_path, log_state):
    """The snapshot is replaced first, the log second: both orders must open."""
    store = _open(tmp_path)
    _fill(store, 9)
    store.setRaftCommitIndex(8)
    store.sync()
    old_log = (tmp_path / LOG_FILE).read_bytes()
    _snapshot(store, 7)
    store.sync()
    store._destroy()
    if log_state == "not rewritten":
        (tmp_path / LOG_FILE).write_bytes(old_log)
    again = _open(tmp_path)
    assert (again.first_index, again.last_index, again.getRaftCommitIndex()) == (6, 9, 8)
    again._destroy()


def test_a_failed_snapshot_keeps_the_log(tmp_path):
    class Full(OsFiles):
        def replace(self, name, data):
            if name == SNAPSHOT_FILE:
                raise OSError(errno.ENOSPC, "no space left")
            super().replace(name, data)

    store = _open(tmp_path, files=Full(os.fspath(tmp_path)))
    _fill(store, 9)
    store.setRaftCommitIndex(8)
    store.serialize((None, store[7], store[6], None), 7)
    assert store.checkSerializing() == (3, 7)
    assert "no space left" in store.snapshot_error
    assert (store.first_index, store.last_index) == (1, 9)
    store._destroy()


# ---------------------------------------------------------------------------
# Damage
# ---------------------------------------------------------------------------

def _damaged_copy(source, target, data):
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target)
    (target / LOG_FILE).write_bytes(data)


def test_a_torn_tail_is_dropped_at_every_possible_length(tmp_path):
    """Power fails while an unacknowledged record is written."""
    original = tmp_path / "original"
    store = _open(original)
    _fill(store, 4)
    store.sync()
    durable = _content(store)
    kept = len((original / LOG_FILE).read_bytes())
    _fill(store, 5, first=5)
    store._destroy()
    data = (original / LOG_FILE).read_bytes()
    assert len(data) > kept
    for size in range(kept, len(data)):
        _damaged_copy(original, tmp_path / "copy", data[:size])
        again = _open(tmp_path / "copy")
        assert _content(again) == durable
        again.add(COMMAND, 5, 1)  # and it goes on from there
        again.sync()
        again._destroy()
        again = _open(tmp_path / "copy")
        assert again.last_index == 5
        again._destroy()


def test_damage_to_acknowledged_data_is_never_accepted(tmp_path):
    """Change any one byte below the durable end: the member must not start.

    Shortening the log instead, as if the rest had never been acknowledged,
    would let a committed entry disappear from a majority.
    """
    original = tmp_path / "original"
    store = _open(original)
    _fill(store, 4)
    store.setCurrentTerm(2, "n2")
    store.sync()
    store._destroy()
    data = (original / LOG_FILE).read_bytes()
    last_record = data.rstrip(b"\n").rfind(b"\n") + 1  # the mark written after the sync
    rng = random.Random(3)
    for position in range(last_record):
        damaged = bytearray(data)
        damaged[position] ^= rng.randint(1, 255)
        _damaged_copy(original, tmp_path / "copy", bytes(damaged))
        with pytest.raises(RaftStoreError):
            _open(tmp_path / "copy")


@pytest.mark.parametrize("damage", ["changed", "cut", "missing", "other cluster", "old"])
def test_a_snapshot_that_cannot_be_trusted_stops_the_member(tmp_path, damage):
    store = _open(tmp_path)
    _fill(store, 9)
    store.setRaftCommitIndex(9)
    _snapshot(store, 4)
    store.sync()
    old = (tmp_path / SNAPSHOT_FILE).read_bytes()
    _snapshot(store, 8)
    store.sync()
    store._destroy()
    path = tmp_path / SNAPSHOT_FILE
    if damage == "changed":
        path.write_bytes(path.read_bytes().replace(b"empty", b"emptx"))
    elif damage == "cut":
        path.write_bytes(path.read_bytes()[:-1])
    elif damage == "missing":
        path.unlink()
    elif damage == "other cluster":
        other = _open(tmp_path / "other", cluster="c2")
        _fill(other, 9)
        other.setRaftCommitIndex(9)
        _snapshot(other, 8)
        other._destroy()
        path.write_bytes((tmp_path / "other" / SNAPSHOT_FILE).read_bytes())
    else:
        path.write_bytes(old)
    with pytest.raises(RaftStoreError):
        _open(tmp_path)


def test_after_a_failed_synchronization_nothing_works_any_more(tmp_path):
    class Failing(OsFiles):
        broken = False

        def sync(self, name):
            if self.broken:
                raise OSError(errno.EIO, "input/output error")
            super().sync(name)

    files = Failing(os.fspath(tmp_path))
    store = _open(tmp_path, files=files)
    _fill(store, 2)
    files.broken = True
    with pytest.raises(RaftStoreError):
        store.sync()
    files.broken = False
    for action in (store.sync, lambda: store.add(COMMAND, 3, 1), lambda: store.setCurrentTerm(9, None)):
        with pytest.raises(RaftStoreError):
            action()
    store._destroy()


# ---------------------------------------------------------------------------
# Misuse
# ---------------------------------------------------------------------------

def test_a_store_belongs_to_one_member_of_one_cluster(tmp_path):
    _open(tmp_path)._destroy()
    for identity in ({"node": "n2"}, {"cluster": "c2"}):
        with pytest.raises(RaftStoreError, match="belongs to"):
            _open(tmp_path, **identity)


def test_a_store_belongs_to_one_running_process(tmp_path):
    store = _open(tmp_path)
    with pytest.raises(RaftStoreError, match="already used"):
        _open(tmp_path)
    store._destroy()
    _open(tmp_path)._destroy()


@pytest.mark.parametrize("name", ["raft_journal.json", "raft_journal.json.meta", "raft_dump.json"])
def test_pickled_files_of_earlier_versions_are_refused_unread(tmp_path, name):
    witness = tmp_path / "executed"

    class Exploit:
        def __reduce__(self):
            return os.mkdir, (os.fspath(witness),)

    (tmp_path / name).write_bytes(pickle.dumps(Exploit()))
    with pytest.raises(RaftStoreError, match="never read"):
        _open(tmp_path)
    assert not witness.exists()


def test_the_log_refuses_what_raft_never_does(tmp_path):
    store = _open(tmp_path)
    _fill(store, 5)
    store.setCurrentTerm(3, None)
    store.setRaftCommitIndex(4)
    with pytest.raises(RaftStoreError, match="committed"):
        store.deleteEntriesFrom(3)
    with pytest.raises(RaftStoreError, match="follow"):
        store.add(COMMAND, 7, 3)
    with pytest.raises(RaftStoreError, match="follow"):
        store.add(COMMAND, 6, 0)
    with pytest.raises(RaftStoreError, match="older term"):
        store.setCurrentTerm(2, None)
    store._destroy()


# ---------------------------------------------------------------------------
# Snapshot transfer
# ---------------------------------------------------------------------------

@pytest.fixture
def transfer(tmp_path, monkeypatch):
    """A leader with a snapshot in several parts, and an empty follower."""
    monkeypatch.setattr("tenir_governance.operations.raft_store.MAX_SNAPSHOT_CHUNK_BYTES", 50)
    leader = _open(tmp_path / "leader", state=Words("sent"))
    _fill(leader, 9)
    leader.setRaftCommitIndex(8)
    _snapshot(leader, 7)
    state = Words()
    follower = _open(tmp_path / "follower", node="n2", state=state)
    _fill(follower, 1)
    parts = []
    while not parts or not parts[-1].last:
        parts.append(leader.getTransmissionData("n2")._replace(source="n1"))
    assert len(parts) > 2
    yield follower, state, parts
    leader._destroy()
    follower._destroy()


def test_a_snapshot_is_adopted_only_when_complete(transfer):
    follower, state, parts = transfer
    for part in parts[:-1]:
        assert follower.setTransmissionData(part) is False
        assert state.text == "empty"
    assert follower.setTransmissionData(parts[-1]) is True
    assert state.text == "sent"
    assert (follower.snapshot_index, follower.getRaftCommitIndex()) == (7, 7)


@pytest.mark.parametrize("change", [
    lambda parts: parts[:1] + parts[2:],                                    # a part is missing
    lambda parts: parts[:2] + parts[1:],                                    # a part is repeated
    lambda parts: [*parts[:-1], parts[-1]._replace(data=b"x" * len(parts[-1].data))],
    lambda parts: [part._replace(index=8) for part in parts],               # another boundary
    lambda parts: [part._replace(size=part.size + 1) for part in parts],
    lambda parts: [parts[0], *(part._replace(source="n3") for part in parts[1:])],
])
def test_a_wrong_snapshot_is_refused(transfer, change):
    follower, state, parts = transfer
    with pytest.raises(RaftProtocolError):
        for part in change(parts):
            follower.setTransmissionData(part)
    assert (state.text, follower.snapshot_index) == ("empty", 0)


def test_a_snapshot_with_invalid_state_is_refused(tmp_path, transfer):
    follower, state, _parts = transfer
    hostile = _open(tmp_path / "hostile", node="n3", state=Words("not a word"))
    _fill(hostile, 9)
    hostile.setRaftCommitIndex(8)
    _snapshot(hostile, 7)
    with pytest.raises(RaftProtocolError, match="not a word"):
        while True:
            follower.setTransmissionData(hostile.getTransmissionData("n2")._replace(source="n3"))
    assert (state.text, follower.snapshot_index) == ("empty", 0)
    hostile._destroy()


def test_a_transfer_does_not_continue_over_another_connection(transfer):
    follower, state, parts = transfer

    class Peer:
        id = "n1"

    follower.setTransmissionData(parts[0])
    follower.restart_transfers(Peer)
    for part in parts[1:]:
        assert follower.setTransmissionData(part) is False
    assert state.text == "empty"
    for part in parts:
        adopted = follower.setTransmissionData(part)
    assert adopted and state.text == "sent"


def test_a_snapshot_never_takes_back_committed_entries(transfer):
    follower, _state, parts = transfer
    _fill(follower, 8, first=2)
    follower.setRaftCommitIndex(8)
    with pytest.raises(RaftProtocolError, match="roll back"):
        for part in parts:
            follower.setTransmissionData(part)


def test_a_part_in_the_middle_of_nowhere_is_ignored(transfer):
    follower, _state, _parts = transfer
    assert follower.setTransmissionData(SnapshotChunk(b"x", False, True, 7, 1, 50, "n1")) is False


def test_entries_are_read_back_by_index(tmp_path):
    store = _open(tmp_path)
    assert store.entry_at(1) is None
    _fill(store, 3)
    assert store.entry_at(3) == LogEntry(3, 1, COMMAND)
    assert store.entry_at(0) is None and store.entry_at(4) is None
    store._destroy()

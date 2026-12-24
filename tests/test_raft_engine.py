"""The consensus algorithm of PySyncObj, and nothing else of that package."""
import inspect
import pickle
import shutil
import sys
import threading
import time
import types
from pathlib import Path

import pytest

pytest.importorskip("pysyncobj")

import pysyncobj.syncobj as published
from tenir_governance.operations import raft_engine
from tenir_governance.operations.raft_backend import _RaftStateMachine
from tenir_governance.operations.raft_codec import COMMAND_FIELDS, NOOP_PAYLOAD, RaftProtocolError
from tenir_governance.operations.raft_engine import RaftTransport, RaftUnavailable

ENGINE = raft_engine._ENGINE


class Silence(RaftTransport):
    """No peer ever answers."""

    def is_connected(self, peer):
        return False


def _member(directory, peers=()):
    return _RaftStateMachine(
        "n1", list(peers), cluster_id="c1", store_dir=str(directory),
        transport=Silence, background_snapshots=False,
    )


@pytest.fixture
def member(tmp_path):
    """A cluster of one, which decides alone and at once."""
    node = _member(tmp_path)
    node.start()
    assert node.submit("read_barrier", {}, timeout=10) == "CONFIRMED"
    yield node
    node.destroy()


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------

def test_the_engine_is_a_private_copy():
    assert ENGINE not in sys.modules.values()
    assert ENGINE.SyncObj is not published.SyncObj
    assert isinstance(published.pickle, types.ModuleType), "the public module is not modified"


@pytest.mark.parametrize("raw", [pickle.dumps({"a": 1}), pickle.dumps((0, ("x",)), protocol=0), b"{}", b""])
def test_the_engine_cannot_unpickle(raw):
    with pytest.raises(RaftProtocolError):
        ENGINE.pickle.loads(raw)


@pytest.mark.parametrize("name", ["addNodeToCluster", "removeNodeFromCluster"])
def test_the_engine_cannot_pickle(name):
    """Administrative commands are the ones it encodes by itself."""
    configured_to_allow_them = types.SimpleNamespace(
        _SyncObj__conf=types.SimpleNamespace(dynamicMembershipChange=True),
        _applyCommand=lambda *_arguments: pytest.fail("a membership change was submitted"),
    )
    with pytest.raises(RaftProtocolError, match="must not serialize"):
        getattr(ENGINE.SyncObj, name)(configured_to_allow_them, ENGINE.Node("n9"))


@pytest.mark.parametrize("name", list(raft_engine.REVIEWED_ENGINE_SOURCES))
def test_a_source_that_was_not_reviewed_is_not_run(tmp_path, monkeypatch, name):
    copy = tmp_path / "pysyncobj"
    shutil.copytree(Path(published.__file__).parent, copy)
    package = types.SimpleNamespace(submodule_search_locations=[str(copy)])
    monkeypatch.setattr(raft_engine.importlib.util, "find_spec", lambda _name: package)
    raft_engine._load_engine()
    with open(copy / name, "a", encoding="ascii") as source:
        source.write("\n")
    with pytest.raises(ImportError, match=f"{name} is not the reviewed source"):
        raft_engine._load_engine()
    (copy / name).unlink()
    with pytest.raises(ImportError, match=f"{name} cannot be read"):
        raft_engine._load_engine()


def test_a_missing_package_says_what_to_install(monkeypatch):
    monkeypatch.setattr(raft_engine.importlib.util, "find_spec", lambda _name: None)
    with pytest.raises(ImportError, match=r"tenir-governance\[raft\]"):
        raft_engine._load_engine()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def test_the_closed_set_of_commands_is_what_the_state_machine_implements():
    operations = {
        name: [
            parameter for parameter in inspect.signature(member.replicated_operation).parameters
            if parameter != "self" and not parameter.startswith("_")
        ]
        for name, member in inspect.getmembers(_RaftStateMachine)
        if hasattr(member, "replicated_operation")
    }
    assert operations == {
        name: sorted(fields, key=operations.get(name, []).index)
        for name, fields in COMMAND_FIELDS.items()
    }


def test_a_command_that_is_not_in_the_schema_is_never_submitted(member):
    last = member.store.last_index
    for op, arguments in (
        ("eval", {}), ("commit", {}), ("commit", {"reservation_id": 1}),
        ("commit", {"reservation_id": "r", "extra": "x"}), ("release", {"reservation_id": "x" * 1025}),
    ):
        with pytest.raises(RaftProtocolError):
            member.submit(op, arguments, timeout=5)
    with pytest.raises(ValueError, match="synchronous"):
        member.commit("r", sync=False)
    assert member.store.last_index == last


class _Executed(Exception):
    pass


class _Trap:
    def __reduce__(self):
        return exec, ("raise __import__('test_raft_engine')._Executed",)


def test_a_pickled_command_stops_the_member_and_does_not_run(member):
    """Even around every check before the log, FM-20's payload stays inert."""
    trap = pickle.dumps(_Trap(), protocol=0)
    with pytest.raises(_Executed):
        pickle.loads(trap)
    outcome = raft_engine._Outcome()
    member._waiting.add(outcome)
    member._applyCommand(b"\x00" + trap, outcome.resolve)
    assert outcome.wait(10)
    assert outcome.error == member.fault
    assert member.fault.startswith("RaftProtocolError")


# ---------------------------------------------------------------------------
# Fail-stop
# ---------------------------------------------------------------------------

def test_an_unexpected_error_stops_the_member(tmp_path, monkeypatch, caplog):
    node = _member(tmp_path)
    monkeypatch.setitem(node._operations, "read_barrier", lambda _self: 1 / 0)
    node.start()
    with pytest.raises(RaftUnavailable, match="ZeroDivisionError"):
        node.submit("read_barrier", {}, timeout=10)
    # It does not try again, does not answer, and has released its store.
    assert node.fault.startswith("ZeroDivisionError")
    assert "stops" in caplog.text
    started = time.monotonic()
    with pytest.raises(RaftUnavailable, match="ZeroDivisionError"):
        node.submit("read_barrier", {}, timeout=10)
    assert time.monotonic() - started < 1
    # The entry is in the log: a corrected member applies it after a restart.
    corrected = _member(tmp_path)
    corrected.start()
    assert corrected.submit("read_barrier", {}, timeout=10) == "CONFIRMED"
    corrected.destroy()
    node.destroy()


def test_requests_that_wait_are_answered_when_the_member_stops(tmp_path):
    node = _member(tmp_path, peers=["n2", "n3"])
    node.start()
    answers = []

    def ask():
        try:
            answers.append(node.submit("read_barrier", {}, timeout=60))
        except RaftUnavailable as exc:
            answers.append(str(exc))

    waiting = [threading.Thread(target=ask) for _ in range(4)]
    for thread in waiting:
        thread.start()
    while len(node._waiting) < len(waiting):
        time.sleep(0.01)
    node.destroy()
    for thread in waiting:
        thread.join(5)
    assert answers == ["the Raft member is stopped"] * 4
    with pytest.raises(RaftUnavailable, match="stopped"):
        node.submit("read_barrier", {}, timeout=60)
    node.destroy()  # harmless twice


def test_a_member_that_never_started_can_be_stopped(tmp_path):
    node = _member(tmp_path)
    node.destroy()
    _member(tmp_path).destroy()


def test_without_a_majority_there_is_no_answer(tmp_path):
    node = _member(tmp_path, peers=["n2", "n3"])
    node.start()
    with pytest.raises(RaftUnavailable, match="no outcome within"):
        node.submit("read_barrier", {}, timeout=0.5)
    assert node.raftLastApplied == 1 and node.store[:] == [(NOOP_PAYLOAD, 1, 0)]
    node.destroy()

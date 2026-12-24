"""What a Raft member accepts from an authenticated peer, rule by rule.

A real member (engine, store, state machine) receives hand-written frames from
its peers. Every situation below is one in which the consensus engine alone
would lose, invent or wrongly confirm something.
"""
import pytest

pytest.importorskip("pysyncobj")

from tenir_governance.operations.raft_backend import _RaftStateMachine
from tenir_governance.operations.raft_codec import (
    NOOP_PAYLOAD, LogEntry, RaftProtocolError, decode_frame, encode_command, encode_frame,
)
from tenir_governance.operations.raft_engine import RaftTransport


def _command(number):
    return encode_command("register_resource", {"resource_id": f"r{number}", "capacity": "10"})


def _entries(first, last, term):
    return [LogEntry(index, term, _command(index)) for index in range(first, last + 1)]


class Wire(RaftTransport):
    """Every peer is connected; what the member sends is kept for inspection."""

    def __init__(self, engine, self_node, other_nodes):
        super().__init__(engine, self_node, other_nodes)
        self.sent = []

    def is_connected(self, peer):
        return True

    def transmit(self, peer, frame, *, droppable=False):
        self.sent.append((peer, *decode_frame(frame)))
        return True


class Bench:
    """One member, and the test in the place of all its peers."""

    def __init__(self, directory, peers=("n2", "n3")):
        self.peers = peers
        self.node = _RaftStateMachine(
            "n1", list(peers), cluster_id="c1", store_dir=str(directory),
            transport=Wire, background_snapshots=False,
        )
        for peer in peers:
            self.node.transport.connected(peer)

    def receive(self, peer, kind, **fields):
        """Deliver one frame and return what the member sends back."""
        self.node.transport.sent.clear()
        self.node.transport.receive(peer, encode_frame(kind, **fields))
        return [(kind, body) for to, kind, body in self.node.transport.sent if to == peer]

    def append(self, peer, *, term, prev, entries=(), commit=1):
        return self.receive(
            peer, "append", term=term, commit=commit,
            prev_index=prev[0], prev_term=prev[1], entries=list(entries),
        )

    def log(self):
        return [(index, term) for _, index, term in self.node.store[:]]

    def campaign(self):
        """Let the election timeout expire; return the term of the candidacy."""
        self.node._SyncObj__raftElectionDeadline = 0
        self.node.step()
        return self.node.raftCurrentTerm

    def lead(self):
        term = self.campaign()
        for peer in self.peers[:len(self.peers) // 2]:
            self.receive(peer, "vote_grant", term=term)
        assert self.node._isLeader()
        return term


@pytest.fixture
def bench(tmp_path):
    member = Bench(tmp_path)
    yield member
    member.node.destroy()


# ---------------------------------------------------------------------------
# Entries
# ---------------------------------------------------------------------------

def test_a_repeated_message_does_not_shorten_the_log(bench):
    """The engine cuts after the last entry of any message, even an old one."""
    assert bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 6, 5)) == [
        ("append_reply", {"term": 5, "next": 7, "accepted": True}),
    ]
    assert bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 3, 5)) == [
        ("append_reply", {"term": 5, "next": 4, "accepted": True}),
    ]
    assert bench.append("n2", term=5, prev=(3, 5)) == [
        ("append_reply", {"term": 5, "next": 4, "accepted": True}),
    ]
    assert bench.log() == [(1, 0)] + [(index, 5) for index in range(2, 7)]


def test_only_what_conflicts_is_replaced(bench):
    bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 6, 5))
    replies = bench.append("n3", term=6, prev=(2, 5), entries=_entries(3, 4, 5) + _entries(5, 5, 6))
    assert replies == [("append_reply", {"term": 6, "next": 6, "accepted": True})]
    assert bench.log() == [(1, 0), (2, 5), (3, 5), (4, 5), (5, 6)]


def test_nothing_is_committed_that_was_not_compared_with_the_leader(bench):
    """Entries 4 to 6 are the abandoned tail of a deposed leader."""
    bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 6, 5))
    bench.append("n3", term=6, prev=(1, 0), entries=_entries(2, 3, 5), commit=6)
    assert bench.node.raftCommitIndex == 3
    bench.append("n3", term=6, prev=(3, 5), commit=6)
    assert bench.node.raftCommitIndex == 3


@pytest.mark.parametrize("prev", [(4, 9), (12, 9)])
def test_a_mismatch_asks_for_what_follows_the_committed_entries(bench, prev):
    bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 6, 5), commit=3)
    assert bench.append("n3", term=9, prev=prev) == [
        ("append_reply", {"term": 9, "next": 4, "accepted": False}),
    ]
    assert len(bench.log()) == 6


@pytest.mark.parametrize("prev,entries", [
    ((2, 5), [LogEntry(3, 6, _command(3))]),   # replaces entry 3
    ((3, 4), []),                              # says that entry 3 has another term
])
def test_a_committed_entry_cannot_be_taken_back(bench, prev, entries):
    bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 6, 5), commit=3)
    log = bench.log()
    with pytest.raises(RaftProtocolError, match="committed entry"):
        bench.append("n3", term=6, prev=prev, entries=entries)
    assert bench.log() == log


@pytest.mark.parametrize("prev,entries,reason", [
    ((1, 0), [LogEntry(3, 5, NOOP_PAYLOAD)], "not consecutive"),
    ((1, 0), [LogEntry(2, 5, NOOP_PAYLOAD), LogEntry(2, 5, NOOP_PAYLOAD)], "not consecutive"),
    ((1, 0), [LogEntry(2, 5, NOOP_PAYLOAD), LogEntry(3, 4, NOOP_PAYLOAD)], "not consecutive"),
    ((1, 0), [LogEntry(2, 6, NOOP_PAYLOAD)], "not consecutive"),
    ((1, 6), [], "future"),
])
def test_impossible_entries_are_refused(bench, prev, entries, reason):
    with pytest.raises(RaftProtocolError, match=reason):
        bench.append("n2", term=5, prev=prev, entries=entries)
    assert bench.log() == [(1, 0)]


def test_one_index_and_term_never_mean_two_commands(bench):
    bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 3, 5))
    with pytest.raises(RaftProtocolError, match="share an index and a term"):
        bench.append("n2", term=5, prev=(1, 0), entries=[LogEntry(2, 5, _command(99))])


# ---------------------------------------------------------------------------
# Leadership
# ---------------------------------------------------------------------------

def test_a_member_votes_once_per_term_also_after_a_restart(tmp_path):
    bench = Bench(tmp_path)
    request = {"term": 7, "last_index": 1, "last_term": 0}
    assert bench.receive("n2", "vote_request", **request) == [("vote_grant", {"term": 7})]
    assert bench.receive("n3", "vote_request", **request) == []
    bench.node.destroy()
    bench = Bench(tmp_path)
    assert bench.receive("n3", "vote_request", **request) == []
    bench.node.destroy()


def test_one_peer_cannot_vote_twice(tmp_path):
    """The engine counts votes without looking at who sent them."""
    bench = Bench(tmp_path, peers=("n2", "n3", "n4", "n5"))
    term = bench.campaign()
    for _ in range(4):
        bench.receive("n2", "vote_grant", term=term)
    assert not bench.node._isLeader()
    bench.receive("n3", "vote_grant", term=term)
    assert bench.node._isLeader()
    bench.node.destroy()


def test_an_old_vote_does_not_count(bench):
    term = bench.campaign()
    assert bench.campaign() == term + 1
    bench.receive("n2", "vote_grant", term=term)
    assert not bench.node._isLeader()


def test_an_acknowledgement_of_an_earlier_leadership_does_not_count(bench):
    """The engine's acknowledgements carry no term: a late one would commit."""
    first_term = bench.lead()
    last = bench.node.store.last_index
    bench.append("n3", term=first_term + 1, prev=(1, 0))
    assert not bench.node._isLeader()
    bench.lead()
    late = {"term": first_term, "next": last + 1, "accepted": True}
    bench.receive("n2", "append_reply", **late)
    bench.node.step()
    assert bench.node.raftCommitIndex == 1
    bench.receive("n2", "append_reply", term=bench.node.raftCurrentTerm, accepted=True,
                  next=bench.node.store.last_index + 1)
    bench.node.step()
    assert bench.node.raftCommitIndex == bench.node.store.last_index


def test_entries_that_do_not_exist_cannot_be_acknowledged(bench):
    term = bench.lead()
    with pytest.raises(RaftProtocolError, match="do not exist"):
        bench.receive("n2", "append_reply", term=term, next=100, accepted=True)


def test_there_is_no_second_leader_in_our_own_term(bench):
    term = bench.lead()
    with pytest.raises(RaftProtocolError, match="lead our own term"):
        bench.append("n3", term=term, prev=(1, 0))
    assert bench.node._isLeader()


def test_a_deposed_leader_is_ignored(bench):
    bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 2, 5))
    assert bench.append("n3", term=4, prev=(1, 0), entries=_entries(2, 9, 4)) == []
    assert bench.log() == [(1, 0), (2, 5)]


@pytest.mark.parametrize("kind,fields", [
    ("vote_request", {"last_index": 1, "last_term": 0}),
    ("append", {"commit": 1, "prev_index": 1, "prev_term": 0, "entries": []}),
    ("snapshot_wait", {}),
])
def test_a_peer_cannot_exhaust_the_terms(bench, kind, fields):
    with pytest.raises(RaftProtocolError, match="implausible"):
        bench.receive("n2", kind, term=2 ** 53 - 1, **fields)
    assert bench.node.raftCurrentTerm == 0


def test_a_candidate_cannot_have_an_entry_of_its_own_term(bench):
    with pytest.raises(RaftProtocolError, match="future"):
        bench.receive("n2", "vote_request", term=5, last_index=9, last_term=5)


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------

def _snapshot_frames(directory, last):
    """The snapshot that another member would send, as frames of term 9."""
    other = Bench(directory)
    other.append("n2", term=5, prev=(1, 0), entries=_entries(2, last, 5), commit=last)
    other.node.step()
    other.node.forceLogCompaction()
    other.node.step()
    other.node.step()
    chunk = other.node.store.getTransmissionData("n9")
    other.node.destroy()
    assert chunk.last
    return {
        "term": 9, "index": chunk.index, "index_term": chunk.index_term, "size": chunk.size,
        "data": chunk.data, "first": True, "last": True,
    }


def test_a_snapshot_installs_exactly_the_state_it_carries(bench, tmp_path):
    frame = _snapshot_frames(tmp_path / "other", 6)
    bench.append("n2", term=4, prev=(1, 0), entries=_entries(2, 9, 4))
    replies = bench.receive("n2", "snapshot", **frame)
    assert replies == [("append_reply", {"term": 9, "next": 7, "accepted": True})]
    assert bench.log() == [(5, 5), (6, 5)]
    assert bench.node.store.getRaftCommitIndex() == bench.node.raftLastApplied == 6
    assert sorted(bench.node._resources) == ["r2", "r3", "r4", "r5", "r6"]
    bench.append("n2", term=9, prev=(6, 5), entries=_entries(7, 7, 9), commit=7)
    bench.node.step()
    assert bench.node.raftCommitIndex == bench.node.raftLastApplied == 7


def test_an_older_snapshot_is_answered_but_not_installed(bench, tmp_path):
    frame = _snapshot_frames(tmp_path / "other", 4)
    bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 8, 5), commit=8)
    bench.node.step()
    log = bench.log()
    assert bench.receive("n2", "snapshot", **frame) == [
        ("append_reply", {"term": 9, "next": 5, "accepted": True}),
    ]
    assert bench.log() == log and len(bench.node._resources) == 7


def test_a_snapshot_in_transit_commits_nothing(bench, tmp_path):
    """The engine would commit local entries nobody compared with the leader's."""
    frame = _snapshot_frames(tmp_path / "other", 6)
    bench.append("n2", term=4, prev=(1, 0), entries=_entries(2, 9, 4))
    half = {**frame, "data": frame["data"][:100], "last": False}
    for _ in range(3):
        bench.receive("n2", "snapshot", **half)
        bench.receive("n2", "snapshot_wait", term=9)
        bench.node.step()
    assert bench.node.raftCommitIndex == 1
    assert bench.node._resources == {}


# ---------------------------------------------------------------------------
# Commands forwarded to the leader
# ---------------------------------------------------------------------------

def _forward(bench, number):
    """Submit a command to a follower; return its request number and answers."""
    answers = []
    bench.append("n2", term=5, prev=(1, 0))
    bench.node.transport.sent.clear()
    bench.node._applyCommand(_command(number), lambda *answer: answers.append(answer))
    bench.node.step()
    (_, kind, fields), = bench.node.transport.sent
    assert kind == "submit" and fields["command"] == _command(number)
    return fields["request"], answers


def test_a_forwarded_command_is_answered_with_its_own_result(bench):
    request, answers = _forward(bench, 2)
    bench.receive("n2", "submit_accepted", request=request, index=2, term=5)
    assert answers == []
    bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 2, 5), commit=2)
    bench.node.step()
    assert answers == [("REGISTERED", 0)]


def test_a_command_replaced_by_a_new_leader_is_not_confirmed(bench):
    request, answers = _forward(bench, 2)
    bench.receive("n2", "submit_accepted", request=request, index=2, term=5)
    bench.append("n3", term=6, prev=(1, 0), entries=[LogEntry(2, 6, _command(7))], commit=2)
    bench.node.step()
    assert [result for result, _reason in answers] == [None]
    assert sorted(bench.node._resources) == ["r7"]


def test_a_forwarded_command_is_given_up_when_its_leader_is_lost(bench):
    """The answer cannot come any more: the caller is told at once."""
    _, answers = _forward(bench, 2)
    bench.node.transport.disconnected("n3")
    assert answers == [], "n3 was not asked anything"
    bench.node.transport.disconnected("n2")
    assert [result for result, _reason in answers] == [None]
    # A new command waits for a leader to be heard, and only then is sent.
    bench.node.transport.connected("n2")
    bench.node.transport.sent.clear()
    bench.node._applyCommand(_command(3), lambda *answer: answers.append(answer))
    bench.node.step()
    assert bench.node.transport.sent == [] and len(answers) == 1
    bench.append("n2", term=5, prev=(1, 0))
    bench.node.step()
    assert [(peer, kind) for peer, kind, _ in bench.node.transport.sent][-1] == ("n2", "submit")


def test_an_answer_to_the_previous_run_is_not_taken_for_a_new_one(tmp_path):
    """The engine numbers its requests from 1 again after every restart."""
    bench = Bench(tmp_path)
    old_request, _ = _forward(bench, 2)
    bench.node.destroy()
    bench = Bench(tmp_path)
    new_request, answers = _forward(bench, 3)
    assert new_request != old_request
    bench.receive("n2", "submit_accepted", request=old_request, index=2, term=5)
    bench.append("n2", term=5, prev=(1, 0), entries=_entries(2, 2, 5), commit=2)
    bench.node.step()
    assert answers == [], "the result of entry 2 belongs to the previous command"
    bench.node.destroy()


# ---------------------------------------------------------------------------
# Our own side
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("message", [
    {"type": "timeout_now", "term": 1},
    {"type": "append_entries", "term": 1, "commit_index": 1, "prevLogIdx": 1, "prevLogTerm": 0,
     "transmission": "start", "data": b""},
    {"type": "something new"},
])
def test_an_engine_message_that_is_not_known_is_never_sent(bench, message):
    with pytest.raises(RuntimeError):
        bench.node.transport.send(bench.node.transport._peers["n2"], message)
    assert bench.node.transport.sent == []


def test_the_membership_cannot_change(bench):
    node = bench.node.transport._peers["n2"]
    for change in (bench.node.transport.addNode, bench.node.transport.dropNode):
        with pytest.raises(RuntimeError, match="fixed"):
            change(node)

"""Clusters under simulated faults: see raft_simulation.py for what is checked.

The seeds below are a sample for every test run. A campaign over more seeds,
longer runs or larger clusters uses the same code:

    python tests/raft_simulation.py --seeds 0:5000 --members 5
"""
import collections
import pickle

import pytest

pytest.importorskip("pysyncobj")

import pysyncobj.pickle
from raft_simulation import EngineAlone, Simulation, Violation, simulate


@pytest.mark.parametrize("members,seeds", [
    (3, range(0, 40)), (3, range(40, 80)), (5, range(80, 100)), (1, range(100, 130)),
])
def test_no_fault_breaks_a_promise(members, seeds):
    seen = collections.Counter()
    for seed in seeds:
        seen += simulate(seed, members=members)
    # A run in which nothing happens proves nothing.
    expected = {"answered", "killed processes", "pauses", "power losses", "torn tails", "unknown"}
    if members > 1:
        expected |= {
            "conflicting tails cut", "connections lost", "frames", "links down", "partitions",
            "refused", "snapshot parts", "snapshots installed",
        }
    assert expected <= seen.keys()
    assert seen["answered"] > 20 * len(seeds)


def test_a_seed_is_reproduced_exactly():
    assert simulate(7) == simulate(7)
    assert simulate(7) != simulate(8)


def test_a_cluster_never_uses_pickle(monkeypatch):
    def refused(*_arguments, **_options):
        raise AssertionError("pickle was called")

    for module in (pickle, pysyncobj.pickle):
        for name in ("load", "loads", "dump", "dumps", "Pickler", "Unpickler"):
            monkeypatch.setattr(module, name, refused, raising=False)
    seen = simulate(3) + simulate(5)
    assert seen["snapshots installed"] and seen["power losses"]


@pytest.mark.parametrize("defect", [{"rules": EngineAlone}, {"honest_disks": False}])
def test_the_simulation_notices_a_missing_protection(defect):
    """Without the link rules, or on disks that lie, promises are broken."""
    def broken(seed):
        try:
            simulate(seed, **defect)
        except Violation:
            return True
        return False

    assert any(broken(seed) for seed in range(40))


# ---------------------------------------------------------------------------
# Partitions, step by step
# ---------------------------------------------------------------------------

@pytest.fixture
def calm():
    """A cluster without random faults, that has a leader."""
    with Simulation(1, faults=False, clients=0) as simulation:
        simulation.start()
        assert simulation.advance(20.0, lambda: _answered(simulation, None))
        yield simulation


def _answered(simulation, member):
    """Whether a read through this member, or any one, is confirmed soon."""
    request = simulation.ask(member, "read_barrier", {})
    simulation.advance(1.0, lambda: request.state != "pending")
    return request.state == "answered"


def _leader(simulation, among):
    leaders = [member for member in among if member.node._isLeader()]
    return max(leaders, key=lambda member: member.node.raftCurrentTerm, default=None)


def _isolate(simulation, member):
    for other in simulation.members:
        if other != member.id:
            simulation.block(member.id, other, float("inf"))


def _write(simulation, member, name, patience=5.0):
    request = simulation.ask(member, "register_resource", {"resource_id": name, "capacity": "1"})
    simulation.advance(patience, lambda: request.state != "pending")
    return request.state


def test_an_isolated_leader_confirms_nothing(calm):
    members = list(calm.members.values())
    old = _leader(calm, members)
    others = [member for member in members if member is not old]
    assert _write(calm, old, "before") == "answered"

    _isolate(calm, old)
    assert _write(calm, old, "lost", patience=0.5) == "pending"
    assert not _answered(calm, old)
    assert old.node._isLeader(), "it does not know yet that it is alone"
    assert calm.advance(20.0, lambda: _leader(calm, others) is not None)
    assert _write(calm, _leader(calm, others), "after") == "answered"
    # The old leader still has its state, but can no longer have it confirmed.
    calm.advance(5.0)
    assert not old.node._isLeader()
    assert list(old.node._resources) == ["before"]
    assert not _answered(calm, old)

    calm.recover()
    for member in members:
        assert sorted(member.node._resources) == ["after", "before"]


def test_a_member_that_was_away_catches_up(calm):
    members = list(calm.members.values())
    away = next(member for member in members if not member.node._isLeader())
    _isolate(calm, away)
    for number in range(60):
        assert _write(calm, _leader(calm, members), f"r{number}") == "answered"
    assert away.node._resources == {}
    installed = calm.stats["snapshots installed"]
    calm.recover()
    assert calm.stats["snapshots installed"] > installed, "the log it missed is compacted"
    for member in members:
        assert len(member.node._resources) == 60


def test_one_link_that_stays_down_does_not_stop_the_cluster(calm):
    """The follower that no longer hears the leader campaigns until a member
    that reaches all the others leads."""
    members = list(calm.members.values())
    old = _leader(calm, members)
    cut_off, between = (member for member in members if member is not old)
    calm.block(old.id, cut_off.id, float("inf"))
    calm.advance(30.0)
    assert _leader(calm, members) is between
    for member in members:
        assert _answered(calm, member)


def test_a_member_far_behind_may_not_rejoin_without_prevote():
    """A documented liveness limitation of the engine, not a loss of safety.

    The engine has no pre-vote extension. A member that fell far behind during
    a fault and must receive a snapshot to catch up will, if it times out
    before it has caught up, raise its term and stand for election. It cannot
    win (its log is behind, so the others refuse it), but its higher term makes
    the leader step down for a new election, and the member repeats this and
    never finishes catching up. The healthy majority keeps committing, so the
    cluster stays available. Seed 2262 reproduces it.

    This test pins that the only failure on this seed is the simulation's
    stricter demand that *all three* members confirm a read once the faults are
    over, and that every safety invariant still held throughout the run. See
    ``docs/RAFT_PEER_PROTOCOL_V1.md`` (Known limitations). If a later change
    adds pre-vote, this seed should pass and this test should be revisited.
    """
    with pytest.raises(Violation) as caught:
        simulate(2262)
    message = str(caught.value)
    # The failure is the post-fault healing check, which needs every member.
    assert "answer after the faults have ended" in message
    # It is not any of the safety invariants the judge checks on every step.
    for safety in (
        "two leaders", "committed entry", "differ", "I8 does not hold",
        "acknowledged operation is lost", "another store", "position",
    ):
        assert safety not in message

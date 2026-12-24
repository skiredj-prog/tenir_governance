"""Members that run in processes of their own, and are killed, frozen, restarted.

This is a short run of raft_campaign.py, whose longer runs also break the
network between containers. The second half checks the judge: a campaign that
cannot notice a broken promise shows nothing.
"""
import pytest

pytest.importorskip("pysyncobj")

from raft_campaign import (
    CAPACITY, Acknowledged, Campaign, History, Processes, Read, Refused, Reservation, Violation,
)


def test_members_that_fail_break_no_promise(tmp_path):
    cluster = Processes(tmp_path, 3)
    cluster.kinds = ("kill leader", "freeze leader", "kill all", "new key", "restart one by one")
    campaign = Campaign(cluster, seed=1)
    try:
        campaign.run(seconds=15)
    finally:
        cluster.close()
    report = campaign.report()
    assert len(report["faults"]) >= 3
    assert report["operations"]["reserve: RESERVED"] > 50
    assert report["operations"]["get_state: answered"] > 20
    assert set(report["connections of strangers"]) == {
        "another authority", "another cluster", "no certificate", "says nonsense", "says nothing",
    }


# ---------------------------------------------------------------------------
# The judge. Two reservations, "a" of 5 and "b" of 7, asked for at time 1 and 2.
# ---------------------------------------------------------------------------

def _judge(*reads, told=(), refused=()):
    history = History()
    history.amounts = {"a": 5, "b": 7}
    history.asked = {
        (key, state): ("budget", asked_at + later)
        for key, asked_at in (("a", 1.0), ("b", 2.0))
        for state, later in (("RESERVED", 0.0), ("COMMITTED", 2.0), ("RELEASED", 2.0))
    }
    history.reads = [Read("budget", *read) for read in reads]
    history.acknowledged = [Acknowledged(when, "budget", key, f"id-{key}", state) for when, key, state in told]
    history.refused = [Refused("budget", *refusal) for refusal in refused]
    history.check()


def _state(**states):
    return {key: Reservation(f"id-{key}", {"a": 5, "b": 7}[key], state) for key, state in states.items()}


def test_a_history_that_can_be_true_is_accepted():
    _judge(
        (0.0, 9.0, {}),
        (1.5, 1.6, _state(a="RESERVED")),                       # before its acknowledgement
        (2.0, 2.4, _state(a="RESERVED")),                       # overlaps the one below
        (2.1, 2.3, _state(a="RESERVED", b="RESERVED")),
        (3.5, 5.0, _state(a="COMMITTED", b="RESERVED")),        # never told: it may have happened
        (6.0, 6.1, _state(a="COMMITTED", b="RELEASED")),
        told=[(1.7, "a", "RESERVED"), (2.5, "b", "RESERVED"), (5.5, "b", "RELEASED")],
    )


@pytest.mark.parametrize("complaint,reads,told", [
    ("nobody had asked", [(0.0, 9.0, {"c": Reservation("id-c", 1, "RESERVED")})], []),
    ("nobody had asked", [(0.0, 0.5, _state(a="RESERVED"))], []),
    ("nobody had asked", [(1.0, 9.0, {"a": Reservation("id-a", 6, "RESERVED")})], []),
    ("nobody had asked", [(1.0, 2.5, _state(a="COMMITTED"))], []),
    ("was RESERVED and is later read as None", [(4.0, 5.0, {})], [(3.0, "a", "RESERVED")]),
    # The read had started before, but it contains something asked for later.
    ("was RESERVED and is later read as None", [(1.0, 5.0, _state(b="RESERVED"))], [(1.5, "a", "RESERVED")]),
    ("was COMMITTED and is later read", [(6.0, 7.0, _state(a="RESERVED"))], [(5.0, "a", "COMMITTED")]),
    ("was COMMITTED and is read", [(3.0, 7.0, _state(a="RELEASED"))], [(5.0, "a", "COMMITTED")]),
    ("two reservations", [(3.0, 7.0, {"a": Reservation("other", 5, "RESERVED")})], [(8.0, "a", "RESERVED")]),
    ("disagree", [(3.0, 9.0, _state(a="RESERVED")), (3.0, 9.0, _state(b="RESERVED"))], []),
    ("disagree", [(3.0, 9.0, _state(a="COMMITTED")), (3.0, 9.0, _state(a="RELEASED"))], []),
    ("older state", [(3.0, 4.0, _state(a="RESERVED")), (5.0, 6.0, {})], []),
    ("older state", [(3.0, 4.0, _state(a="COMMITTED")), (5.0, 6.0, _state(a="RESERVED"))], []),
])
def test_a_broken_promise_is_noticed(complaint, reads, told):
    with pytest.raises(Violation, match=complaint):
        _judge(*reads, told=told)


def test_a_refusal_needs_a_reason():
    with pytest.raises(Violation, match="refused although"):
        _judge(refused=[(3.0, 4.0, 7)])
    assert CAPACITY > 12

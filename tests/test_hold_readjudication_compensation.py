"""Rule A, the paths the suite did not exercise (candidate 5.7.7, not released).

Rule A reserves nothing while an evidence HOLD is missing a mandatory measure,
and takes the reservation at the re-adjudication that completes the evidence.
Three consequences of that choice were declared in the CHANGELOG but had no
test on 38c198b:

- the reservation can now FAIL at the re-adjudication, because another
  operation took the budget while the evidence was insufficient. The candidate
  answers fail-closed: HARD_VETO, never a silent admission;
- a reservation taken in this call must not stay with a HOLD that is finally
  retained. It is released (`_compensate_reservation_taken_now`);
- if that release fails, the rationale must say so rather than claim a clean
  HOLD.

Negative tests: each one asserts the refusal or the compensation, not a
success. They exercise one process and the in-memory registry only, except the
last one (5.7.8): a durable budget backend that is slow to release must not
delay an emergency quarantine.
"""
import threading

import pytest

from tenir_governance.composition import DualKernelGovernor, ScoringKernelAdapter
from tenir_governance.composition.decisions import Decision
from tenir_governance.composition.policy import CompositionPolicy
from tenir_governance.membrane import MembraneState, TransitionMembrane
from tenir_governance.objects import Agent, Passage, Resource
from tenir_governance.operations import MockProvider, OperationState
from tenir_governance.operations.registry import DurableOperationRegistry
from tenir_governance.operations.sqlite_backend import SQLiteConsensusBackend
from tenir_kernel.kernel import TenirKernel

CONDITIONS = ("ops supervision",)
M = dict(irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
         option_space=0.9, authority=0.9, context_fit=0.9, evidence_quality=0.9)
PAYLOAD = {"action_type": "payment"}


def _governor(capacity=100.0, **kw):
    state = MembraneState()
    state.register_resource(Resource(resource_id="budget", capacity=capacity))
    state.register_agent(Agent(agent_id="alice", authority_score=0.9))
    gov = DualKernelGovernor(ScoringKernelAdapter(TenirKernel()), TransitionMembrane(state),
                             policy=CompositionPolicy(flag_conditions=CONDITIONS),
                             provider=MockProvider(), **kw)
    return gov, state.resources["budget"]


def _held(gov, amount, missing="authority"):
    """An operation held on an absent mandatory measure: nothing reserved."""
    p = Passage(agent_id="alice", action_type="payment", amount=amount)
    r = gov.adjudicate(p, payload=PAYLOAD, **{**M, missing: None},
                       resource_id="budget", amount=amount)
    assert r["composed_decision"] == Decision.HOLD.value, r
    assert r["budget_reserved"] is False, r
    return p


def _admitted(gov, amount):
    """A second operation that takes the budget while the first is held."""
    p = Passage(agent_id="alice", action_type="payment", amount=amount)
    r = gov.adjudicate(p, payload=PAYLOAD, **M, resource_id="budget", amount=amount)
    assert r["composed_decision"] in (Decision.PASS.value, Decision.FLAG.value), r
    assert r["budget_reserved"] is True, r
    return p


def _resolve(gov, p, amount):
    return gov.resolve_hold(p.idempotency_key, passage=p, payload=PAYLOAD,
                            resource_id="budget", amount=amount, **M)


# --- the reservation can fail at the re-adjudication ------------------------

def test_a_budget_taken_during_the_hold_is_refused_at_the_membrane():
    """The budget was taken by another operation during the HOLD. Completing
    the evidence must not admit on an amount that is no longer available.

    The refusal comes from the membrane's mandatory invariant, upstream of the
    reservation: the composed decision is HARD_VETO and nothing is reserved for
    the re-adjudicated operation. The fail-closed branch of the reservation
    itself (next test) is therefore reachable only when the invariant permits
    and the reservation still fails."""
    gov, budget = _governor(capacity=100.0)
    held = _held(gov, amount=60.0)
    _admitted(gov, amount=60.0)          # only 40 left
    assert budget.reserved == 60.0

    r = _resolve(gov, held, amount=60.0)

    assert r["composed_decision"] == Decision.HARD_VETO.value, r
    assert r["membrane_decision"] == Decision.HARD_VETO.value, r
    assert r["budget_reserved"] is False
    # The HOLD leaves HOLD terminally, as FAILED — never admitted.
    assert r["operation_state"] == OperationState.FAILED.value, r
    # The other operation's reservation is untouched, and nothing was
    # double-reserved for the refused one.
    assert budget.reserved == 60.0
    assert gov.registry.get(held.idempotency_key).state != OperationState.RESERVED


def test_a_reservation_that_fails_after_the_invariant_permits_fails_closed(monkeypatch):
    """The declared fail-closed answer: the invariant permits the amount, the
    reservation is attempted at the re-adjudication (rule A reserved nothing
    while the evidence was missing) and it fails — a race with another worker,
    or a backend refusal. The candidate must refuse, never admit."""
    gov, budget = _governor()
    held = _held(gov, amount=10.0)
    monkeypatch.setattr(gov, "_reserve_budget", lambda *a, **kw: False)

    r = _resolve(gov, held, amount=10.0)

    assert r["composed_decision"] == Decision.HARD_VETO.value, r
    assert "fail-closed HARD_VETO" in r["composed_rationale"]
    assert "no longer available" in r["composed_rationale"]
    assert r["budget_reserved"] is False
    assert r["operation_state"] == OperationState.FAILED.value, r
    assert budget.reserved == 0.0
    assert gov.registry.get(held.idempotency_key).state != OperationState.RESERVED


def test_a_reservation_that_raises_at_the_re_adjudication_fails_closed(monkeypatch):
    """Same guarantee when the reservation raises instead of returning False:
    the exception is caught and the answer is still a refusal."""
    gov, budget = _governor()
    held = _held(gov, amount=10.0)

    def _raise(*a, **kw):
        raise RuntimeError("reservation backend exploded")

    monkeypatch.setattr(gov, "_reserve_budget", _raise)

    r = _resolve(gov, held, amount=10.0)

    assert r["composed_decision"] == Decision.HARD_VETO.value, r
    assert "fail-closed HARD_VETO" in r["composed_rationale"]
    assert r["budget_reserved"] is False
    assert r["operation_state"] == OperationState.FAILED.value, r
    assert budget.reserved == 0.0


# --- a reservation taken now is released when the HOLD is retained ---------

def test_a_failed_reserved_transition_releases_the_reservation_taken_now(monkeypatch):
    """PASS/FLAG but the RESERVED transition is lost: the HOLD stays, and the
    reservation taken in this very call must not stay with it."""
    gov, budget = _governor()
    held = _held(gov, amount=10.0)
    real = gov.registry.transition_to

    def _lose_the_reserved_transition(key, target, *a, **kw):
        if target == OperationState.RESERVED:
            return False, None
        return real(key, target, *a, **kw)

    monkeypatch.setattr(gov.registry, "transition_to", _lose_the_reserved_transition)
    r = _resolve(gov, held, amount=10.0)

    assert r["composed_decision"] == Decision.HOLD.value, r
    assert "staying in HOLD" in r["composed_rationale"]
    assert "reconciliation required" not in r["composed_rationale"]
    assert r["hold_resolved"] is False
    assert r["budget_reserved"] is False
    assert budget.reserved == 0.0, "the reservation taken at re-adjudication was not released"


def test_a_release_that_fails_is_declared_not_hidden(monkeypatch):
    """When the compensation cannot release, the rationale must say so rather
    than present a clean HOLD."""
    gov, _budget = _governor()
    held = _held(gov, amount=10.0)
    real = gov.registry.transition_to

    def _lose_the_reserved_transition(key, target, *a, **kw):
        if target == OperationState.RESERVED:
            return False, None
        return real(key, target, *a, **kw)

    monkeypatch.setattr(gov.registry, "transition_to", _lose_the_reserved_transition)
    monkeypatch.setattr(gov, "_release_hold_budget_before_terminal_transition",
                        lambda key, record: "backend unreachable")
    r = _resolve(gov, held, amount=10.0)

    assert r["composed_decision"] == Decision.HOLD.value, r
    assert "reconciliation required" in r["composed_rationale"]
    assert "backend unreachable" in r["composed_rationale"]
    assert r["hold_resolved"] is False


def test_a_quarantine_activated_during_scoring_releases_the_reservation(monkeypatch):
    """The lock appears after the reservation is taken: the HOLD is retained
    and the reservation does not stay with it."""
    gov, budget = _governor()
    held = _held(gov, amount=10.0)
    real_reserve = gov._reserve_budget

    def _reserve_then_lock(*a, **kw):
        taken = real_reserve(*a, **kw)
        gov.lock_quarantine(locked_by="lock-during-scoring")
        return taken

    monkeypatch.setattr(gov, "_reserve_budget", _reserve_then_lock)
    r = _resolve(gov, held, amount=10.0)

    assert r["composed_decision"] == Decision.HOLD.value, r
    assert "QUARANTINE_LOCK" in r["composed_rationale"]
    assert r["hold_resolved"] is False
    assert r["budget_reserved"] is False
    assert budget.reserved == 0.0, "the reservation taken at re-adjudication was not released"


@pytest.mark.parametrize("retained_because", ["quarantine during scoring", "RESERVED transition lost"])
def test_a_slow_release_does_not_delay_an_emergency_quarantine(tmp_path, monkeypatch, retained_because):
    """The budget backend is called outside the quarantine gate, here as at
    admission: while release() waits, another worker locks the quarantine."""
    backend = SQLiteConsensusBackend(str(tmp_path / "budget"))
    backend.register_resource("budget", 100)
    store = str(tmp_path / "operations.json")
    gov, _ = _governor(registry=DurableOperationRegistry(store), consensus_backend=backend)
    other, _ = _governor(registry=DurableOperationRegistry(store))
    held = _held(gov, amount=10.0)

    if retained_because == "quarantine during scoring":
        real_reserve = gov._reserve_budget

        def _reserve_then_lock(*a, **kw):
            taken = real_reserve(*a, **kw)
            gov.lock_quarantine(locked_by="lock-during-scoring")
            return taken

        monkeypatch.setattr(gov, "_reserve_budget", _reserve_then_lock)
    else:
        real = gov.registry.transition_to
        monkeypatch.setattr(gov.registry, "transition_to", lambda key, target, *a, **kw: (
            (False, None) if target == OperationState.RESERVED else real(key, target, *a, **kw)))

    releasing, resume, locked = threading.Event(), threading.Event(), threading.Event()
    real_release = backend.release

    def _slow_release(reservation_id):
        releasing.set()
        assert resume.wait(10), "the test did not resume release()"
        return real_release(reservation_id)

    monkeypatch.setattr(backend, "release", _slow_release)
    r = {}
    worker = threading.Thread(target=lambda: r.update(_resolve(gov, held, amount=10.0)), daemon=True)
    emergency = threading.Thread(
        target=lambda: (other.lock_quarantine(locked_by="emergency"), locked.set()), daemon=True)
    worker.start()
    try:
        assert releasing.wait(5), "the reservation taken at re-adjudication was not released"
        emergency.start()
        assert locked.wait(3), "the emergency quarantine waited for the budget backend"
    finally:
        resume.set()
        worker.join(10)

    assert r["composed_decision"] == Decision.HOLD.value, r
    assert "reconciliation required" not in r["composed_rationale"]
    assert r["budget_reserved"] is False
    assert backend.get_state("budget").reserved == 0

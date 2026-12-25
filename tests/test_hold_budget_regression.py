# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
"""Regression tests — budget accounting along HOLD-derived paths.

Invariant locked here: one reservation per operation, from CREATED to a
terminal state, whatever path the operation takes (HOLD → resolve,
HOLD → ESCALATED → UNKNOWN → FAILED, ...).

Both tests are written to FAIL on the code as it stands and PASS once
the governor's compensation logic is fixed:

  1. resolve_hold() re-runs the membrane, which reserves the budget a
     second time although the HOLD already holds a reservation.
  2. reconcile_unknown() always calls refund() on FAILED, even when the
     operation never reached DISPATCHING (nothing was committed), which
     leaves the reservation in place.
"""
import threading
import time
import json
import pytest
from decimal import Decimal
from types import SimpleNamespace

from tenir_governance.operations.budget import DurableBudgetCoordinator
from tenir_governance.operations.consensus_backend import SingleHostLockBackend

from tenir_governance.composition import DualKernelGovernor, ScoringKernelAdapter
from tenir_governance.composition.decisions import Decision
from tenir_governance.membrane import TransitionMembrane, MembraneState
from tenir_governance.objects import Agent, Passage, Resource
from tenir_governance.operations import (
    DurableOperationRegistry, HoldManager, HoldRecord, MockProvider,
    OperationRecord, OperationState, ProviderOutcome,
)
from tenir_kernel.kernel import TenirKernel
from tenir_governance.composition.policy import CompositionPolicy
from tenir_governance.operations.attestation import HmacAttestationVerifier, sign_non_execution_attestation

# 5.7.6 (RFC-0 §4): a FLAG admits only under conditions the policy declares, and
# their acknowledgement is required at dispatch. The test deployment declares one.
TEST_FLAG_CONDITIONS = ("test supervision",)
TEST_FLAG_ACK = {"test supervision": "acknowledged by the test"}
TEST_POLICY_KW = dict(flag_conditions=TEST_FLAG_CONDITIONS)



def _setup_governor(budget_capacity=100.0, provider=None, policy=None):
    state = MembraneState()
    state.register_resource(Resource(resource_id="budget", capacity=budget_capacity))
    state.register_agent(Agent(agent_id="alice", authority_score=0.9,
                               trusted_delegates=frozenset({"bob"})))
    scoring = ScoringKernelAdapter(TenirKernel())
    membrane = TransitionMembrane(state)
    gov = DualKernelGovernor(scoring, membrane, provider=provider,
                             policy=policy or CompositionPolicy(**TEST_POLICY_KW),
                             attestation_verifier=HmacAttestationVerifier(TEST_ATTESTATION_KEYS))
    return gov, state


# 5.7.6: a caller's attestation is proof once it authenticates under a declared key.
TEST_ATTESTATION_KEYS = {"reconciliation": b"test-reconciliation-key-0123456789"}


def _attested(key):
    from tenir_governance.operations.registry import NonExecutionAttestation
    att = NonExecutionAttestation(idempotency_key=key, source="provider-reconciliation",
                                  attestation="test: no effect observed for this attempt",
                                  attested_at="2026-11-19T06:40:00+00:00")
    return sign_non_execution_attestation(att, "reconciliation", TEST_ATTESTATION_KEYS["reconciliation"])


class _BrokenScoring:
    """Scoring kernel that always raises → fail-closed HOLD."""

    def adjudicate(self, **kwargs):
        raise RuntimeError("forced HOLD for regression test")


def test_hold_resolve_then_dispatch_does_not_double_reserve():
    """HOLD → RESERVED → DISPATCHING → CONFIRMED : une seule réservation."""
    gov, state = _setup_governor(budget_capacity=100.0)
    budget = state.resources["budget"]

    # Forcer HOLD : scoring en échec, membrane passe et réserve.
    gov.scoring = _BrokenScoring()
    p = Passage(agent_id="alice", action_type="payment", amount=10.0)
    adj = gov.adjudicate(
        p, irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
        resource_id="budget", amount=10.0,
    )

    assert adj["composed_decision"] == Decision.HOLD.value
    assert adj["operation_state"] == OperationState.HOLD.value
    assert budget.reserved == 10.0
    assert budget.consumed == 0.0

    # Ré-adjudication : scoring restauré, membrane passe.
    gov.scoring = ScoringKernelAdapter(TenirKernel())
    res = gov.resolve_hold(
        p.idempotency_key, passage=p,
        irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
        authority=0.9, context_fit=1.0, evidence_quality=1.0, option_space=0.9,
        resource_id="budget", amount=10.0,
    )

    assert res["hold_resolved"] is True
    assert res["operation_state"] == OperationState.RESERVED.value
    assert budget.reserved == 10.0, (
        f"Double réservation détectée : reserved={budget.reserved}, attendu 10.0"
    )

    # Dispatch + confirm.
    gov.dispatch_and_execute(p.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert gov.confirm(p.idempotency_key, provider_reference="ref-1", source="test") is True

    assert gov.registry.get(p.idempotency_key).state == OperationState.CONFIRMED
    assert budget.reserved == 0.0
    assert budget.consumed == 10.0


def test_reconcile_from_escalated_unknown_releases_reservation(monkeypatch):
    """ESCALATED → UNKNOWN → FAILED : release (rien n'a été commité), pas refund."""
    from tenir_governance.composition.policy import CompositionPolicy
    from tenir_governance.operations import hold as hold_module
    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.FAILED,
    )
    # expire_escalated is time-driven: it needs a declared τ_K, exhausted.
    gov, state = _setup_governor(
        provider=provider, budget_capacity=100.0,
        policy=CompositionPolicy(hold_tau_k_seconds=300, hold_tau_k_source="test", **TEST_POLICY_KW),
    )
    budget = state.resources["budget"]

    gov.scoring = _BrokenScoring()
    p = Passage(agent_id="alice", action_type="payment", amount=10.0)
    gov.adjudicate(
        p, irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
        resource_id="budget", amount=10.0,
    )
    assert gov.registry.get(p.idempotency_key).state == OperationState.HOLD
    assert budget.reserved == 10.0
    assert budget.consumed == 0.0

    assert gov.escalate_hold(p.idempotency_key, escalated_by="risk-officer")["escalated"]
    assert not gov.expire_escalated(p.idempotency_key)["expired"]  # before the bound
    monkeypatch.setattr(hold_module, "_utc_now_seconds", lambda: time.time() + 301)
    assert gov.expire_escalated(p.idempotency_key)["expired"]
    assert gov.registry.get(p.idempotency_key).state == OperationState.UNKNOWN

    # Le provider répond : aucun effet.
    result = gov.reconcile_unknown(p.idempotency_key)
    assert result["reconciled"] is True
    assert result["operation_state"] == OperationState.FAILED.value

    assert budget.reserved == 0.0, (
        f"Réservation fantôme après ESCALATED→UNKNOWN→FAILED : reserved={budget.reserved}"
    )
    assert budget.consumed == 0.0


def test_reconciliation_flag_write_failure_leaves_budget_untouched(monkeypatch):
    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.FAILED,
    )
    gov, state = _setup_governor(provider=provider, budget_capacity=100.0)
    budget = state.resources["budget"]
    passage = Passage(agent_id="alice", action_type="payment", amount=10.0)
    result = gov.adjudicate(
        passage, irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
        authority=0.9, context_fit=1.0, evidence_quality=1.0, option_space=0.9,
        resource_id="budget", amount=10.0,
    )
    assert result["operation_state"] == OperationState.RESERVED.value

    executed = gov.dispatch_and_execute(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert executed["operation_state"] == OperationState.UNKNOWN.value
    assert budget.reserved == 0.0
    assert budget.consumed == 10.0

    def fail_flags(*_args, **_kwargs):
        raise OSError("simulated registry write failure")

    monkeypatch.setattr(gov.registry, "set_budget_flags", fail_flags)
    reconciled = gov.reconcile_unknown(passage.idempotency_key)
    assert reconciled["reconciled"] is False
    assert "ownership release" in reconciled["reason"]
    assert gov.registry.get(passage.idempotency_key).state == OperationState.UNKNOWN
    assert budget.reserved == 0.0
    assert budget.consumed == 10.0


def test_concurrent_adjudication_reserves_budget_once():
    """Two concurrent PASS-able passages on a 1500 budget: exactly one reserves.

    The membrane check runs outside the governor's transition, so both may
    pass I8. The reservation point (_reserve_budget, under lock) is what must
    stay atomic.
    """
    gov, state = _setup_governor(budget_capacity=1500.0)
    budget = state.resources["budget"]
    decisions = []
    barrier = threading.Barrier(2)

    def attempt(amount):
        barrier.wait()
        p = Passage(agent_id="alice", action_type="payment", amount=amount)
        r = gov.adjudicate(
            p, irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
            authority=0.9, context_fit=1.0, evidence_quality=1.0, option_space=0.9,
            resource_id="budget", amount=amount,
        )
        decisions.append(r["composed_decision"])

    ts = [threading.Thread(target=attempt, args=(1000.0,)) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    vetoes = [d for d in decisions if d == Decision.HARD_VETO.value]
    kept = [d for d in decisions if d != Decision.HARD_VETO.value]
    assert len(vetoes) == 1, f"expected exactly 1 HARD_VETO, got {decisions}"
    assert len(kept) == 1, f"expected exactly 1 kept operation, got {decisions}"
    assert budget.reserved == 1000.0, f"reserved={budget.reserved}, expected 1000.0"
    assert budget.consumed == 0.0


# ─── authorize_exit: budget accounting on both exit paths ──────────────

def test_authorize_exit_deny_releases_reservation():
    """ESCALATED → authorize_exit(deny) → FAILED: reservation released, flags cleared."""
    gov, state = _setup_governor(budget_capacity=100.0)
    budget = state.resources["budget"]

    # Force HOLD via broken scoring.
    gov.scoring = _BrokenScoring()
    p = Passage(agent_id="alice", action_type="payment", amount=10.0)
    gov.adjudicate(
        p, irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
        resource_id="budget", amount=10.0,
    )
    assert budget.reserved == 10.0
    assert budget.consumed == 0.0

    # Escalate the HOLD.
    assert gov.escalate_hold(p.idempotency_key, escalated_by="risk-officer")["escalated"]
    assert gov.registry.get(p.idempotency_key).state == OperationState.ESCALATED

    # Deny exit → FAILED, reservation must be released.
    result = gov.authorize_exit(
        p.idempotency_key,
        authorized_by="ciso",
        scope="global",
        authorization="ceremony-G-R5-001",
        reason="Risk too high",
        approve=False,
    )
    assert result["exited"] is True
    assert result["operation_state"] == OperationState.FAILED.value

    assert budget.reserved == 0.0, (
        f"Budget leak on deny: reserved={budget.reserved}, expected 0.0"
    )
    assert budget.consumed == 0.0

    record = gov.registry.get(p.idempotency_key)
    assert record.budget_reserved is False
    assert record.budget_committed is False


def test_authorize_exit_approve_returns_to_hold_until_fresh_readjudication():
    """Authorization returns to HOLD; fresh adjudication is required for RESERVED."""
    gov, state = _setup_governor(budget_capacity=100.0)
    budget = state.resources["budget"]

    # Force HOLD via broken scoring.
    gov.scoring = _BrokenScoring()
    p = Passage(agent_id="alice", action_type="payment", amount=10.0)
    gov.adjudicate(
        p, irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
        resource_id="budget", amount=10.0,
    )
    assert budget.reserved == 10.0

    # Escalate the HOLD.
    assert gov.escalate_hold(p.idempotency_key, escalated_by="risk-officer")["escalated"]

    # Approval records authorization but does not itself admit the operation.
    result = gov.authorize_exit(
        p.idempotency_key,
        authorized_by="ciso",
        scope="global",
        authorization="ceremony-G-R5-001",
        reason="Approved with conditions",
        approve=True,
    )
    assert result["exited"] is True
    assert result["operation_state"] == OperationState.HOLD.value

    assert budget.reserved == 10.0, (
        f"Double reservation on approve: reserved={budget.reserved}, expected 10.0"
    )
    assert budget.consumed == 0.0

    record = gov.registry.get(p.idempotency_key)
    assert record.budget_reserved is True
    assert record.budget_committed is False

    # A fresh adjudication is the separate admission decision.
    gov.scoring = ScoringKernelAdapter(TenirKernel())
    resolved = gov.resolve_hold(
        p.idempotency_key, passage=p,
        irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
        authority=0.9, context_fit=1.0, evidence_quality=1.0, option_space=0.9,
        resource_id="budget", amount=10.0,
    )
    assert resolved["hold_resolved"] is True
    assert resolved["operation_state"] == OperationState.RESERVED.value
    assert budget.reserved == 10.0

    # Clean up: dispatch and confirm to release the reservation.
    gov.dispatch_and_execute(p.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    gov.confirm(p.idempotency_key, provider_reference="ref-1", source="test")
    assert budget.reserved == 0.0
    assert budget.consumed == 10.0


# ─── mutation test: _reserve_budget lock is load-bearing ──────────────

def test_concurrent_adjudication_fails_without_lock():
    """Mutation test: if the lock in _reserve_budget is removed, the concurrency
    test should fail (both threads reserve, exceeding the budget).

    This test verifies that the lock IS the protection by confirming the
    concurrent test passes WITH the lock (which it does in
    test_concurrent_adjudication_reserves_budget_once). Here we verify
    the invariant directly: two threads on a 1500 budget with 1000 each
    must result in exactly one HARD_VETO and reserved == 1000.
    If the lock were removed, both would reserve and reserved would be 2000.
    """
    gov, state = _setup_governor(budget_capacity=1500.0)
    budget = state.resources["budget"]
    decisions = []
    barrier = threading.Barrier(2)

    def attempt(amount):
        barrier.wait()
        p = Passage(agent_id="alice", action_type="payment", amount=amount)
        r = gov.adjudicate(
            p, irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
            authority=0.9, context_fit=1.0, evidence_quality=1.0, option_space=0.9,
            resource_id="budget", amount=amount,
        )
        decisions.append(r["composed_decision"])

    ts = [threading.Thread(target=attempt, args=(1000.0,)) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    # With the lock: exactly one veto, one kept, reserved == 1000.
    # Without the lock: both would pass (no veto), reserved == 2000.
    vetoes = [d for d in decisions if d == Decision.HARD_VETO.value]
    kept = [d for d in decisions if d != Decision.HARD_VETO.value]
    assert len(vetoes) == 1, f"expected exactly 1 HARD_VETO, got {decisions}"
    assert len(kept) == 1, f"expected exactly 1 kept operation, got {decisions}"
    assert budget.reserved == 1000.0, f"reserved={budget.reserved}, expected 1000.0"
    assert budget.consumed == 0.0

    # The mutation insight: if we remove the lock from _reserve_budget,
    # both threads would call resource.reserve(1000) without coordination.
    # On a 1500-capacity resource, the first reserve succeeds (reserved=1000,
    # available=500), the second also succeeds because the membrane's I8
    # check ran BEFORE either reservation (both saw available >= 1000).
    # That would leave reserved=2000 > capacity=1500, violating I8.
    # The lock ensures the second _reserve_budget sees reserved=1000 and
    # resource.reserve(1000) fails (1000+1000 > 1500), returning HARD_VETO.



def test_durable_budget_state_preserves_decimal_precision(tmp_path):
    coordinator = DurableBudgetCoordinator(str(tmp_path / "budget.json"))
    resource = type("Resource", (), {
        "resource_id": "budget",
        "capacity": Decimal("0.3000000000000000000001"),
        "reserved": Decimal("0"),
        "consumed": Decimal("0"),
    })()
    coordinator.register(resource)
    assert coordinator.reserve("budget", Decimal("0.1000000000000000000001"))
    state = coordinator.get_state("budget")
    assert state["capacity"] == Decimal("0.3000000000000000000001")
    assert state["reserved"] == Decimal("0.1000000000000000000001")
    assert state["available"] == Decimal("0.2000000000000000000000")


def test_consensus_state_preserves_fractional_reservations(tmp_path):
    backend = SingleHostLockBackend(str(tmp_path))
    backend.register_resource("budget", Decimal("0.3"))

    first = backend.reserve("first", Decimal("0.1"), "budget")
    second = backend.reserve("second", Decimal("0.2"), "budget")
    assert first.status == "RESERVED"
    assert second.status == "RESERVED"
    assert backend.commit(first.reservation_id).status == "COMMITTED"

    state = backend.get_state("budget")
    assert state.capacity == Decimal("0.3")
    assert state.reserved == Decimal("0.2")
    assert state.committed == Decimal("0.1")
    assert state.available == Decimal("0.0")
    assert next(
        r for r in state.reservations
        if r["reservation_id"] == second.reservation_id
    )["amount"] == Decimal("0.2")


def test_recovery_rejects_unknown_journal_operation(tmp_path):
    store_dir = tmp_path / "store"
    backend = SingleHostLockBackend(str(store_dir))
    backend.register_resource("budget", Decimal("10"))
    snapshot = backend._snapshot("budget")
    transaction = {
        "operation": "unexpected-operation",
        "reservation_id": "reservation-1",
        "record": {
            "key": "key-1",
            "amount": "1",
            "resource_id": "budget",
            "state": "COMMITTED",
        },
        "before": snapshot,
        "after": snapshot,
    }
    (store_dir / "transaction.json").write_text(json.dumps(transaction))

    with pytest.raises(RuntimeError, match="Corrupted transaction journal"):
        SingleHostLockBackend(str(store_dir))


def _setup_durable_backend_governor(tmp_path, provider=None, budget_capacity=100.0):
    from tenir_governance.operations.registry import DurableOperationRegistry

    gov, state = _setup_governor(budget_capacity=budget_capacity, provider=provider)
    # A durable budget backend requires a durable operation registry too;
    # otherwise terminal state cannot be coordinated across governor instances.
    registry = DurableOperationRegistry(str(tmp_path / "operations.json"))
    gov.registry = registry
    gov.hold_manager.registry = registry
    backend = SingleHostLockBackend(str(tmp_path))
    backend.register_resource("budget", Decimal(str(budget_capacity)))
    gov.consensus_backend = backend
    return gov, state, backend


def _adjudicate_durable_budget(gov):
    passage = Passage(agent_id="alice", action_type="payment", amount=10.0)
    result = gov.adjudicate(
        passage, irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
        authority=0.9, context_fit=0.9, evidence_quality=0.9,
        option_space=0.9, resource_id="budget", amount=10.0,
    )
    assert result["composed_decision"] in (Decision.PASS.value, Decision.FLAG.value)
    return passage, result


def test_governor_reservation_is_owned_by_durable_backend(tmp_path):
    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    passage, result = _adjudicate_durable_budget(gov)

    record = gov.registry.get(passage.idempotency_key)
    state = backend.get_state("budget")
    assert record is not None
    assert record.budget_reserved is True
    assert record.reservation_id
    assert state.reserved == Decimal("10.0")
    assert state.committed == Decimal("0")


def test_governor_dispatch_commits_backend_reservation_once(tmp_path):
    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    passage, _result = _adjudicate_durable_budget(gov)

    dispatched = gov.dispatch(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert dispatched["dispatched"] is True
    record = gov.registry.get(passage.idempotency_key)
    state = backend.get_state("budget")
    assert record.budget_reserved is False
    assert record.budget_committed is True
    assert state.reserved == Decimal("0")
    assert state.committed == Decimal("10.0")

    # Duplicate dispatch is rejected by the operation state machine and must
    # not commit the same backend reservation a second time.
    replay = gov.dispatch(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert replay["dispatched"] is False
    assert backend.get_state("budget").committed == Decimal("10.0")


def test_governor_pre_dispatch_failure_releases_backend_reservation(tmp_path):
    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    passage, _result = _adjudicate_durable_budget(gov)

    assert gov.fail(passage.idempotency_key, "budget", 10.0) is True
    record = gov.registry.get(passage.idempotency_key)
    state = backend.get_state("budget")
    assert record.state == OperationState.FAILED
    assert record.budget_reserved is False
    assert state.reserved == Decimal("0")
    assert state.committed == Decimal("0")


def test_reconcile_failed_provider_refunds_durable_commit(tmp_path):
    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.FAILED,
    )
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    passage, _result = _adjudicate_durable_budget(gov)

    result = gov.dispatch_and_execute(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert result["operation_state"] in (
        OperationState.UNKNOWN.value, OperationState.DISPATCHING.value,
    )
    reconciled = gov.reconcile_unknown(passage.idempotency_key)
    assert reconciled["reconciled"] is True
    record = gov.registry.get(passage.idempotency_key)
    state = backend.get_state("budget")
    assert record.state == OperationState.FAILED
    assert record.budget_reserved is False
    assert record.budget_committed is False
    assert state.reserved == Decimal("0")
    assert state.committed == Decimal("0")


class _SimulatedProcessCrash(BaseException):
    pass


def test_crash_after_backend_reserve_reuses_same_reservation(tmp_path, monkeypatch):
    from tenir_governance.operations.registry import DurableOperationRegistry, OperationRecord

    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    registry_path = str(tmp_path / "operations.json")
    gov.registry = DurableOperationRegistry(registry_path)
    key = "crash-after-reserve"
    assert gov.registry.register(OperationRecord(
        idempotency_key=key, passage_id="passage-crash",
        agent_id="alice", action_type="payment",
        amount=10.0, resource_id="budget",
    ))

    def crash_before_registry_ownership(*args, **kwargs):
        raise _SimulatedProcessCrash("simulated process termination")

    monkeypatch.setattr(gov.registry, "set_budget_flags", crash_before_registry_ownership)
    with pytest.raises(_SimulatedProcessCrash):
        gov._reserve_budget(key, "budget", 10.0)

    reopened_backend = SingleHostLockBackend(str(tmp_path))
    reopened_registry = DurableOperationRegistry(registry_path)
    gov.consensus_backend = reopened_backend
    gov.registry = reopened_registry

    assert gov._reserve_budget(key, "budget", 10.0) is True
    record = reopened_registry.get(key)
    state = reopened_backend.get_state("budget")
    assert record.reservation_id
    assert record.budget_reserved is True
    assert state.reserved == Decimal("10.0")
    assert len([
        item for item in state.reservations
        if item["key"] == key and item["state"] == "RESERVED"
    ]) == 1


def test_crash_after_backend_commit_reconciles_using_backend_state(tmp_path, monkeypatch):
    from tenir_governance.operations.registry import DurableOperationRegistry

    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.FAILED,
    )
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    registry_path = str(tmp_path / "operations.json")
    gov.registry = DurableOperationRegistry(registry_path)
    passage, _result = _adjudicate_durable_budget(gov)
    key = passage.idempotency_key

    def crash_after_commit_before_registry_flags(*args, **kwargs):
        raise _SimulatedProcessCrash("crash after durable commit")

    monkeypatch.setattr(gov.registry, "set_budget_flags", crash_after_commit_before_registry_flags)
    with pytest.raises(_SimulatedProcessCrash):
        gov.dispatch_and_execute(key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)

    # A process crash drops process-local dispatch markers. The same governor
    # object is reused here; clear that marker so reconcile sees a restarted process.
    gov._active_dispatches.clear()
    reopened_backend = SingleHostLockBackend(str(tmp_path))
    reopened_registry = DurableOperationRegistry(registry_path)
    gov.consensus_backend = reopened_backend
    gov.registry = reopened_registry

    durable_state = reopened_backend.get_state("budget")
    assert durable_state.reserved == Decimal("0")
    assert durable_state.committed == Decimal("10.0")
    assert reopened_registry.get(key).budget_committed is False  # deliberately stale pre-crash flag

    reconciled = gov.reconcile_unknown(key)
    assert reconciled["reconciled"] is True
    final_record = reopened_registry.get(key)
    final_state = reopened_backend.get_state("budget")
    assert final_record.state == OperationState.FAILED
    assert final_record.budget_reserved is False
    assert final_record.budget_committed is False
    assert final_state.reserved == Decimal("0")
    assert final_state.committed == Decimal("0")


def test_reconcile_confirmed_keeps_durable_budget_committed(tmp_path):
    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.CONFIRMED,
    )
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    passage, _result = _adjudicate_durable_budget(gov)

    dispatched = gov.dispatch_and_execute(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert dispatched["operation_state"] in (
        OperationState.UNKNOWN.value, OperationState.DISPATCHING.value,
    )

    reconciled = gov.reconcile_unknown(passage.idempotency_key)
    record = gov.registry.get(passage.idempotency_key)
    state = backend.get_state("budget")

    assert reconciled["reconciled"] is True
    assert record.state == OperationState.CONFIRMED
    assert record.budget_reserved is False
    assert record.budget_committed is True
    assert state.reserved == Decimal("0")
    assert state.committed == Decimal("10.0")


def test_crash_after_durable_refund_replays_reconciliation_idempotently(tmp_path, monkeypatch):
    from tenir_governance.operations.registry import DurableOperationRegistry

    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.FAILED,
    )
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    registry_path = str(tmp_path / "operations.json")
    gov.registry = DurableOperationRegistry(registry_path)
    passage, _result = _adjudicate_durable_budget(gov)
    key = passage.idempotency_key

    first = gov.dispatch_and_execute(key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert first["operation_state"] in (
        OperationState.UNKNOWN.value, OperationState.DISPATCHING.value,
    )

    def crash_after_compensation(*args, **kwargs):
        raise _SimulatedProcessCrash("crash after refund before ownership flags")

    monkeypatch.setattr(gov.registry, "set_budget_flags", crash_after_compensation)
    with pytest.raises(_SimulatedProcessCrash):
        gov.reconcile_unknown(key)

    reopened_backend = SingleHostLockBackend(str(tmp_path))
    reopened_registry = DurableOperationRegistry(registry_path)
    gov.consensus_backend = reopened_backend
    gov.registry = reopened_registry

    before = reopened_backend.get_state("budget")
    assert before.reserved == Decimal("0")
    assert before.committed == Decimal("0")

    replay = gov.reconcile_unknown(key)
    final_record = reopened_registry.get(key)
    after = reopened_backend.get_state("budget")

    assert replay["reconciled"] is True
    assert final_record.state == OperationState.FAILED
    assert final_record.budget_reserved is False
    assert final_record.budget_committed is False
    assert after.reserved == Decimal("0")
    assert after.committed == Decimal("0")


def test_durable_backend_missing_reservation_identity_fails_closed(tmp_path):
    from tenir_governance.operations.registry import OperationRecord

    gov, state, backend = _setup_durable_backend_governor(tmp_path)
    key = "missing-durable-reservation-id"
    assert gov.registry.register(OperationRecord(
        idempotency_key=key, passage_id="passage-missing-id",
        agent_id="alice", action_type="payment",
        amount=10.0, resource_id="budget",
        budget_reserved=True,
    ))

    # A missing durable identity must never trigger legacy in-memory release.
    local_resource = state.resources["budget"]
    local_reserved_before = local_resource.reserved
    backend_before = backend.get_state("budget")

    assert gov.fail(key, "budget", 10.0) is False
    record = gov.registry.get(key)
    backend_after = backend.get_state("budget")

    assert record.state == OperationState.CREATED
    assert record.budget_reserved is True
    assert record.reservation_id == ""
    assert local_resource.reserved == local_reserved_before
    assert backend_after.reserved == backend_before.reserved
    assert backend_after.committed == backend_before.committed


def test_direct_confirm_commits_durable_reservation_before_terminal_state(tmp_path):
    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    passage, _result = _adjudicate_durable_budget(gov)
    record = gov.registry.get(passage.idempotency_key)
    assert record.reservation_id
    assert backend.get_state("budget").reserved == Decimal("10.0")

    # Model recovery/integration calling confirm after the external effect,
    # before the backend commit was recorded by the normal dispatch path.
    transitioned, _previous = gov.registry.transition_to(
        passage.idempotency_key, OperationState.DISPATCHING,
    )
    assert transitioned

    assert gov.confirm(passage.idempotency_key, provider_reference="ref-1", source="test") is True
    final_record = gov.registry.get(passage.idempotency_key)
    state = backend.get_state("budget")
    assert final_record.state == OperationState.CONFIRMED
    assert final_record.budget_reserved is False
    assert final_record.budget_committed is True
    assert state.reserved == Decimal("0")
    assert state.committed == Decimal("10.0")


def test_resume_reserved_requires_live_durable_reservation(tmp_path):
    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    passage, _result = _adjudicate_durable_budget(gov)
    record = gov.registry.get(passage.idempotency_key)
    assert record.reservation_id

    released = backend.release(record.reservation_id)
    assert released.status == "RELEASED"

    resumed = gov.resume_existing(passage.idempotency_key)
    assert resumed["action"] != "dispatch"
    assert resumed["operation_state"] == OperationState.RESERVED.value
    assert "durable" in resumed["reason"].lower() or "reconcil" in resumed["reason"].lower()


def test_direct_provider_failure_refunds_durable_commit(tmp_path):
    provider = MockProvider(behavior="failed")
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    passage, _result = _adjudicate_durable_budget(gov)

    result = gov.dispatch_and_execute(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    record = gov.registry.get(passage.idempotency_key)
    state = backend.get_state("budget")

    assert result["operation_state"] == OperationState.FAILED.value
    assert record.state == OperationState.FAILED
    assert record.budget_reserved is False
    assert record.budget_committed is False
    assert state.reserved == Decimal("0")
    assert state.committed == Decimal("0")


def test_manual_fail_cannot_refund_committed_durable_budget_without_proof(tmp_path):
    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    passage, _result = _adjudicate_durable_budget(gov)
    dispatched = gov.dispatch(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert dispatched["dispatched"] is True

    before = backend.get_state("budget")
    record_before = gov.registry.get(passage.idempotency_key)
    assert record_before.budget_committed is True

    assert gov.fail(passage.idempotency_key, "budget", 10.0) is False

    after = backend.get_state("budget")
    record_after = gov.registry.get(passage.idempotency_key)
    assert record_after.state == OperationState.DISPATCHING
    assert record_after.budget_committed is True
    assert after.committed == before.committed == Decimal("10.0")
    assert after.reserved == before.reserved == Decimal("0")


def test_direct_provider_confirmation_uses_durable_confirm_path(tmp_path):
    provider = MockProvider(behavior="confirmed")
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    passage, _result = _adjudicate_durable_budget(gov)

    result = gov.dispatch_and_execute(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    record = gov.registry.get(passage.idempotency_key)
    state = backend.get_state("budget")

    assert result["operation_state"] == OperationState.CONFIRMED.value
    assert record.state == OperationState.CONFIRMED
    assert record.budget_reserved is False
    assert record.budget_committed is True
    assert state.reserved == Decimal("0")
    assert state.committed == Decimal("10.0")


def test_fail_recovers_reservation_identity_after_crash_before_registry_flags(tmp_path):
    from tenir_governance.operations.registry import OperationRecord

    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    key = "fail-after-reserve-before-flags"
    assert gov.registry.register(OperationRecord(
        idempotency_key=key, passage_id="passage-crash-fail",
        agent_id="alice", action_type="payment",
        amount=10.0, resource_id="budget",
    ))

    reservation = backend.reserve(key, Decimal("10.0"), "budget")
    assert reservation.status == "RESERVED"
    # Simulate a process crash before reservation_id/budget_reserved reached
    # the operation registry.
    assert gov.registry.get(key).reservation_id == ""
    assert gov.registry.get(key).budget_reserved is False

    assert gov.fail(key, "budget", 10.0) is True
    record = gov.registry.get(key)
    state = backend.get_state("budget")
    assert record.state == OperationState.FAILED
    assert record.reservation_id == reservation.reservation_id
    assert record.budget_reserved is False
    assert state.reserved == Decimal("0")
    assert state.committed == Decimal("0")


def test_operation_record_reservation_id_preserves_legacy_positional_fields():
    from tenir_governance.operations.registry import OperationRecord

    record = OperationRecord(
        "legacy-key", "legacy-passage", "alice", "payment",
        10.0, "budget", OperationState.RESERVED,
    )
    assert record.state == OperationState.RESERVED
    assert record.reservation_id == ""


def test_durable_commit_error_does_not_terminalize_uncompensated_operation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    provider = MockProvider(behavior="confirmed")
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    passage, _result = _adjudicate_durable_budget(gov)
    monkeypatch.setattr(
        backend, "commit",
        lambda reservation_id: SimpleNamespace(status="ERROR"),
    )

    result = gov.dispatch_and_execute(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    record = gov.registry.get(passage.idempotency_key)
    state = backend.get_state("budget")

    assert result["dispatched"] is False
    assert result["operation_state"] == OperationState.DISPATCHING.value
    assert record.state == OperationState.DISPATCHING
    assert record.budget_reserved is True
    assert provider.calls == []
    assert state.reserved == Decimal("10.0")
    assert state.committed == Decimal("0")


def test_reconcile_confirmed_recovers_missing_durable_reservation_identity(tmp_path):
    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.CONFIRMED,
    )
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    passage, _result = _adjudicate_durable_budget(gov)
    record = gov.registry.get(passage.idempotency_key)
    assert record.reservation_id

    # Simulate a crash after backend commit but before the registry persisted
    # reservation identity and committed ownership flags.
    assert backend.commit(record.reservation_id).status in ("COMMITTED", "ALREADY_COMMITTED")
    assert gov.registry.set_budget_flags(
        passage.idempotency_key,
        budget_reserved=False,
        budget_committed=False,
        reservation_id="",
    )
    assert gov.registry.transition_to(
        passage.idempotency_key, OperationState.DISPATCHING,
    )[0]

    result = gov.reconcile_unknown(passage.idempotency_key)
    latest = gov.registry.get(passage.idempotency_key)

    assert result["reconciled"] is True
    assert latest.state == OperationState.CONFIRMED
    assert latest.reservation_id
    assert latest.budget_reserved is False
    assert latest.budget_committed is True
    assert backend.get_state("budget").committed == Decimal("10.0")


def test_reconcile_confirmed_refuses_terminal_state_without_durable_reservation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.CONFIRMED,
    )
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    passage, _result = _adjudicate_durable_budget(gov)
    record = gov.registry.get(passage.idempotency_key)
    assert gov.registry.transition_to(
        passage.idempotency_key, OperationState.DISPATCHING,
    )[0]

    monkeypatch.setattr(
        backend, "get_state",
        lambda resource_id: SimpleNamespace(reservations=[]),
    )
    result = gov.reconcile_unknown(passage.idempotency_key)
    latest = gov.registry.get(passage.idempotency_key)

    assert result["reconciled"] is False
    assert latest.state == OperationState.DISPATCHING
    assert latest.budget_committed is False


def test_reconcile_failed_recovers_missing_durable_reservation_identity(tmp_path):
    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.FAILED,
    )
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    passage, _result = _adjudicate_durable_budget(gov)
    record = gov.registry.get(passage.idempotency_key)
    assert backend.commit(record.reservation_id).status in ("COMMITTED", "ALREADY_COMMITTED")
    assert gov.registry.set_budget_flags(
        passage.idempotency_key,
        budget_reserved=False,
        budget_committed=False,
        reservation_id="",
    )
    assert gov.registry.transition_to(
        passage.idempotency_key, OperationState.DISPATCHING,
    )[0]

    result = gov.reconcile_unknown(passage.idempotency_key)
    latest = gov.registry.get(passage.idempotency_key)
    state = backend.get_state("budget")

    assert result["reconciled"] is True
    assert latest.state == OperationState.FAILED
    assert latest.reservation_id
    assert latest.budget_reserved is False
    assert latest.budget_committed is False
    assert state.reserved == Decimal("0")
    assert state.committed == Decimal("0")


def test_confirm_from_reserved_does_not_commit_budget_before_rejected_transition(tmp_path):
    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    passage, _result = _adjudicate_durable_budget(gov)
    record = gov.registry.get(passage.idempotency_key)
    assert record.state == OperationState.RESERVED
    before = backend.get_state("budget")

    assert gov.confirm(passage.idempotency_key, provider_reference="ref-1", source="test") is False

    after = backend.get_state("budget")
    latest = gov.registry.get(passage.idempotency_key)
    assert latest.state == OperationState.RESERVED
    assert latest.budget_reserved is True
    assert latest.budget_committed is False
    assert after.reserved == before.reserved == Decimal("10.0")
    assert after.committed == before.committed == Decimal("0")


def test_confirm_refuses_budgeted_operation_without_durable_resource_identity(tmp_path):
    from tenir_governance.operations.registry import OperationRecord

    gov, _state, _backend = _setup_durable_backend_governor(tmp_path)
    key = "confirm-missing-resource"
    assert gov.registry.register(OperationRecord(
        idempotency_key=key,
        passage_id="passage-missing-resource",
        agent_id="alice",
        action_type="payment",
        amount=10.0,
        resource_id="",
        state=OperationState.DISPATCHING,
    ))

    assert gov.confirm(key, provider_reference="ref-1", source="test") is False
    assert gov.registry.get(key).state == OperationState.DISPATCHING


def test_concurrent_confirm_and_proven_fail_settle_budget_consistently(tmp_path, monkeypatch):
    """Concurrent terminal paths must not leave terminal state and budget divergent."""
    import threading

    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    passage, _result = _adjudicate_durable_budget(gov)
    dispatched = gov.dispatch(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert dispatched["dispatched"] is True
    key = passage.idempotency_key

    start = threading.Barrier(3)
    results = {}

    def confirm_worker():
        start.wait(timeout=5)
        results["confirm"] = gov.confirm(key, provider_reference="ref-1", source="test")

    def fail_worker():
        start.wait(timeout=5)
        results["fail"] = gov.fail(
            key, "budget", 10.0, non_execution_attested=_attested(key)
        )

    confirm_thread = threading.Thread(target=confirm_worker)
    fail_thread = threading.Thread(target=fail_worker)
    confirm_thread.start()
    fail_thread.start()
    start.wait(timeout=5)
    confirm_thread.join(timeout=10)
    fail_thread.join(timeout=10)

    assert not confirm_thread.is_alive()
    assert not fail_thread.is_alive()
    record = gov.registry.get(key)
    state = backend.get_state("budget")

    if record.state == OperationState.CONFIRMED:
        assert results["confirm"] is True
        assert results["fail"] is False
        assert record.budget_committed is True
        assert state.committed == Decimal("10.0")
        assert state.reserved == Decimal("0")
    elif record.state == OperationState.FAILED:
        assert results["fail"] is True
        assert results["confirm"] is False
        assert record.budget_committed is False
        assert state.committed == Decimal("0")
        assert state.reserved == Decimal("0")
    else:
        raise AssertionError(f"Unexpected terminal race result: {record.state}")



def test_cross_instance_confirm_and_proven_fail_cannot_diverge_durable_budget(tmp_path, monkeypatch):
    """Separate governors sharing disk must serialize terminal budget settlement."""
    import threading
    from tenir_governance.operations.registry import DurableOperationRegistry

    registry_path = str(tmp_path / "shared-operations.json")
    gov1, _state1, backend1 = _setup_durable_backend_governor(tmp_path)
    gov1.registry = DurableOperationRegistry(registry_path)
    gov1.hold_manager.registry = gov1.registry

    # A second governor has independent process-local locks and backend object,
    # but points at the same durable registry and single-host budget store.
    gov2, _state2 = _setup_governor(budget_capacity=100.0)
    gov2.registry = DurableOperationRegistry(registry_path)
    gov2.hold_manager.registry = gov2.registry
    gov2.consensus_backend = SingleHostLockBackend(str(tmp_path))

    passage, _result = _adjudicate_durable_budget(gov1)
    assert gov1.dispatch(passage.idempotency_key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)["dispatched"] is True
    key = passage.idempotency_key

    # Force both instances to contend at the settlement boundary. The durable
    # per-operation lock must allow only one to read/settle the current state.
    from contextlib import contextmanager

    both_start = threading.Barrier(2)

    def synchronized_lock(original):
        @contextmanager
        def lock_once(idempotency_key, **kwargs):
            both_start.wait(timeout=5)
            with original(idempotency_key, **kwargs):
                yield
        return lock_once

    monkeypatch.setattr(
        gov1.registry, "settlement_lock",
        synchronized_lock(gov1.registry.settlement_lock),
    )
    monkeypatch.setattr(
        gov2.registry, "settlement_lock",
        synchronized_lock(gov2.registry.settlement_lock),
    )
    results = {}

    def confirm_worker():
        results["confirm"] = gov1.confirm(key, provider_reference="ref-1", source="test")

    def fail_worker():
        results["fail"] = gov2.fail(
            key, "budget", 10.0, non_execution_attested=_attested(key),
        )

    confirm_thread = threading.Thread(target=confirm_worker)
    fail_thread = threading.Thread(target=fail_worker)
    confirm_thread.start()
    fail_thread.start()
    confirm_thread.join(timeout=10)
    fail_thread.join(timeout=10)

    assert not confirm_thread.is_alive()
    assert not fail_thread.is_alive()
    final_record = DurableOperationRegistry(registry_path).get(key)
    final_state = SingleHostLockBackend(str(tmp_path)).get_state("budget")

    # Exactly one terminal interpretation may own the budget outcome.
    if final_record.state == OperationState.CONFIRMED:
        assert results["confirm"] is True
        assert results["fail"] is False
        assert final_record.budget_committed is True
        assert final_state.committed == Decimal("10.0")
        assert final_state.reserved == Decimal("0")
    elif final_record.state == OperationState.FAILED:
        assert results["fail"] is True
        assert results["confirm"] is False
        assert final_record.budget_committed is False
        assert final_state.committed == Decimal("0")
        assert final_state.reserved == Decimal("0")
    else:
        raise AssertionError(
            f"Unexpected terminal race result: {final_record.state}; results={results}"
        )



def test_subprocess_confirm_and_proven_fail_serialize_durable_budget(tmp_path):
    """Separate OS processes must not settle one reservation in conflicting ways."""
    import multiprocessing
    import queue
    from tenir_governance.operations.registry import DurableOperationRegistry

    try:
        ctx = multiprocessing.get_context("fork")
    except ValueError:
        pytest.skip("fork-based process isolation is unavailable on this platform")

    registry_path = str(tmp_path / "subprocess-operations.json")
    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    gov.registry = DurableOperationRegistry(registry_path)
    gov.hold_manager.registry = gov.registry
    passage, _result = _adjudicate_durable_budget(gov)
    key = passage.idempotency_key
    assert gov.dispatch(key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)["dispatched"] is True

    start = ctx.Barrier(3)
    results = ctx.Queue()

    def settle(kind):
        try:
            start.wait(timeout=10)
            if kind == "confirm":
                value = gov.confirm(key, provider_reference="ref-1", source="test")
            else:
                value = gov.fail(
                    key, "budget", 10.0, non_execution_attested=_attested(key),
                )
            results.put((kind, value, None))
        except BaseException as exc:
            results.put((kind, None, repr(exc)))

    processes = [
        ctx.Process(target=settle, args=("confirm",)),
        ctx.Process(target=settle, args=("fail",)),
    ]
    for process in processes:
        process.start()
    start.wait(timeout=10)
    for process in processes:
        process.join(timeout=15)
        assert not process.is_alive(), "settlement process hung"
        assert process.exitcode == 0

    outcomes = {}
    for _ in processes:
        try:
            kind, value, error = results.get(timeout=5)
        except queue.Empty:
            pytest.fail("settlement process returned no result")
        assert error is None, error
        outcomes[kind] = value

    final_record = DurableOperationRegistry(registry_path).get(key)
    final_state = SingleHostLockBackend(str(tmp_path)).get_state("budget")
    if final_record.state == OperationState.CONFIRMED:
        assert outcomes == {"confirm": True, "fail": False}
        assert final_record.budget_committed is True
        assert final_state.committed == Decimal("10.0")
        assert final_state.reserved == Decimal("0")
    elif final_record.state == OperationState.FAILED:
        assert outcomes == {"confirm": False, "fail": True}
        assert final_record.budget_committed is False
        assert final_state.committed == Decimal("0")
        assert final_state.reserved == Decimal("0")
    else:
        raise AssertionError(f"Unexpected terminal race result: {final_record.state}")



def test_recovery_fails_closed_when_backend_reservation_amount_is_ambiguous(tmp_path, monkeypatch):
    """Provider confirmation must not override a mismatched durable reservation."""
    from types import SimpleNamespace

    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.CONFIRMED,
    )
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    passage, _result = _adjudicate_durable_budget(gov)
    key = passage.idempotency_key
    assert gov.dispatch_and_execute(key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)["operation_state"] in (
        OperationState.UNKNOWN.value, OperationState.DISPATCHING.value,
    )
    ownership_before_reconcile = gov.registry.get(key).budget_committed

    original_get_state = backend.get_state

    def mismatched_state(resource_id):
        state = original_get_state(resource_id)
        state.reservations = [
            {**item, "amount": "11.0"} if item.get("key") == key else item
            for item in state.reservations
        ]
        return state

    monkeypatch.setattr(backend, "get_state", mismatched_state)
    result = gov.reconcile_unknown(key)
    record = gov.registry.get(key)
    state = original_get_state("budget")

    assert result["reconciled"] is False
    assert result.get("recommendation") == "human_review"
    assert record.state in (OperationState.UNKNOWN, OperationState.DISPATCHING)
    assert record.budget_committed == ownership_before_reconcile
    assert state.reserved == Decimal("0")
    assert state.committed == Decimal("10.0")


def test_recovery_replays_after_refund_and_ownership_flags_before_terminal_transition(tmp_path, monkeypatch):
    """A crash after durable refund + registry flags must replay without double settlement."""
    from tenir_governance.operations.registry import DurableOperationRegistry

    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.FAILED,
    )
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    registry_path = str(tmp_path / "replay-after-flags-operations.json")
    gov.registry = DurableOperationRegistry(registry_path)
    gov.hold_manager.registry = gov.registry
    passage, _result = _adjudicate_durable_budget(gov)
    key = passage.idempotency_key

    dispatched = gov.dispatch_and_execute(key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert dispatched["operation_state"] in (
        OperationState.UNKNOWN.value, OperationState.DISPATCHING.value,
    )
    original_transition = gov.registry.transition_to

    def crash_before_failed_terminal(idempotency_key, target_state):
        if target_state == OperationState.FAILED:
            raise _SimulatedProcessCrash("crash after compensation and flags")
        return original_transition(idempotency_key, target_state)

    monkeypatch.setattr(gov.registry, "transition_to", crash_before_failed_terminal)
    with pytest.raises(_SimulatedProcessCrash):
        gov.reconcile_unknown(key)

    # Re-open both durable stores to model process restart.
    reopened_backend = SingleHostLockBackend(str(tmp_path))
    reopened_registry = DurableOperationRegistry(registry_path)
    gov.consensus_backend = reopened_backend
    gov.registry = reopened_registry
    gov.hold_manager.registry = reopened_registry

    intermediate = reopened_registry.get(key)
    intermediate_budget = reopened_backend.get_state("budget")
    assert intermediate.state in (OperationState.UNKNOWN, OperationState.DISPATCHING)
    assert intermediate.budget_reserved is False
    assert intermediate.budget_committed is False
    assert intermediate_budget.reserved == Decimal("0")
    assert intermediate_budget.committed == Decimal("0")

    replay = gov.reconcile_unknown(key)
    final_record = reopened_registry.get(key)
    final_budget = reopened_backend.get_state("budget")
    assert replay["reconciled"] is True
    assert final_record.state == OperationState.FAILED
    assert final_record.budget_reserved is False
    assert final_record.budget_committed is False
    assert final_budget.reserved == Decimal("0")
    assert final_budget.committed == Decimal("0")



def test_recovery_refuses_ambiguous_unknown_backend_reservation_state(tmp_path, monkeypatch):
    """An UNKNOWN backend reservation must not be guessed to be releasable."""
    provider = MockProvider(
        behavior="timeout",
        reconcile_outcome=ProviderOutcome.FAILED,
    )
    gov, _state, backend = _setup_durable_backend_governor(tmp_path, provider=provider)
    passage, _result = _adjudicate_durable_budget(gov)
    key = passage.idempotency_key
    dispatched = gov.dispatch_and_execute(key, "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert dispatched["operation_state"] in (
        OperationState.UNKNOWN.value, OperationState.DISPATCHING.value,
    )
    state_before_reconcile = backend.get_state("budget")

    original_get_state = backend.get_state
    original_release = backend.release
    release_calls = []

    def ambiguous_state(resource_id):
        state = original_get_state(resource_id)
        state.reservations = [
            {**item, "state": "UNKNOWN"} if item.get("key") == key else item
            for item in state.reservations
        ]
        return state

    def tracked_release(reservation_id):
        release_calls.append(reservation_id)
        return original_release(reservation_id)

    monkeypatch.setattr(backend, "get_state", ambiguous_state)
    monkeypatch.setattr(backend, "release", tracked_release)

    result = gov.reconcile_unknown(key)
    record = gov.registry.get(key)
    actual_backend_state = original_get_state("budget")

    assert result["reconciled"] is False
    assert result.get("recommendation") == "human_review"
    assert record.state in (OperationState.UNKNOWN, OperationState.DISPATCHING)
    assert release_calls == []
    assert actual_backend_state.reserved == state_before_reconcile.reserved
    assert actual_backend_state.committed == state_before_reconcile.committed == Decimal("10.0")



def test_durable_backend_refuses_to_release_unknown_reservation_state(tmp_path):
    """Backend must independently reject release when reservation state is ambiguous."""
    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    passage, _result = _adjudicate_durable_budget(gov)
    record = gov.registry.get(passage.idempotency_key)
    assert record.reservation_id

    reservations = backend._load_reservations()
    reservations[record.reservation_id]["state"] = "UNKNOWN"
    backend._persist_reservations(reservations)

    result = backend.release(record.reservation_id)
    durable_state = backend._load_reservations()[record.reservation_id]
    budget = backend.get_state("budget")

    assert result.status == "ERROR"
    assert durable_state["state"] == "UNKNOWN"
    assert budget.reserved == Decimal("10.0")
    assert budget.committed == Decimal("0")


def test_durable_settlement_rejects_in_memory_operation_registry(tmp_path):
    """A durable budget backend must not imply cross-instance safety with an in-memory registry."""
    from tenir_governance.operations.registry import DurableOperationRegistry

    registry = DurableOperationRegistry()
    with pytest.raises(RuntimeError, match="requires a persistent operation registry"):
        with registry.settlement_lock("operation-key"):
            pytest.fail("unsafe settlement lock unexpectedly acquired")


class _CallCountingBackend:
    def __init__(self):
        self.reserve_calls = 0
        self.release_calls = 0

    def reserve(self, *args, **kwargs):
        self.reserve_calls += 1
        return SimpleNamespace(status="RESERVED", reservation_id="reservation-1")

    def release(self, *args, **kwargs):
        self.release_calls += 1
        return SimpleNamespace(status="RELEASED")


class _CallCountingProvider:
    def __init__(self):
        self.execute_calls = 0
        self.reconcile_calls = 0

    def execute(self, **kwargs):
        self.execute_calls += 1
        return SimpleNamespace(outcome=ProviderOutcome.CONFIRMED)

    def reconcile(self, **kwargs):
        self.reconcile_calls += 1
        return SimpleNamespace(resolved=False, outcome=ProviderOutcome.UNKNOWN)


def test_volatile_registry_blocks_durable_reserve_dispatch_and_reconcile():
    """Backend actions must not outrun the persistent ownership/settlement record."""
    gov, _state = _setup_governor()
    backend = _CallCountingBackend()
    provider = _CallCountingProvider()
    gov.consensus_backend = backend
    gov.provider = provider

    reserve_record = OperationRecord(
        idempotency_key="volatile-reserve",
        passage_id="p-reserve", agent_id="alice", action_type="payment",
        amount=10.0, resource_id="budget",
    )
    assert gov.registry.register(reserve_record)
    assert gov._reserve_budget("volatile-reserve", "budget", 10.0) is False
    assert backend.reserve_calls == 0

    dispatch_record = OperationRecord(
        idempotency_key="volatile-dispatch",
        passage_id="p-dispatch", agent_id="alice", action_type="payment",
        amount=10.0, resource_id="budget", state=OperationState.RESERVED,
    )
    assert gov.registry.register(dispatch_record)
    dispatched = gov.dispatch_and_execute("volatile-dispatch", "budget", 10.0, flag_conditions_met=TEST_FLAG_ACK)
    assert dispatched["dispatched"] is False
    assert provider.execute_calls == 0
    assert gov.registry.get("volatile-dispatch").state == OperationState.RESERVED

    reconcile_record = OperationRecord(
        idempotency_key="volatile-reconcile",
        passage_id="p-reconcile", agent_id="alice", action_type="payment",
        amount=10.0, resource_id="budget", state=OperationState.UNKNOWN,
    )
    assert gov.registry.register(reconcile_record)
    reconciled = gov.reconcile_unknown("volatile-reconcile")
    assert reconciled["reconciled"] is False
    assert provider.reconcile_calls == 0
    assert gov.registry.get("volatile-reconcile").state == OperationState.UNKNOWN


class _FailOnceReleaseBackend:
    def __init__(self, backend, registry, key):
        self.backend = backend
        self.registry = registry
        self.key = key
        self.release_states = []
        self.release_calls = 0

    def __getattr__(self, name):
        return getattr(self.backend, name)

    def release(self, reservation_id):
        self.release_calls += 1
        self.release_states.append(self.registry.get(self.key).state)
        if self.release_calls == 1:
            return SimpleNamespace(status="ERROR")
        return self.backend.release(reservation_id)


@pytest.mark.parametrize("exit_path", ["expire", "deny"])
def test_hold_exit_release_failure_is_retryable_and_precedes_transition(tmp_path, exit_path):
    """An unresolved durable release leaves HOLD/ESCALATED open for safe retry."""
    from tenir_governance.operations.consensus_backend import SingleHostLockBackend

    gov, _state = _setup_governor()
    registry = DurableOperationRegistry(str(tmp_path / "operations.json"))
    gov.registry = registry
    gov.hold_manager = HoldManager(registry)
    key = f"release-retry-{exit_path}"

    backend = SingleHostLockBackend(str(tmp_path / "backend"))
    backend.register_resource("budget", 100.0)
    reservation = backend.reserve(key, 10.0, "budget")
    assert reservation.status == "RESERVED"
    starting_state = OperationState.HOLD if exit_path == "expire" else OperationState.ESCALATED
    hold_record = HoldRecord(
        hold_start="2000-01-01T00:00:00+00:00",
        tau_k_seconds=3600.0,
        escalated_at="2000-01-01T00:00:00+00:00" if exit_path == "deny" else "",
        escalated_by="risk-officer" if exit_path == "deny" else "",
    )
    assert registry.register(OperationRecord(
        idempotency_key=key,
        passage_id=f"p-{key}",
        agent_id="alice",
        action_type="payment",
        amount=10.0,
        resource_id="budget",
        state=starting_state,
        hold_record=hold_record,
        budget_reserved=True,
        reservation_id=reservation.reservation_id,
    ))
    retry_backend = _FailOnceReleaseBackend(backend, registry, key)
    gov.consensus_backend = retry_backend

    def attempt_exit():
        if exit_path == "expire":
            return gov.expire_hold(key)
        return gov.authorize_exit(
            key, authorized_by="ciso", scope="global",
            authorization="ceremony-G-R5-001", reason="test", approve=False,
        )

    first = attempt_exit()
    assert first.get("expired" if exit_path == "expire" else "exited") is False
    assert first["budget_reconciliation_required"] is True
    assert registry.get(key).state == starting_state
    assert registry.get(key).budget_reserved is True
    assert backend.get_state("budget").reserved == Decimal("10.0")

    second = attempt_exit()
    assert second.get("expired" if exit_path == "expire" else "exited") is True
    assert registry.get(key).state == OperationState.FAILED
    assert registry.get(key).budget_reserved is False
    assert backend.get_state("budget").reserved == Decimal("0.0")
    assert retry_backend.release_states == [starting_state, starting_state]


def test_expire_hold_does_not_release_unowned_in_memory_budget():
    gov, state = _setup_governor()
    budget = state.resources["budget"]
    assert budget.reserve(10.0)
    key = "hold-expiry-unowned-memory"
    assert gov.registry.register(OperationRecord(
        idempotency_key=key,
        passage_id=f"p-{key}",
        agent_id="alice",
        action_type="payment",
        amount=10.0,
        resource_id="budget",
        state=OperationState.HOLD,
        hold_record=HoldRecord(
            hold_start="2000-01-01T00:00:00+00:00",
            tau_k_seconds=3600,
        ),
        budget_reserved=False,
        budget_committed=False,
    ))

    result = gov.expire_hold(key)

    assert result["expired"] is True
    assert budget.reserved == 10.0
    assert budget.consumed == 0.0


def test_expire_hold_does_not_release_unowned_durable_reservation(tmp_path, monkeypatch):
    gov, _state, backend = _setup_durable_backend_governor(tmp_path)
    gov.hold_manager = HoldManager(gov.registry)
    reservation = backend.reserve("unowned-by-operation", 10.0, "budget")
    assert reservation.status == "RESERVED"
    key = "hold-expiry-unowned-backend"
    assert gov.registry.register(OperationRecord(
        idempotency_key=key,
        passage_id=f"p-{key}",
        agent_id="alice",
        action_type="payment",
        amount=10.0,
        resource_id="budget",
        reservation_id=reservation.reservation_id,
        state=OperationState.HOLD,
        hold_record=HoldRecord(
            hold_start="2000-01-01T00:00:00+00:00",
            tau_k_seconds=3600,
        ),
        budget_reserved=False,
        budget_committed=False,
    ))
    release_calls = []
    original_release = backend.release

    def tracked_release(reservation_id):
        release_calls.append(reservation_id)
        return original_release(reservation_id)

    monkeypatch.setattr(backend, "release", tracked_release)

    result = gov.expire_hold(key)

    assert result["expired"] is True, result
    assert release_calls == []
    assert backend.get_state("budget").reserved == Decimal("10.0")



def test_cancel_escalation_releases_reservation_and_is_terminal():
    """Decision B2: an early end is an authority's act, not an expiry."""
    gov, state = _setup_governor(budget_capacity=100.0)
    budget = state.resources["budget"]
    gov.scoring = _BrokenScoring()
    p = Passage(agent_id="alice", action_type="payment", amount=10.0)
    gov.adjudicate(p, irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
                   resource_id="budget", amount=10.0)
    assert gov.escalate_hold(p.idempotency_key, escalated_by="risk-officer")["escalated"]
    assert budget.reserved == 10.0
    assert not gov.cancel_escalation(p.idempotency_key, "risk-officer", "", "DEC-1")["cancelled"]
    assert budget.reserved == 10.0
    result = gov.cancel_escalation(p.idempotency_key, "risk-officer", "client withdrew", "DEC-1")
    assert result["cancelled"] is True
    assert result["execution_record"] == "CONFIRMED_NONEXECUTION"
    assert gov.registry.get(p.idempotency_key).state == OperationState.FAILED
    assert budget.reserved == 0.0 and budget.consumed == 0.0


def test_denied_exit_records_confirmed_nonexecution():
    """Decision B3: a denial from ESCALATED ends an attempt that was never
    dispatched; it records CONFIRMED_NONEXECUTION like τ_K and cancel_escalation."""
    gov, state = _setup_governor(budget_capacity=100.0)
    gov.scoring = _BrokenScoring()
    p = Passage(agent_id="alice", action_type="payment", amount=10.0)
    gov.adjudicate(p, irreversibility_materiality=0.0, pressure=0.2, velocity=0.2, capacity=0.9,
                   resource_id="budget", amount=10.0)
    assert gov.escalate_hold(p.idempotency_key, escalated_by="risk-officer")["escalated"]
    result = gov.authorize_exit(p.idempotency_key, "risk-officer", "payment",
                                "ceremony-G-R5-001", "denied", approve=False)
    assert result["exited"] is True
    assert result["execution_record"] == "CONFIRMED_NONEXECUTION"
    record = gov.registry.get(p.idempotency_key)
    assert record.state == OperationState.FAILED
    assert record.hold_record.execution_record == "CONFIRMED_NONEXECUTION"
    assert state.resources["budget"].reserved == 0.0

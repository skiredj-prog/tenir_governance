"""X7, runtime timestamps (5.8 development line, local, not released).

Candidate requirement X7 of the REG Translation Studio (prototype v6, 2026-12-15):
the runtime, not a scenario, dates the lifecycle of each operation and each
query to the provider about an outcome. Criteria CR-04 and CR-06 of the run
"policy -> control -> proof" (frozen 2026-12-16 05:49:32Z, before this code):

CR-04  every operation carries created_at, updated_at and an ordered state
       history; every provider.reconcile() call leaves exactly one dated
       ``reconciliation`` ledger entry; the chain verifies.
CR-06  default clock: UTC times between the instant before and the instant
       after the call, non-decreasing.

tests/fixtures/studio/journal-v1.schema.json is the Studio's
interfaces/journal-v1.schema.json, byte for byte (sha256 81805a1e...).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jsonschema
import pytest

from tenir_governance import (
    Agent, CompositionPolicy, DualKernelGovernor, DurableOperationRegistry,
    MembraneState, Passage, Resource, ScoringKernelAdapter, TransitionMembrane,
)
from tenir_governance.composition.lattice import HashChainedLedger
from tenir_governance.controls import export_journal
from tenir_governance.operations.provider import DispatchResult, ProviderOutcome, ReconciliationResult
from tenir_governance.operations.registry import OperationRecord, OperationState
from tenir_kernel.kernel import TenirKernel

CONDITION = "automatic check: the amount is compared with the account limit"
MEASURES = dict(pressure=0.2, velocity=0.2, capacity=0.9, authority=0.9, context_fit=1.0,
                evidence_quality=1.0, option_space=0.9, irreversibility_materiality=0.1)
SCHEMA = json.loads((Path(__file__).parent / "fixtures" / "studio" / "journal-v1.schema.json").read_text(encoding="utf-8"))


class StepClock:
    """A deployment clock that moves only when told to."""

    def __init__(self, start=datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)):
        self.now = start

    def __call__(self):
        return self.now

    def wait(self, minutes):
        self.now += timedelta(minutes=minutes)


class Provider:
    """Synthetic provider: the reply to execute() is lost; reconcile() answers as scripted."""

    def __init__(self, answers=()):
        self.answers = list(answers)
        self.reconcile_calls = 0

    def execute(self, idempotency_key, action_type, amount, agent_id, metadata=None):
        return DispatchResult(outcome=ProviderOutcome.UNKNOWN, error="reply lost (synthetic)")

    def reconcile(self, idempotency_key, provider_reference=""):
        self.reconcile_calls += 1
        answer = self.answers.pop(0) if self.answers else "unresolved"
        if answer == "raise":
            raise RuntimeError("provider unavailable (synthetic)")
        if answer == "confirmed":
            return ReconciliationResult(resolved=True, outcome=ProviderOutcome.CONFIRMED, provider_reference="ref-1")
        if answer == "failed":
            return ReconciliationResult(resolved=True, outcome=ProviderOutcome.FAILED)
        return ReconciliationResult(resolved=False, outcome=ProviderOutcome.UNKNOWN)


def governor(clock=None, provider=None, store_path=None, **kwargs):
    state = MembraneState()
    state.register_resource(Resource(resource_id="budget", capacity=100000.0))
    state.register_agent(Agent(agent_id="agent", authority_score=0.9))
    registry = DurableOperationRegistry(store_path=store_path, clock=clock)
    return DualKernelGovernor(
        ScoringKernelAdapter(TenirKernel()), TransitionMembrane(state), registry=registry,
        provider=provider, policy=CompositionPolicy(flag_conditions=(CONDITION,)), clock=clock, **kwargs,
    )


def admit(gov, key, amount=100.0):
    passage = Passage(passage_id="p-" + key, idempotency_key=key, agent_id="agent",
                      action_type="payment", amount=amount)
    return gov.adjudicate(passage, resource_id="budget", amount=amount, payload={"invoice": key}, **MEASURES)


def send(gov, key):
    return gov.dispatch_and_execute(key, metadata={"invoice": key}, flag_conditions_met={CONDITION: "done"})


def test_registry_stamps_creation_update_and_history_with_the_deployment_clock():
    clock = StepClock()
    gov = governor(clock=clock, provider=Provider(["confirmed"]))
    assert admit(gov, "k1")["operation_state"] == "reserved"
    clock.wait(1)
    assert send(gov, "k1")["operation_state"] == "unknown"
    clock.wait(12)
    assert gov.reconcile_unknown("k1")["operation_state"] == "confirmed"
    record = gov.registry.get("k1")
    assert record.created_at == "2026-12-15T09:00:00+00:00"
    assert record.updated_at == "2026-12-15T09:13:00+00:00"
    assert record.state_history == [
        {"state": "created", "at": "2026-12-15T09:00:00+00:00"},
        {"state": "reserved", "at": "2026-12-15T09:00:00+00:00"},
        {"state": "dispatching", "at": "2026-12-15T09:01:00+00:00"},
        {"state": "unknown", "at": "2026-12-15T09:01:00+00:00"},
        {"state": "confirmed", "at": "2026-12-15T09:13:00+00:00"},
    ]
    assert all(e.timestamp.startswith("2026-12-15T09:") for e in gov.ledger.entries)
    assert gov.ledger.verify_chain()


def test_history_survives_the_durable_store(tmp_path):
    clock = StepClock()
    store = str(tmp_path / "ops.json")
    gov = governor(clock=clock, provider=Provider(), store_path=store)
    admit(gov, "k1")
    clock.wait(3)
    send(gov, "k1")
    reloaded = DurableOperationRegistry(store_path=store).get("k1")
    assert [s["state"] for s in reloaded.state_history] == ["created", "reserved", "dispatching", "unknown"]
    assert reloaded.updated_at == "2026-12-15T09:03:00+00:00"
    assert json.loads(Path(store).read_text())["k1"]["created_at"] == "2026-12-15T09:00:00+00:00"


def test_one_reconciliation_entry_per_provider_query_whatever_the_answer():
    clock = StepClock()
    provider = Provider(["raise", "unresolved", "confirmed"])
    gov = governor(clock=clock, provider=provider)
    admit(gov, "k1")
    send(gov, "k1")
    for minutes in (5, 10, 20):
        clock.wait(minutes)
        gov.reconcile_unknown("k1")
    # A reconciliation the runtime does not send to the provider leaves nothing.
    clock.wait(1)
    assert gov.reconcile_unknown("k1")["reconciled"] is False  # already confirmed
    assert gov.reconcile_unknown("absent")["reconciled"] is False
    entries = [e for e in gov.ledger.entries if e.kernel == "reconciliation"]
    answers = [(e.decision, e.timestamp) for e in entries]
    assert provider.reconcile_calls == 3
    assert answers == [
        ("PROVIDER_ERROR", "2026-12-15T09:05:00+00:00"),
        ("UNRESOLVED", "2026-12-15T09:15:00+00:00"),
        ("CONFIRMED", "2026-12-15T09:35:00+00:00"),
    ]
    assert all(e.idempotency_key == "k1" for e in entries)
    assert gov.ledger.verify_chain()


def test_failed_answer_is_recorded_before_settlement():
    clock = StepClock()
    gov = governor(clock=clock, provider=Provider(["failed"]))
    admit(gov, "k1")
    send(gov, "k1")
    clock.wait(7)
    assert gov.reconcile_unknown("k1")["operation_state"] == "failed"
    entry = [e for e in gov.ledger.entries if e.kernel == "reconciliation"]
    assert [(e.decision, e.timestamp) for e in entry] == [("FAILED", "2026-12-15T09:07:00+00:00")]
    assert gov.registry.get("k1").state_history[-1] == {"state": "failed", "at": "2026-12-15T09:07:00+00:00"}


def test_default_clock_is_utc_between_before_and_after_and_non_decreasing():
    before = datetime.now(timezone.utc)
    gov = governor(provider=Provider(["confirmed"]))
    admit(gov, "k1")
    send(gov, "k1")
    gov.reconcile_unknown("k1")
    after = datetime.now(timezone.utc)
    record = gov.registry.get("k1")
    stamps = [datetime.fromisoformat(s["at"]) for s in record.state_history]
    stamps += [datetime.fromisoformat(record.created_at), datetime.fromisoformat(record.updated_at)]
    stamps += [datetime.fromisoformat(e.timestamp) for e in gov.ledger.entries]
    assert all(s.utcoffset() == timedelta(0) for s in stamps)
    assert all(before <= s <= after for s in stamps)
    history = [datetime.fromisoformat(s["at"]) for s in record.state_history]
    assert history == sorted(history)
    ledger = [datetime.fromisoformat(e.timestamp) for e in gov.ledger.entries]
    assert ledger == sorted(ledger)


def test_a_clock_that_cannot_stamp_is_refused_and_registers_nothing():
    naive = lambda: datetime(2026, 12, 15, 9, 0)  # noqa: E731 - no time zone
    with pytest.raises(ValueError, match="time zone"):
        governor(clock=naive)
    registry = DurableOperationRegistry(clock=lambda: "09:00")
    record = OperationRecord(idempotency_key="k1", passage_id="p", agent_id="a", action_type="t")
    with pytest.raises(ValueError, match="timezone-aware"):
        registry.register(record)
    assert registry.get("k1") is None


def test_one_clock_per_deployment():
    clock, other = StepClock(), StepClock()
    state = MembraneState()
    with pytest.raises(ValueError, match="registry was built with another clock"):
        DualKernelGovernor(ScoringKernelAdapter(TenirKernel()), TransitionMembrane(state),
                           registry=DurableOperationRegistry(clock=other), clock=clock)
    with pytest.raises(ValueError, match="ledger was built with another clock"):
        DualKernelGovernor(ScoringKernelAdapter(TenirKernel()), TransitionMembrane(MembraneState()),
                           registry=DurableOperationRegistry(clock=clock),
                           ledger=HashChainedLedger(), clock=clock)
    # The registry's clock is adopted when the governor is given none.
    gov = DualKernelGovernor(ScoringKernelAdapter(TenirKernel()), TransitionMembrane(MembraneState()),
                             registry=DurableOperationRegistry(clock=clock))
    assert gov.clock is clock and gov.ledger.clock is clock


def test_a_failed_persist_leaves_state_and_history_paired(tmp_path, monkeypatch):
    clock = StepClock()
    store = str(tmp_path / "ops.json")
    gov = governor(clock=clock, provider=Provider(), store_path=store)
    admit(gov, "k1")
    clock.wait(2)
    registry = gov.registry

    def broken_persist():
        raise OSError("disk full (synthetic)")

    monkeypatch.setattr(registry, "_persist", broken_persist)
    with pytest.raises(OSError):
        registry.transition_to("k1", OperationState.FAILED)
    monkeypatch.undo()
    record = registry.get("k1")
    assert record.state == OperationState.RESERVED
    assert [s["state"] for s in record.state_history] == ["created", "reserved"]
    assert record.updated_at == "2026-12-15T09:00:00+00:00"


def test_records_written_before_x7_load_with_an_empty_history():
    legacy = OperationRecord(idempotency_key="k0", passage_id="p", agent_id="a", action_type="t").to_dict()
    for name in ("state_history", "created_at", "updated_at"):
        legacy.pop(name)
    record = OperationRecord.from_dict(legacy)
    assert record.state_history == [] and record.created_at == ""


def test_export_is_a_format_1_journal_whose_events_come_from_the_runtime_only():
    clock = StepClock()
    gov = governor(clock=clock, provider=Provider(["confirmed"]))
    admit(gov, "k1")
    send(gov, "k1")
    clock.wait(12)
    gov.reconcile_unknown("k1")
    clock.wait(108)
    journal = export_journal(gov, deployment="d1", synthetic=True,
                             provider_effects=[{"idempotency_key": "k1", "provider_reference": "ref-1",
                                                "action_type": "payment", "agent_id": "agent", "amount": 100.0,
                                                "payload": {"invoice": "k1"}, "payload_hash": "x"}])
    jsonschema.Draft202012Validator(SCHEMA).validate(journal)
    assert journal["events"] == [
        {"type": "OUTCOME_UNKNOWN", "subject": "k1", "at": "2026-12-15T09:00:00Z", "written_by": "runtime",
         "basis": "registry state history: the operation entered state unknown"},
        {"type": "OUTCOME_QUERIED", "subject": "k1", "at": "2026-12-15T09:12:00Z", "written_by": "runtime",
         "answer": "CONFIRMED", "basis": journal["events"][1]["basis"]},
    ]
    assert journal["events_observed_until"] == "2026-12-15T11:00:00Z"
    assert {e["kernel"] for e in journal["ledger"]} <= {"scoring", "membrane", "composed"}
    assert [e["kernel"] for e in journal["ledger_other_kernels"]] == ["reconciliation"]
    assert journal["source"]["ledger_chains_valid"] == {"d1": True}
    assert journal["operations"][0]["flag_conditions_met"] == {CONDITION: "done"}
    json.dumps(journal, allow_nan=False)


# CX-04 (candidate REG line, 2026-12-24; Aziz card 05:15:30Z "Tout sur l'horloge du déploiement"):
# every time the runtime writes about an operation, HOLD and τ_K included, comes from the
# deployment clock. Before this change attested_at, hold_start, escalated_at, resolved_at
# and the τ_K check read the system clock even when the deployment declared one.

def test_failed_answer_attestation_is_dated_by_the_deployment_clock():
    clock = StepClock()
    gov = governor(clock=clock, provider=Provider(["failed"]))
    admit(gov, "k1")
    send(gov, "k1")
    clock.wait(7)
    gov.reconcile_unknown("k1")
    attested = gov.registry.get("k1").non_execution_attested
    assert attested is not None and attested["attested_at"] == "2026-12-15T09:07:00+00:00"


def test_hold_times_and_tau_k_follow_the_deployment_clock():
    from tenir_governance.operations import HoldManager
    clock = StepClock()
    registry = DurableOperationRegistry(clock=clock)
    registry.register(OperationRecord(idempotency_key="h1", passage_id="p1", agent_id="agent", action_type="payment"))
    manager = HoldManager(registry)
    manager.enter_hold("h1", tau_k_seconds=300, tau_k_source="test")
    assert registry.get("h1").hold_record.hold_start == "2026-12-15T09:00:00+00:00"
    clock.wait(4)
    assert manager.check_tau_k_expiry("h1")["expired"] is False
    clock.wait(2)
    assert manager.check_tau_k_expiry("h1")["expired"] is True
    manager.escalate_hold("h1", escalated_by="test")
    assert registry.get("h1").hold_record.escalated_at == "2026-12-15T09:06:00+00:00"


def test_the_governor_reads_tau_k_on_the_deployment_clock():
    from tenir_governance.operations import HoldManager
    clock = StepClock()
    gov = governor(clock=clock, provider=Provider())
    gov.registry.register(OperationRecord(idempotency_key="h2", passage_id="p2", agent_id="agent", action_type="payment"))
    HoldManager(gov.registry).enter_hold("h2", tau_k_seconds=600, tau_k_source="test")
    record = gov.registry.get("h2")
    assert gov._tau_k_exhausted(record) is False
    clock.wait(11)
    assert gov._tau_k_exhausted(gov.registry.get("h2")) is True

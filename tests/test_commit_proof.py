"""P0.3: one business operation has one effect, and what establishes it is kept.

The provider below produces an effect at every ``execute`` and answers what the
test tells it to: ``effects`` is what really happened outside.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from tenir_governance import (
    Agent, DualKernelGovernor, DurableOperationRegistry, MembraneState, Passage, Resource,
    ScoringKernelAdapter, TransitionMembrane,
)
from tenir_governance.composition.policy import CompositionPolicy
from tenir_governance.operations.provider import DispatchResult, ProviderOutcome, ReconciliationResult
from tenir_governance.operations.registry import OperationState
from tenir_governance.sdk import DualKernelCompositionClient
from tenir_kernel.kernel import TenirKernel

GOOD = dict(pressure=.2, velocity=.2, capacity=.9, option_space=.9, authority=.9, context_fit=1.0,
            evidence_quality=1.0, irreversibility_materiality=0.0)
MET = {"reviewed": "yes"}
INVOICE = {"invoice": "F-1"}
UNKNOWN, CONFIRMED, FAILED = ProviderOutcome.UNKNOWN, ProviderOutcome.CONFIRMED, ProviderOutcome.FAILED


class Bank:
    def __init__(self, answer=UNKNOWN, later=CONFIRMED, reference=""):
        self.answer, self.later, self.reference = answer, later, reference
        self.effects, self.asked = [], []

    def execute(self, idempotency_key, action_type, amount, agent_id, metadata=None):
        self.effects.append(idempotency_key)
        return DispatchResult(outcome=self.answer, provider_reference=self.reference, raw_response={"line": 42})

    def reconcile(self, idempotency_key, provider_reference=""):
        self.asked.append(provider_reference)
        return ReconciliationResult(resolved=self.later != UNKNOWN, outcome=self.later,
                                    provider_reference="TRANSFER-777", raw_response={"statement": "Mrs X, 10 EUR"})


class Clock:
    at = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.at


def governor(bank=None, *, store=None, clock=None, **policy):
    state = MembraneState()
    state.register_resource(Resource(resource_id="budget", capacity=100.0))
    state.register_agent(Agent(agent_id="a", authority_score=.9))
    kwargs = {"clock": clock} if clock else {}
    return DualKernelGovernor(
        ScoringKernelAdapter(TenirKernel()), TransitionMembrane(state), provider=bank,
        registry=DurableOperationRegistry(store, **kwargs) if store else DurableOperationRegistry(**kwargs),
        policy=CompositionPolicy(flag_conditions=("reviewed",), hold_tau_k_seconds=900.0,
                                 hold_tau_k_source="test fixture", **policy))


def passage(key):
    return Passage(passage_id="p-" + key, idempotency_key=key, agent_id="a", action_type="pay")


def admit(gov, key, payload=INVOICE, amount=10.0, **kwargs):
    return gov.adjudicate(passage(key), **GOOD, resource_id="budget", amount=amount, payload=payload, **kwargs)


def again(gov, key, payload=INVOICE):
    return gov.resolve_hold(key, passage=passage(key), **GOOD, resource_id="budget", amount=10.0, payload=payload)


def send(gov, key, payload=INVOICE):
    return gov.dispatch_and_execute(key, metadata=payload, flag_conditions_met=MET)


def reserved(gov):
    return gov.membrane.state.resources["budget"].reserved


NAMES = pytest.mark.parametrize("name", [{}, {"operation_id": "invoice-F-1"}], ids=["same payload", "same operation_id"])


# -- One operation, one effect ----------------------------------------------

@NAMES
@pytest.mark.parametrize("later, decision, effects", [
    (CONFIRMED, None, 1), (FAILED, "FLAG", 2), (UNKNOWN, "HOLD", 1)])
def test_a_second_key_waits_for_the_unknown_outcome_of_the_first(name, later, decision, effects):
    bank = Bank(later=later)
    gov = governor(bank)
    admit(gov, "k1", **name)
    assert send(gov, "k1")["operation_state"] == "unknown"
    second = admit(gov, "k2", **name)
    assert second["composed_decision"] == "HOLD"
    (cause,) = second["hold"]["causes"]
    assert (cause["code"], cause["source"]) == ("OUTCOME_UNKNOWN", "k1") and all(cause.values())
    assert second["budget_reserved"] is False and reserved(gov) == 0.0
    assert send(gov, "k2")["dispatched"] is False
    assert bank.effects == ["k1"]
    gov.reconcile_unknown("k1")
    # Confirmed: refused when both name the operation; two unnamed identical payments are two payments.
    expected = decision or ("HARD_VETO" if name else "FLAG")
    assert again(gov, "k2")["composed_decision"] == expected
    bank.answer = CONFIRMED
    sent = send(gov, "k2")
    if expected == "FLAG":
        assert sent["dispatched"] is True
    else:
        assert sent["dispatched"] is False and len(bank.effects) == effects


@NAMES
def test_an_attempt_admitted_before_the_outcome_was_lost_is_not_sent(name):
    bank = Bank()
    gov = governor(bank)
    admit(gov, "k1", **name)
    admit(gov, "k2", **name)
    send(gov, "k1")
    refused = send(gov, "k2")
    assert refused["dispatched"] is False and bank.effects == ["k1"]
    if not name:
        assert refused["other_attempt"] == "k1" and refused["operation_state"] == "reserved"


def test_the_registry_refuses_the_claim_even_without_the_governor_s_check(monkeypatch):
    bank = Bank()
    gov = governor(bank)
    admit(gov, "k1"), admit(gov, "k2")
    send(gov, "k1")
    monkeypatch.setattr(gov, "_refuse_while_another_attempt_is_open", lambda key: None)
    assert send(gov, "k2")["dispatched"] is False
    assert bank.effects == ["k1"]


def test_named_attempts_wait_in_order_and_never_for_each_other():
    gov = governor(Bank(answer=CONFIRMED, reference="T"))
    assert admit(gov, "k1", operation_id="x")["operation_state"] == "reserved"
    second = admit(gov, "k2", operation_id="x")
    assert [c["code"] for c in second["hold"]["causes"]] == ["OPERATION_IN_PROGRESS"]
    assert send(gov, "k1")["operation_state"] == "confirmed"
    refused = admit(gov, "k3", operation_id="x")
    assert (refused["composed_decision"], refused["operation_state"]) == ("HARD_VETO", "failed")
    assert again(gov, "k2")["operation_state"] == "failed"
    assert reserved(gov) == 0.0


def test_two_held_attempts_do_not_block_each_other_for_ever():
    gov = governor(Bank(answer=CONFIRMED))
    for key in ("k1", "k2"):
        gov.adjudicate(passage(key), **{**GOOD, "authority": None}, resource_id="budget", amount=10.0,
                       payload=INVOICE, operation_id="x")
    assert again(gov, "k1")["operation_state"] == "reserved"
    assert again(gov, "k2")["operation_state"] == "hold"


@pytest.mark.parametrize("first, second", [
    ({"operation_id": "x"}, {"operation_id": "y"}),        # the caller says they differ
    ({}, {"payload": {"invoice": "F-2"}}),
    ({}, {"amount": 11.0}),
    ({"payload": None}, {"payload": None}),                # nothing to compare
])
def test_different_operations_do_not_wait(first, second):
    bank = Bank()
    gov = governor(bank)
    admit(gov, "k1", **first)
    send(gov, "k1", first.get("payload", INVOICE))
    assert admit(gov, "k2", **second)["composed_decision"] == "FLAG"
    assert send(gov, "k2", second.get("payload", INVOICE))["dispatched"] is True


def test_a_restart_does_not_forget_the_open_attempt(tmp_path):
    store, bank = str(tmp_path / "operations.json"), Bank()
    gov = governor(bank, store=store)
    admit(gov, "k1", operation_id="x")
    send(gov, "k1")
    assert admit(governor(bank, store=store), "k2", operation_id="x")["composed_decision"] == "HOLD"


def test_an_escalation_that_expired_without_effect_blocks_nobody():
    clock = Clock()
    gov = governor(Bank(), clock=clock)
    gov.adjudicate(passage("k1"), **{**GOOD, "authority": None}, resource_id="budget", amount=10.0,
                   payload=INVOICE, operation_id="x")
    gov.escalate_hold("k1", "agent")
    clock.at = clock.at + timedelta(seconds=901)
    assert gov.expire_escalated("k1")["operation_state"] == "unknown"
    assert admit(gov, "k2", operation_id="x")["composed_decision"] == "FLAG"


@NAMES
def test_eight_simultaneous_attempts_have_one_effect(name, tmp_path):
    bank = Bank()
    store = str(tmp_path / "operations.json")
    governors = [governor(bank, store=store) for _ in range(8)]
    start = Barrier(8)

    def attempt(n):
        start.wait()
        admit(governors[n], f"k{n}", **name)
        return send(governors[n], f"k{n}").get("dispatched")
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(attempt, range(8)))
    assert results.count(True) == len(bank.effects) == 1


def test_the_client_names_the_operation():
    client = DualKernelCompositionClient(policy=CompositionPolicy(
        flag_conditions=("reviewed",), hold_tau_k_seconds=900.0, hold_tau_k_source="test fixture"))
    client.register_agent(Agent(agent_id="a", authority_score=.9))
    client.adjudicate(passage("k1"), **GOOD, operation_id="x")
    assert client.adjudicate(passage("k2"), **GOOD, operation_id="x")["composed_decision"] == "HOLD"


# -- What establishes the effect ----------------------------------------------

def test_a_confirmed_effect_keeps_the_provider_s_answer(tmp_path):
    store = tmp_path / "operations.json"
    gov = governor(Bank(answer=CONFIRMED, reference="TRANSFER-1"), store=str(store))
    admit(gov, "k1")
    assert send(gov, "k1")["operation_state"] == "confirmed"
    evidence = governor(store=str(store)).resume_existing("k1")["effect_evidence"]
    assert evidence["provider_reference"] == "TRANSFER-1"
    assert (evidence["channel"], evidence["verification"]) == ("PROVIDER_RESPONSE", "OBSERVED_BY_RUNTIME")
    assert len(evidence["response_sha256"]) == 64


def test_a_reconciled_effect_keeps_the_reference_not_the_raw_answer(tmp_path):
    store, bank = tmp_path / "operations.json", Bank(reference="PENDING-5")
    gov = governor(bank, store=str(store))
    admit(gov, "k1")
    send(gov, "k1")
    assert gov.registry.get("k1").provider_reference == "PENDING-5"
    restarted = governor(bank, store=str(store))
    assert restarted.reconcile_unknown("k1")["reconciled"] is True
    assert bank.asked == ["PENDING-5"]
    evidence = governor(store=str(store)).registry.get("k1").effect_evidence
    assert (evidence["provider_reference"], evidence["channel"]) == ("TRANSFER-777", "PROVIDER_RECONCILIATION")
    assert "Mrs X" not in store.read_text(encoding="utf-8")


@pytest.mark.parametrize("given", [{}, {"provider_reference": "T-1"}, {"source": "me"},
                                   {"provider_reference": " ", "source": "me"}])
def test_confirm_without_evidence_confirms_nothing(given):
    gov = governor()
    admit(gov, "k1")
    assert gov.dispatch("k1", payload=INVOICE, flag_conditions_met=MET)["dispatched"] is True
    assert gov.confirm("k1", **given) is False
    record = gov.registry.get("k1")
    assert record.state == OperationState.UNKNOWN and record.effect_evidence is None
    assert "CONFIRMATION_REFUSED" in gov.ledger.entries[-1].rationale
    assert gov.confirm("k1", provider_reference="T-1", source="bank statement read by the operator") is True
    evidence = gov.registry.get("k1").effect_evidence
    assert (evidence["verification"], evidence["channel"]) == ("DECLARED", "CALLER")


def test_confirm_without_evidence_leaves_an_unsent_operation_alone():
    gov = governor()
    admit(gov, "k1")
    assert gov.confirm("k1") is False
    assert gov.registry.get("k1").state == OperationState.RESERVED


def test_a_reference_that_cannot_be_written_does_not_lose_the_outcome(monkeypatch):
    gov = governor(Bank(answer=CONFIRMED, reference="TRANSFER-1"))

    def broken(*_):
        raise OSError("disk full")
    monkeypatch.setattr(gov.registry, "record_provider_reference", broken)
    admit(gov, "k1")
    assert send(gov, "k1")["operation_state"] == "confirmed"
    assert "REFERENCE_NOT_KEPT" in [e.decision for e in gov.ledger.entries]


# -- An admission can expire ----------------------------------------------------

@pytest.mark.parametrize("revalidate", [True, False])
@pytest.mark.parametrize("seconds, sent", [(59, True), (60, False), (3600, False)])
def test_an_expired_admission_sends_nothing(seconds, sent, revalidate, tmp_path):
    clock, bank, store = Clock(), Bank(answer=CONFIRMED), str(tmp_path / "operations.json")
    policy = dict(admission_validity_seconds=60, revalidate_mandate_at_dispatch=revalidate)
    admit(governor(bank, clock=clock, store=store, **policy), "k1")
    clock.at = clock.at + timedelta(seconds=seconds)
    gov = governor(bank, clock=clock, store=store, **policy)
    gov.membrane.state.resources["budget"].reserve(10.0)  # in-memory budget, restored by the deployment
    assert send(gov, "k1")["dispatched"] is sent
    assert bank.effects == (["k1"] if sent else [])
    if not sent:
        assert gov.registry.get("k1").state == OperationState.FAILED
        assert reserved(gov) == 0.0


def test_the_registry_alone_refuses_an_expired_admission():
    clock = Clock()
    gov = governor(clock=clock, admission_validity_seconds=60)
    admit(gov, "k1")
    clock.at = clock.at + timedelta(seconds=60)
    assert gov.registry.transition_to("k1", OperationState.DISPATCHING) == (False, OperationState.RESERVED)


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), True, "60"])
def test_a_validity_that_is_not_a_duration_is_refused(value):
    with pytest.raises(ValueError):
        CompositionPolicy(admission_validity_seconds=value).validate()


def test_evidence_is_only_written_with_a_confirmation():
    gov = governor()
    admit(gov, "k1")
    with pytest.raises(ValueError):
        gov.registry.transition_to("k1", OperationState.DISPATCHING, effect_evidence={"x": 1})


def test_an_identical_operation_is_not_sent_while_the_first_is_being_sent():
    gov = governor()  # no provider: the first one stays DISPATCHING
    admit(gov, "k1"), admit(gov, "k2")
    assert gov.dispatch("k1", payload=INVOICE, flag_conditions_met=MET)["dispatched"] is True
    refused = gov.dispatch("k2", payload=INVOICE, flag_conditions_met=MET)
    assert refused["dispatched"] is False and refused["other_attempt"] == "k1"
    gov.confirm("k1", provider_reference="T-1", source="operator")
    assert gov.dispatch("k2", payload=INVOICE)["dispatched"] is True


def test_the_refusal_comes_before_any_authorization_is_consumed(monkeypatch):
    gov = governor(Bank())
    admit(gov, "k1"), admit(gov, "k2")
    send(gov, "k1")
    monkeypatch.setattr(gov, "_run_control_gate", lambda *_: pytest.fail("too late"))
    assert send(gov, "k2")["other_attempt"] == "k1"


def test_a_yes_used_up_by_a_lost_race_is_asked_for_again(tmp_path, monkeypatch):
    """Another worker sends the same operation while the verifier consumes the yes."""
    from test_gate_guardrails import BAD, asks, held, yes
    d, request = held(tmp_path)
    d.answer("k", yes(request, d.clock.now))
    assert d.admit("k2", BAD)["operation_state"] == "reserved"
    engage = d.verifier.engage

    def slow(receipt, at):
        assert d.gov.registry.transition_to("k2", OperationState.DISPATCHING)[0]
        return engage(receipt, at)
    monkeypatch.setattr(d.verifier, "engage", slow)
    refused = d.send("k", BAD)
    assert (refused["dispatched"], refused["other_attempt"], d.provider.executed) == (False, "k2", [])
    assert "used up APP-1" in refused["reason"] and asks(refused, request)

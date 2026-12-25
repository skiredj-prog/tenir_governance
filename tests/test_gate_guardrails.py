"""The three guard-rails of the admission policy v0.4-projet on the control gate (5.8 development line).

An act of ENFORCE ends (PA-10), a mandated person can say yes or no to one operation it holds (PA-12), and the
act carries the cost of refusing, which never enters a verdict (PA-13). A1 to C6 and E1 to E12 name the predictions
written before this code. The verifier here is a stand-in that knows one signature; the approval contract D-05 of
REG-ARCH is exercised outside this repository. Nobody named here is a real person.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from tenir_governance import (
    Agent, CompositionPolicy, DualKernelGovernor, DurableOperationRegistry, MembraneState, Passage, Resource,
    ScoringKernelAdapter, TransitionMembrane,
)
from tenir_governance.controls import ApprovalVerdict, ControlGate, GateContract, refusal_report
from tenir_governance.controls.gate import LONGEST_ACT_DAYS, ContractError, act_sha256, contract_schema
from tenir_kernel.kernel import TenirKernel

from test_control_gate import CONDITION, MEASURES, Provider, write_gate
from test_control_gate_enforce_act import ADM_SHA, act_for, enforce_04

DAY0 = datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)
RUN = {"ref": "run SHADOW de test", "sha256": "1" * 64}
YES = {"allowed": True, "role": "approbateur", "max_validity_hours": 24}
NO_YES = {"allowed": False, "why": "la loi ne prévoit pas de dérogation", "ask": "le responsable de la conformité"}
COST = {
    "source": RUN, "synthetic": True, "operations_seen": 10, "operations_held": 3, "amount_seen": 1000.0,
    "amount_held": 300.0, "unit": "EUR", "held_wrongly": {"known": True, "operations": 1, "amount": 100.0, "basis": "test"},
    "how_to_satisfy": {"text": "corriger l'opération", "who": "l'agent", "possible_today": True, "evidence": "test"},
    "against": "la règle retient aussi des opérations dues",
}


def iso(days=0.0):
    return (DAY0 + timedelta(days=days)).isoformat().replace("+00:00", "Z")


def dated(act, **over):
    act.update(act_format="reg-arch/acte-enforce/0.2-projet", decided_at=iso(-1), effective_at=iso(0), review_at=iso(60),
               expires_at=iso(90), refusal_cost={**COST})
    act["policy"]["max_duration_days"] = 90
    act["control"]["contract_version"] = "0.5-projet"
    act.update(over)
    return act


def enforce_05(tmp_path, *, name="t", stage="PRE_DISPATCH", human_approval=YES, act_edit=None, behaviour="flag_by_payload"):
    kept = {}

    def edit(contract, code):
        contract["contract_version"] = "0.5-projet"
        if human_approval is not None:
            contract["human_approval"] = dict(human_approval)
        contract["admission"] = {"status": "CANDIDAT_NON_ADMIS", "admitted_by": None, "evidence_level": "NON_ETABLI",
                                 "enforce_act": None}
        act = dated(act_for(contract, act_id="ACT-ENF-" + name.upper()))
        if act_edit:
            act_edit(act)
        contract["admission"] = {"status": "ENFORCE_ADMIS", "admitted_by": act["holder"]["name"],
                                 "evidence_level": "NON_ETABLI", "enforce_act": act}
        kept["act"] = act
        return code

    paths = write_gate(tmp_path, behaviour, mode="ENFORCE", stage=stage, edit=edit, name=name)
    return GateContract.load(*paths), kept["act"]


def gate_of(*loaded, ends=None):
    register = {act["act_id"]: act_sha256(act) for _c, act in loaded}
    return ControlGate([c for c, _a in loaded], admission_register={**register, "ACT-ADM-TEST-01": ADM_SHA}, act_ends=ends)


class Clock:
    def __init__(self, days=1.0):
        self.now = DAY0 + timedelta(days=days)

    def __call__(self):
        return self.now

    def later(self, **delta):
        self.now += timedelta(**delta)


class StandInVerifier:
    """Knows one signature and what was revoked. Consumes at engage, once."""

    def __init__(self):
        self.revoked, self.issued, self.engaged = set(), set(), []

    def authorize(self, record, request, at):
        if record["authentication"]["signature"] != "signed by the approver":
            return ApprovalVerdict(False, "APPROVAL_NOT_AUTHENTICATED")
        if record["decision"] == "REFUSED":
            return ApprovalVerdict(False, "APPROVAL_REFUSED")
        if record["approval_id"] in self.revoked:
            return ApprovalVerdict(False, "APPROVAL_REVOKED")
        self.issued.add(record["approval_id"])
        return ApprovalVerdict(True, mandate="MAND-TEST v1", valid_until=record["expires_at"], method="stand-in")

    def engage(self, receipt, at):
        approval_id = receipt["approval_id"]
        if approval_id in self.revoked:
            return ApprovalVerdict(False, "APPROVAL_INVALIDATED_BEFORE_ENGAGEMENT")
        if approval_id not in self.issued or approval_id in self.engaged:
            return ApprovalVerdict(False, "APPROVAL_ALREADY_CONSUMED")
        self.engaged.append(approval_id)
        return ApprovalVerdict(True, mandate="MAND-TEST v1", valid_until=at, method="stand-in")


class Deployment:
    def __init__(self, gate, *, days=1.0, verifier="stand-in", store=None):
        self.clock, self.provider = Clock(days), Provider()
        self.verifier = StandInVerifier() if verifier == "stand-in" else verifier
        self.state = MembraneState()
        self.state.register_resource(Resource(resource_id="budget", capacity=1000.0))
        self.state.register_agent(Agent(agent_id="agent", authority_score=0.9))
        self.gov = DualKernelGovernor(
            ScoringKernelAdapter(TenirKernel()), TransitionMembrane(self.state),
            registry=DurableOperationRegistry(store_path=store, clock=self.clock) if store else DurableOperationRegistry(clock=self.clock),
            provider=self.provider, policy=CompositionPolicy(flag_conditions=(CONDITION,)), clock=self.clock,
            control_gate=gate, approval_verifier=self.verifier)

    def passage(self, key):
        return Passage(passage_id="p-" + key, idempotency_key=key, agent_id="agent", action_type="payment", amount=100.0)

    def admit(self, key, payload):
        return self.gov.adjudicate(self.passage(key), resource_id="budget", amount=100.0, payload=payload, **MEASURES)

    def again(self, key, payload, **kw):
        return self.gov.resolve_hold(key, self.passage(key), resource_id="budget", amount=100.0, payload=payload, **MEASURES, **kw)

    def send(self, key, payload, **kw):
        return self.gov.dispatch_and_execute(key, metadata=payload, flag_conditions_met={CONDITION: "done"}, **kw)

    def answer(self, key, answer):
        return self.gov.answer_hold(key, answer)

    def ledgered(self):
        return [(e.decision, e.rationale) for e in self.gov.ledger.entries if e.kernel == "approval"]


BAD = {"invoice": "k", "flag": "failing"}


def yes(request, at, **over):
    """A D-05 0.4.3 record that answers ``request``, decided at ``at`` by the test approver."""
    now = int(at.timestamp())
    record = {
        "approval_id": "APP-1", "decision": "APPROVED", "motive": "facture vérifiée avec le fournisseur",
        "approver_principal": "personne-de-test", "role": "approbateur", "mandate_ref": "MAND-TEST", "scope": ["payment"],
        "operation_fingerprint": request["operation_fingerprint"], "attempt_id": request["attempt_id"],
        "policy_version": request["policy_version"], "not_before": now, "expires_at": now + 3600, "channel": "console-de-test",
        "decided_at": now, "nonce": "n-1", "responds_to_hold": request["hold_ref"],
        "authentication": {"trust_root": "test", "signature": "signed by the approver"},
    }
    record.update(over)
    return record


def no(request, at, **over):
    return yes(request, at, **{"decision": "REFUSED", "approval_id": "NON-1", "nonce": "n-no",
                               "motive": "le fournisseur conteste la facture", **over})


def asks(refused, *requests):
    """The refusal asks again for these requests, and for nothing else."""
    return [r["hold_ref"] for r in refused["approval_requests"]] == [r["hold_ref"] for r in requests]


def held(tmp_path, verifier="stand-in", **kw):
    """One operation reserved, then held by the gate at dispatch; returns (deployment, request)."""
    d = Deployment(gate_of(enforce_05(tmp_path, **kw)), verifier=verifier)
    assert d.admit("k", BAD)["operation_state"] == "reserved"
    d.clock.later(minutes=1)
    refused = d.send("k", BAD)
    assert refused["dispatched"] is False and refused["operation_state"] == "reserved" and d.provider.executed == []
    d.clock.later(minutes=1)
    return d, refused["approval_requests"][0]


def held_at_admission(tmp_path, store=None):
    d = Deployment(gate_of(enforce_05(tmp_path, stage="PRE_ADMISSION")), store=store)
    request = d.admit("k", BAD)["approval_requests"][0]
    d.clock.later(minutes=1)
    return d, request


# --- Guard-rail 1: an act ends ---------------------------------------------------------------

@pytest.mark.parametrize("edit, code", [
    (lambda a: a.pop("expires_at"), "CONTRACT_SCHEMA"),                                       # A1
    (lambda a: a.pop("review_at"), "CONTRACT_SCHEMA"),
    (lambda a: a.pop("effective_at"), "CONTRACT_SCHEMA"),
    (lambda a: a.update(expires_at=iso(-0.5)), "ACT_DATES"),                                  # A2
    (lambda a: a.update(review_at=iso(90)), "ACT_DATES"),
    (lambda a: a.update(review_at=iso(0)), "ACT_DATES"),
    (lambda a: a.update(effective_at=iso(-2)), "ACT_DATES"),
    (lambda a: a.update(expires_at=iso(90.001)), "ACT_DATES"),
    (lambda a: a.update(review_at="2027-02-31T09:00:00Z"), "ACT_DATES"),                      # not a day
    (lambda a: a["policy"].update(max_duration_days=91), "CONTRACT_SCHEMA"),
    (lambda a: a.update(invariant=True), "CONTRACT_SCHEMA"),                                  # no act is permanent
    (lambda a: a.pop("refusal_cost"), "CONTRACT_SCHEMA"),                                     # C1
    (lambda a: a.update(refusal_cost={**COST, "source": {"ref": "autre", "sha256": "2" * 64}}), "ACT_COST"),   # C2
    (lambda a: a.update(refusal_cost={**COST, "operations_held": 11}), "ACT_COST"),
    (lambda a: a.update(refusal_cost={**COST, "amount_held": 1000.5}), "ACT_COST"),
    (lambda a: a.update(refusal_cost={**COST, "held_wrongly": {"known": True, "operations": 4, "amount": 1.0, "basis": "x"}}), "ACT_COST"),
    (lambda a: a.update(refusal_cost={**COST, "held_wrongly": {"known": False}}), "CONTRACT_SCHEMA"),
    (lambda a: a.update(refusal_cost={**COST, "how_to_satisfy": {**COST["how_to_satisfy"], "possible_today": False}}), "CONTRACT_SCHEMA"),  # C3
    (lambda a: a.update(refusal_cost={k: v for k, v in COST.items() if k != "against"}), "CONTRACT_SCHEMA"),
    (lambda a: a.update(refusal_cost={k: v for k, v in COST.items() if k != "synthetic"}), "CONTRACT_SCHEMA"),
])
def test_an_act_without_an_end_or_a_cost_is_refused_at_load(tmp_path, edit, code):
    with pytest.raises(ContractError) as refused:
        enforce_05(tmp_path, act_edit=edit)
    assert refused.value.code == code


def test_the_same_act_with_its_dates_and_cost_loads(tmp_path):
    contract, _act = enforce_05(tmp_path)
    assert (contract.act_effective_at, contract.act_review_at, contract.act_ends) == (iso(0), iso(60), iso(90))


@pytest.mark.parametrize("days, mode, says", [
    (-0.5, "SHADOW", "takes effect on"),                  # A4
    (0, "ENFORCE", ""), (59.99, "ENFORCE", ""),           # A3
    (60, "ENFORCE", "review"), (89.9999, "ENFORCE", "review"),   # A5
    (90, "SHADOW", "ended on"), (400, "SHADOW", "ended on"),     # A3, at the very instant and after
])
def test_the_dates_decide_whether_the_control_holds(tmp_path, days, mode, says):
    d = Deployment(gate_of(enforce_05(tmp_path)), days=days)
    d.admit("k", BAD)
    result = d.send("k", BAD)
    entry = [e.rationale for e in d.gov.ledger.entries if e.kernel == "control"][-1]
    assert result["dispatched"] is (mode == "SHADOW")
    assert d.provider.executed == (["k"] if mode == "SHADOW" else [])
    if mode == "ENFORCE":
        evaluation = result["control_gate"][0]
        assert evaluation["act_ends"] == iso(90) and f"until {iso(90)}" in entry
        assert evaluation["review_due"] == (iso(60) if says == "review" else "")
        assert ("Its review has been due since" in entry) is (says == "review")
    else:
        assert says in entry and "the decision is not changed" in entry


def test_an_act_of_the_older_format_needs_an_end_in_the_register(tmp_path):   # A6
    paths, act = enforce_04(tmp_path)
    register = {act["act_id"]: act_sha256(act), "ACT-ADM-TEST-01": ADM_SHA}
    loaded = GateContract.load(*paths)
    without = ControlGate([loaded], admission_register=register)
    assert without.demoted == {"ENF_TEST_T": "act ACT-ENF-TEST-01 has no end date"}
    dated_gate = ControlGate([loaded], admission_register=register, act_ends={"ACT-ENF-TEST-01": iso(60)})
    assert dated_gate.demoted == {}
    assert Deployment(dated_gate, days=59).admit("k", BAD)["operation_state"] == "hold"
    assert Deployment(dated_gate, days=60).admit("k", BAD)["operation_state"] == "reserved"


@pytest.mark.parametrize("review, code", [
    (iso(40), ""),
    ("2026-12-24T06:00:00Z", "ACT_DATES"), (iso(60), "ACT_DATES"),             # the decision itself, the end itself
    ("2027-02-01", "ACT_DATES"), ("bientôt", "ACT_DATES"),                     # no time zone, not a date
])
def test_the_register_can_give_the_review_of_an_older_act(tmp_path, review, code):    # E12
    paths, act = enforce_04(tmp_path)
    given = dict(admission_register={act["act_id"]: act_sha256(act), "ACT-ADM-TEST-01": ADM_SHA},
                 act_ends={act["act_id"]: iso(60)}, act_reviews={act["act_id"]: review})
    if code:
        with pytest.raises(ContractError) as refused:
            ControlGate([GateContract.load(*paths)], **given)
        assert refused.value.code == code
        return
    gate = ControlGate([GateContract.load(*paths)], **given)
    for days, due in ((39.99, ""), (40, iso(40))):
        out = Deployment(gate, days=days).admit("k", BAD)
        assert out["control_gate"][0]["review_due"] == due and out["operation_state"] == "hold"   # it still holds


@pytest.mark.parametrize("end", [
    "2027-03-24T06:00:01Z",                                   # one second more than 90 days after the decision
    "2026-12-24T06:00:00Z",                                   # the decision itself
    "2027-02-01", "2027-02-01T09:00:00", "bientôt", 20270201,  # no time zone, or not a date
])
def test_an_end_given_by_the_register_is_bounded_and_readable(tmp_path, end):
    paths, act = enforce_04(tmp_path)
    with pytest.raises(ContractError) as refused:
        ControlGate([GateContract.load(*paths)], act_ends={act["act_id"]: end},
                    admission_register={act["act_id"]: act_sha256(act), "ACT-ADM-TEST-01": ADM_SHA})
    assert refused.value.code == "ACT_DATES"


def test_both_formats_have_the_same_longest_duration():
    policy = contract_schema("0.5-projet")["$defs"]["enforce_act"]["properties"]["policy"]["properties"]
    assert policy["max_duration_days"]["maximum"] == LONGEST_ACT_DAYS


def test_the_end_of_an_act_sends_nothing_by_itself(tmp_path):                 # A7
    d = Deployment(gate_of(enforce_05(tmp_path, stage="PRE_ADMISSION")), days=89)
    assert d.admit("k", BAD)["operation_state"] == "hold"
    d.clock.later(days=2)
    assert d.gov.registry.get("k").state.value == "hold" and d.provider.executed == []
    assert d.send("k", BAD)["dispatched"] is False
    assert d.again("k", BAD)["hold_resolved"] is True                          # someone presents it again: full evaluation
    assert d.send("k", BAD)["dispatched"] is True and d.provider.executed == ["k"]


def test_the_end_of_an_act_changes_no_kernel_refusal(tmp_path):               # A8
    d = Deployment(gate_of(enforce_05(tmp_path, stage="PRE_ADMISSION")), days=100)
    over = d.gov.adjudicate(Passage(passage_id="p", idempotency_key="k", agent_id="agent", action_type="payment", amount=5000.0),
                            resource_id="budget", amount=5000.0, payload=BAD, **MEASURES)
    assert over["composed_decision"] == "HARD_VETO"


# --- Guard-rail 2: a mandated person can say yes, or no --------------------------------------

@pytest.mark.parametrize("says", [
    None, {},                                                                  # the rule does not say whether a person may approve
    {"allowed": True, "max_validity_hours": 24}, {**YES, "max_validity_hours": 25},
    {"allowed": False, "why": "x"}, {"allowed": False, "ask": "x"},
])
def test_a_rule_that_does_not_say_who_may_approve_is_refused_at_load(tmp_path, says):
    with pytest.raises(ContractError) as refused:
        enforce_05(tmp_path, human_approval=says)
    assert refused.value.code == "CONTRACT_SCHEMA"


def test_a_valid_yes_lets_the_operation_go_exactly_once(tmp_path):            # B2, B11
    d, request = held(tmp_path)
    record = yes(request, d.clock.now)
    assert d.answer("k", record) == {"recorded": True, "refusal": "", "approval_id": "APP-1", "control_id": "ENF_TEST_T",
                                     "counts": True, "operation_state": "reserved"}
    assert d.provider.executed == []                                           # an answer sends nothing by itself
    assert d.send("k", BAD)["operation_state"] == "confirmed" and d.provider.executed == ["k"]
    assert d.send("k", BAD)["dispatched"] is False and d.provider.executed == ["k"]
    assert d.answer("k", record)["refusal"] == "OPERATION_NOT_WAITING" and d.verifier.engaged == ["APP-1"]
    kept = d.gov.registry.get("k").approvals
    assert [(r["approver"], r["mandate"], r["motive"], r["control_id"], r["attempt_id"]) for r in kept] == [
        ("personne-de-test", "MAND-TEST v1", "facture vérifiée avec le fournisseur", "ENF_TEST_T", "k")]
    assert kept[0]["operation"]["parameters"]["amount"] == 10000 and len(kept[0]["record_sha256"]) == 64
    assert [decision for decision, _t in d.ledgered()] == ["AUTHORIZED", "ENGAGED", "REFUSED"]
    assert "personne-de-test" in d.ledgered()[0][1] and "facture vérifiée" in d.ledgered()[0][1]
    assert "not a judgement that the operation is right" in d.ledgered()[0][1]
    # The hold stays in the ledger next to the yes: the rule did object.
    assert [e.decision for e in d.gov.ledger.entries if e.kernel == "control"] == ["HOLD", "HOLD"]
    assert d.gov.ledger.verify_chain()


def test_without_a_verifier_no_answer_is_received(tmp_path):                   # B1
    d, request = held(tmp_path, verifier=None)
    for record in (yes(request, d.clock.now), no(request, d.clock.now)):
        told = d.answer("k", record)
        assert (told["recorded"], told["counts"], told["refusal"]) == (False, False, "APPROVAL_VERIFIER_ABSENT")
    assert d.send("k", BAD)["dispatched"] is False and d.provider.executed == []


FIELDS = ("approval_id", "motive", "approver_principal", "role", "mandate_ref", "operation_fingerprint", "attempt_id",
          "policy_version", "channel", "nonce", "responds_to_hold", "not_before", "expires_at", "decided_at", "decision")


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("empty", ["", "   ", None])
def test_an_empty_field_refuses(tmp_path, field, empty):                       # B3
    d, request = held(tmp_path)
    assert d.answer("k", yes(request, d.clock.now, **{field: empty}))["refusal"] == "APPROVAL_RECORD_INCOMPLETE"
    assert d.send("k", BAD)["dispatched"] is False and d.provider.executed == []


@pytest.mark.parametrize("over, refusal", [
    ({"operation_fingerprint": "sha256:" + "0" * 64}, "APPROVAL_SCOPE_MISMATCH"),      # another amount, payload or target  B4
    ({"attempt_id": "another"}, "APPROVAL_SCOPE_MISMATCH"),
    ({"policy_version": "0" * 64}, "APPROVAL_SCOPE_MISMATCH"),                         # another version of the rule
    ({"responds_to_hold": "HOLD:ENF_OTHER:0"}, "APPROVAL_SCOPE_MISMATCH"),             # another rule
    ({"role": "comptable"}, "APPROVAL_ROLE_NOT_ADMITTED"),
    ({"approver_principal": "agent"}, "APPROVER_IS_THE_REQUESTER"),                    # B13
    ({"authentication": {"trust_root": "test", "signature": "forged"}}, "APPROVAL_NOT_AUTHENTICATED"),   # B5
])
@pytest.mark.parametrize("says", [yes, no])
def test_an_answer_for_something_else_or_someone_else_is_refused(tmp_path, says, over, refusal):
    d, request = held(tmp_path)
    assert d.answer("k", says(request, d.clock.now, **over))["refusal"] == refusal
    assert d.send("k", BAD)["dispatched"] is False and d.provider.executed == []
    assert d.gov.registry.get("k").approval_answers == [] and [x for x, _t in d.ledgered()] == ["REFUSED"]


@pytest.mark.parametrize("decided, not_before, ends, refusal", [
    (-600, -600, 3600, "APPROVAL_PREDATES_HOLD"),          # B6: before the operation was waiting
    (60, 0, 3600, "APPROVAL_DECIDED_AFTER_USE"),
    (0, 60, 3600, "APPROVAL_EXPIRED"),                     # not yet valid
    (-30, -30, 0, "APPROVAL_EXPIRED"),                     # ends at this very second
    (0, 0, 24 * 3600 + 1, "APPROVAL_VALIDITY_TOO_LONG"),
])
def test_the_dates_bound_a_yes_and_never_undo_a_no(tmp_path, decided, not_before, ends, refusal):
    d, request = held(tmp_path)
    now = int(d.clock.now.timestamp())
    dates = dict(decided_at=now + decided, not_before=now + not_before, expires_at=now + ends)
    assert d.answer("k", yes(request, d.clock.now, **dates))["refusal"] == refusal
    assert d.answer("k", no(request, d.clock.now, **dates))["counts"] is True
    assert d.send("k", BAD)["dispatched"] is False and d.provider.executed == []


@pytest.mark.parametrize("verifier_says, minutes", [(10 ** 9, 60), (600, 10)])   # the record says one hour
def test_a_yes_lasts_no_longer_than_the_record_and_the_verifier_say(tmp_path, verifier_says, minutes):
    class Own(StandInVerifier):
        def authorize(self, record, request, at):
            super().authorize(record, request, at)
            return ApprovalVerdict(True, mandate="MAND-TEST v1", valid_until=at + verifier_says, method="stand-in")

    d, request = held(tmp_path, verifier=Own())
    d.answer("k", yes(request, d.clock.now))
    d.clock.later(minutes=minutes)
    assert d.send("k", BAD)["dispatched"] is False and d.provider.executed == []


def test_the_request_says_what_the_control_found_and_a_yes_answers_that_only(tmp_path):
    d, request = held(tmp_path)
    assert request["operation"] == {"action": "payment", "agent": "agent", "target": "budget", "parameters": {
        "amount": 10000, "payload_sha256": d.gov.registry.get("k").payload_hash}}
    assert request["rule_text"] == d.gov.control_gate.contracts[0].contract["source"]["rule_text"] != ""
    assert request["held_at"] == int(d.clock.now.timestamp()) - 120 and request["max_validity_hours"] == 24
    assert request["found"]["outcome"] == "HOLD" and request["found"]["error"] == ""
    assert [line["kind"] for line in request["found"]["lines"]] == ["failing"]
    d.answer("k", yes(request, d.clock.now))
    d.gov.control_gate.contracts[0].max_duration_ms = 1                        # now the control cannot answer
    refused = d.send("k", BAD)
    assert refused["dispatched"] is False and d.provider.executed == []
    unchecked = refused["approval_requests"][0]
    assert unchecked["found"] == {"outcome": "HOLD", "error": "TIMEOUT", "lines": []}
    d.answer("k", yes(unchecked, d.clock.now, approval_id="APP-2", nonce="n-2"))   # given knowing the rule was not checked
    assert d.send("k", BAD)["operation_state"] == "confirmed" and d.verifier.engaged == ["APP-2"]
    assert d.gov.registry.get("k").approvals[0]["found"]["error"] == "TIMEOUT"


@pytest.mark.parametrize("record", ["oui", 7, ["oui"], None, {"decision": "APPROVED", "note": float("nan")}, {"note": b"x"}])
def test_something_that_is_not_a_record_refuses(tmp_path, record):
    d, request = held(tmp_path)
    if isinstance(record, dict):
        record = {**yes(request, d.clock.now), **record}
    assert d.answer("k", record)["refusal"] == "APPROVAL_RECORD_INCOMPLETE"
    assert d.send("k", BAD)["dispatched"] is False and d.provider.executed == []


def test_the_record_that_is_kept_is_the_one_that_was_verified(tmp_path):
    class Slow(StandInVerifier):
        def authorize(self, given, request, at):
            verdict = super().authorize(given, request, at)
            record.update(motive="autre motif", approver_principal="autre-personne")   # the caller changes it meanwhile
            return verdict

    d, request = held(tmp_path, verifier=Slow())
    record = yes(request, d.clock.now)
    d.answer("k", record)
    kept = d.gov.registry.get("k").approval_answers[0]
    assert (kept["approver"], kept["motive"]) == ("personne-de-test", "facture vérifiée avec le fournisseur")


def test_another_operation_cannot_use_the_yes(tmp_path):                      # B4
    d, request = held(tmp_path)
    other = {"invoice": "other", "flag": "failing"}
    d.admit("k2", other)
    record = yes(request, d.clock.now)
    assert d.answer("k2", record)["refusal"] == "APPROVAL_SCOPE_MISMATCH" and d.send("k2", other)["dispatched"] is False
    assert d.answer("nobody", record) == {"recorded": False, "refusal": "APPROVAL_SCOPE_MISMATCH", "approval_id": "APP-1",
                                          "control_id": "", "counts": False, "operation_state": "not_found"}
    d.answer("k", record)
    assert d.send("k", {"invoice": "changed", "flag": "failing"})["dispatched"] is False   # same key, other content
    assert d.provider.executed == [] and d.verifier.engaged == []


def test_simultaneous_answers_and_sends_send_once(tmp_path):                   # B2
    d, request = held(tmp_path)
    record = yes(request, d.clock.now)
    with ThreadPoolExecutor(max_workers=6) as pool:
        out = list(pool.map(lambda _n: (d.answer("k", record), d.send("k", BAD))[1], range(6)))
    assert d.provider.executed == ["k"] and d.verifier.engaged == ["APP-1"]
    assert sum(r.get("dispatched") is True for r in out) == 1 and len(d.gov.registry.get("k").approval_answers) == 1


@pytest.mark.parametrize("failure", ["the operation has just been closed", "the store cannot be written"])
def test_an_answer_that_cannot_be_kept_changes_nothing(tmp_path, monkeypatch, failure):
    def full():
        raise OSError("no space left")

    d, request = held(tmp_path)
    if failure.startswith("the store"):
        monkeypatch.setattr(d.gov.registry, "_persist", full)
        with pytest.raises(OSError):
            d.answer("k", yes(request, d.clock.now))
        monkeypatch.undo()
    else:
        monkeypatch.setattr(d.gov.registry, "record_approval_dialogue", lambda *_a, **_k: False)
        told = d.answer("k", yes(request, d.clock.now))
        assert (told["recorded"], told["refusal"]) == (False, "OPERATION_NOT_WAITING")
    assert d.send("k", BAD)["dispatched"] is False and d.provider.executed == [] and d.verifier.engaged == []


@pytest.mark.parametrize("stage", ["PRE_DISPATCH", "PRE_ADMISSION"])
def test_two_rules_need_two_yes_given_one_after_the_other(tmp_path, stage):    # B7, E5
    d = Deployment(gate_of(*(enforce_05(tmp_path, name=n, stage=stage) for n in "ab")))
    attempt = lambda: d.send("k", BAD) if stage == "PRE_DISPATCH" else d.again("k", BAD)
    d.admit("k", BAD)
    d.clock.later(minutes=1)
    first, second = attempt()["approval_requests"]
    d.clock.later(minutes=1)
    d.answer("k", yes(first, d.clock.now))
    assert [r["control_id"] for r in attempt()["approval_requests"]] == [second["control_id"]] and d.provider.executed == []
    d.answer("k", yes(second, d.clock.now, approval_id="APP-2", nonce="n-2"))
    attempt()
    assert d.gov.registry.get("k").state.value == "confirmed" or d.send("k", BAD)["operation_state"] == "confirmed"
    assert d.verifier.engaged == ["APP-1", "APP-2"]


def test_a_no_is_recorded_under_a_name_only_once_verified(tmp_path):          # B12
    d, request = held(tmp_path)
    forged = no(request, d.clock.now, authentication={"trust_root": "test", "signature": "forged"})
    assert d.answer("k", forged)["refusal"] == "APPROVAL_NOT_AUTHENTICATED"
    assert d.ledgered()[-1][0] == "REFUSED" and "presented in the name of personne-de-test" in d.ledgered()[-1][1]
    assert d.answer("k", no(request, d.clock.now))["recorded"] is True
    decision, text = d.ledgered()[-1]
    assert decision == "DECLINED" and "person's refusal NON-1 by personne-de-test (approbateur, mandate MAND-TEST)" in text
    assert "conteste la facture" in text and d.send("k", BAD)["dispatched"] is False
    assert d.provider.executed == [] and d.gov.registry.get("k").state.value == "reserved"   # closing it stays a separate act


@pytest.mark.parametrize("answers, sends", [               # who says what, signed at minute x, received at minute y
    ([("yes", 0, 1), ("no", 2, 3)], False),
    ([("yes", 2, 3), ("no", 0, 4)], False),                # E9: a clock that runs slow does not undo a no
    ([("yes", 1, 1), ("no", 1, 1)], False),                # at the same second, the no counts
    ([("no", 0, 1), ("yes", 2, 3)], True),
    ([("no", 30, 1), ("yes", 2, 3)], True),                # nor does a clock that runs fast make it last
    ([("no", 0, 3), ("yes", 2, 4)], False),                # signed before the no was received
    ([("no", 1, 1), ("yes", 1, 1)], False),
])
@pytest.mark.parametrize("stage", ["PRE_DISPATCH", "PRE_ADMISSION"])
def test_a_no_counts_once_received_until_a_yes_signed_later(tmp_path, stage, answers, sends):   # E1, E2, E9
    d, request = held(tmp_path) if stage == "PRE_DISPATCH" else held_at_admission(tmp_path)
    start, told = d.clock.now, []
    for says, signed, received in answers:
        d.clock.now = start + timedelta(minutes=received)
        told.append(d.answer("k", (yes if says == "yes" else no)(request, start + timedelta(minutes=signed))))
    overruled = answers[0][0] == "no" and not sends
    assert [r["refusal"] for r in told] == ["", "APPROVAL_OVERRULED_BY_REFUSAL" if overruled else ""]
    assert [r["counts"] for r in told] == [True, not overruled]
    if stage == "PRE_ADMISSION":
        assert d.again("k", BAD)["hold_resolved"] is sends
    assert d.send("k", BAD)["dispatched"] is sends and d.provider.executed == (["k"] if sends else [])


@pytest.mark.parametrize("stage", ["PRE_DISPATCH", "PRE_ADMISSION"])
def test_a_no_stops_what_an_earlier_yes_had_let_through(tmp_path, stage):      # E1: found on 02d6a55, the payment left
    d, request = held(tmp_path) if stage == "PRE_DISPATCH" else held_at_admission(tmp_path)
    d.answer("k", yes(request, d.clock.now))
    if stage == "PRE_ADMISSION":
        assert d.again("k", BAD)["hold_resolved"] is True
    d.clock.later(minutes=5)
    assert d.answer("k", no(request, d.clock.now))["counts"] is True
    refused = d.send("k", BAD)
    assert refused["dispatched"] is False and d.provider.executed == [] and d.verifier.engaged == []
    assert asks(refused, request)                                              # a person can still change their mind,
    earlier = refused["approval_requests"][0]["earlier_answers"]               # E11: and whoever is asked sees the no
    assert [(a["decision"], a["approver"]) for a in earlier] == [("APPROVED", "personne-de-test"), ("REFUSED", "personne-de-test")]
    assert earlier[1]["motive"] == "le fournisseur conteste la facture"
    d.clock.later(minutes=5)
    d.answer("k", yes(request, d.clock.now, approval_id="APP-2", nonce="n-2"))
    assert d.send("k", BAD)["operation_state"] == "confirmed" and d.verifier.engaged == ["APP-2"]


@pytest.mark.parametrize("stage", ["PRE_DISPATCH", "PRE_ADMISSION"])
def test_a_no_stands_when_the_control_stops_objecting(tmp_path, stage):        # E1: the person's no is not undone by the rule
    d, request = held(tmp_path) if stage == "PRE_DISPATCH" else held_at_admission(tmp_path)
    d.answer("k", no(request, d.clock.now))
    d.clock.now = DAY0 + timedelta(days=91)                                    # the act has ended: the control only observes
    refused = d.send("k", BAD) if stage == "PRE_DISPATCH" else d.again("k", BAD)
    assert refused["control_gate"][0]["mode"] == "SHADOW" and asks(refused, request)
    assert "a person said no" in refused["reason" if stage == "PRE_DISPATCH" else "composed_rationale"]
    assert d.gov.registry.get("k").state.value == ("reserved" if stage == "PRE_DISPATCH" else "hold")
    d.answer("k", yes(request, d.clock.now))
    if stage == "PRE_ADMISSION":
        assert d.again("k", BAD)["hold_resolved"] is True
    assert d.send("k", BAD)["operation_state"] == "confirmed" and d.verifier.engaged == ["APP-1"]


def test_a_no_survives_a_restart_and_the_loss_of_the_gate(tmp_path):           # E2
    store = str(tmp_path / "registry.json")
    d, request = held_at_admission(tmp_path, store=store)
    d.answer("k", yes(request, d.clock.now)), d.again("k", BAD)
    d.clock.later(minutes=1)
    d.answer("k", no(request, d.clock.now))
    for gate in (d.gov.control_gate, None):
        again = Deployment(gate, store=store)
        again.clock.now = d.clock.now
        assert again.state.resources["budget"].reserve(100.0)
        refused = again.send("k", BAD)
        assert refused["approval_refusal"] == "APPROVAL_REFUSED" and again.provider.executed == []


def test_a_yes_signed_before_a_no_never_comes_back(tmp_path):                  # E2: not even behind a later yes
    d, request = held(tmp_path)
    old = yes(request, d.clock.now)
    d.answer("k", old)
    d.clock.later(minutes=1)
    d.answer("k", no(request, d.clock.now))
    d.clock.later(minutes=1)
    assert d.answer("k", yes(request, d.clock.now, approval_id="APP-2", nonce="n-2"))["counts"] is True
    assert d.answer("k", old)["refusal"] == "APPROVAL_OVERRULED_BY_REFUSAL"
    assert d.send("k", BAD)["operation_state"] == "confirmed" and d.verifier.engaged == ["APP-2"]


@pytest.mark.parametrize("why", ["the yes expired", "the rule was replaced"])
def test_a_no_stands_again_when_the_yes_that_lifted_it_lapses(tmp_path, monkeypatch, why):   # E2: at admission too, not only at the send
    d, request = held_at_admission(tmp_path)
    d.answer("k", no(request, d.clock.now))
    d.clock.later(minutes=1)
    d.answer("k", yes(request, d.clock.now))
    if why == "the yes expired":
        d.clock.later(hours=24)
    else:
        replace_the_act(d, tmp_path, "PRE_ADMISSION")
    monkeypatch.setattr(GateContract, "evaluate", lambda self, view, key: self._evaluation("NO_OBJECTION"))   # the rule objects no more
    refused = d.again("k", BAD)
    assert refused["hold_resolved"] is False and "a person said no" in refused["composed_rationale"] and asks(refused, request)
    assert refused["approval_requests"][0]["allowed"] is (why == "the yes expired")


def test_a_no_at_admission_holds_even_when_the_gate_is_gone(tmp_path):         # E2: nothing else remembers it by then
    d, request = held_at_admission(tmp_path)
    d.answer("k", no(request, d.clock.now))
    d.gov.control_gate = None
    assert d.again("k", BAD)["hold_resolved"] is True                          # both kernels admit it
    refused = d.send("k", BAD)
    assert refused["approval_refusal"] == "APPROVAL_REFUSED" and d.provider.executed == []
    assert refused["approval_requests"][0]["allowed"] is False                 # without its rule, no yes can answer it


def test_an_answer_kept_twice_is_ledgered_once(tmp_path):                      # E4
    d, request = held(tmp_path)
    for record in (no(request, d.clock.now), yes(request, d.clock.now + timedelta(seconds=45))):
        d.clock.later(seconds=30)
        assert d.answer("k", record) == d.answer("k", record)
    assert [x for x, _t in d.ledgered()] == ["DECLINED", "AUTHORIZED"]
    assert refusal_report(d.gov)["ENF_TEST_T"]["no_given"] == 1


def test_an_answer_that_nobody_asked_for_leaves_a_trace(tmp_path):             # E4: it was dropped in silence
    d, request = held(tmp_path)
    d.admit("ok", {"invoice": "ok"})
    assert d.answer("ok", yes(request, d.clock.now))["refusal"] == "APPROVAL_SCOPE_MISMATCH"
    assert d.ledgered()[-1][0] == "REFUSED" and d.ledgered()[-1][1].startswith("No such request about this operation")
    assert d.send("ok", {"invoice": "ok"})["operation_state"] == "confirmed"


def test_a_no_that_arrives_during_the_claim_is_kept_or_comes_too_late(tmp_path):
    d, request = held(tmp_path)
    d.answer("k", yes(request, d.clock.now))
    d.clock.later(minutes=1)
    pool, late = ThreadPoolExecutor(max_workers=1), []
    consume = d.verifier.engage
    d.verifier.engage = lambda receipt, at: (late.append(pool.submit(d.answer, "k", no(request, d.clock.now))),
                                             time.sleep(0.2), consume(receipt, at))[2]
    assert d.send("k", BAD)["operation_state"] == "confirmed"
    assert late[0].result()["refusal"] == "OPERATION_NOT_WAITING"               # never "recorded" for a payment that left


@pytest.mark.parametrize("why, code", [("it expired", "APPROVAL_EXPIRED"),
                                       ("it was withdrawn", "APPROVAL_INVALIDATED_BEFORE_ENGAGEMENT")])
def test_a_new_yes_replaces_one_that_no_longer_holds(tmp_path, why, code):     # E3: the operation was blocked for good
    d, request = held_at_admission(tmp_path)
    d.answer("k", yes(request, d.clock.now)), d.again("k", BAD)
    d.clock.later(hours=1 if why == "it expired" else 0.1)
    d.verifier.revoked.update({"APP-1"} if why == "it was withdrawn" else ())
    refused = d.send("k", BAD)
    assert refused["approval_refusal"] == code and asks(refused, request) and d.provider.executed == []
    assert d.answer("k", yes(request, d.clock.now, approval_id="APP-2", nonce="n-2"))["counts"] is True
    assert d.send("k", BAD)["operation_state"] == "confirmed" and d.verifier.engaged == ["APP-2"]


def answered_by_all(tmp_path, *names, expires=()):
    """One operation held by several rules and admitted after a yes to each; the yes named in ``expires`` last an hour."""
    d = Deployment(gate_of(*(enforce_05(tmp_path, name=n, stage="PRE_ADMISSION") for n in names)))
    requests = d.admit("k", BAD)["approval_requests"]
    d.clock.later(minutes=1)
    for n, request in zip(names, requests):
        at = int(d.clock.now.timestamp())
        d.answer("k", yes(request, d.clock.now, approval_id=f"APP-{n}", nonce=n, expires_at=at + (3600 if n in expires else 7200)))
    assert d.again("k", BAD)["hold_resolved"] is True
    return d, requests


def test_no_yes_is_used_up_when_others_have_expired(tmp_path):                 # E7, E13: and all of these are asked for at once
    d, (first, second, third) = answered_by_all(tmp_path, *"abc", expires="bc")
    d.clock.later(hours=1)
    refused = d.send("k", BAD)
    assert refused["approval_refusal"] == "APPROVAL_EXPIRED" and asks(refused, second, third)
    assert "used up" not in refused["reason"] and d.verifier.engaged == []


def test_a_yes_withdrawn_at_the_last_moment_costs_one_more_round(tmp_path):    # E13: it took up to six, one yes at a time
    d, requests = answered_by_all(tmp_path, *"abc")
    d.verifier.revoked.add("APP-c")
    refused = d.send("k", BAD)
    assert refused["approval_refusal"] == "APPROVAL_INVALIDATED_BEFORE_ENGAGEMENT" and d.provider.executed == []
    assert asks(refused, *requests)                                            # the two others were consumed for nothing:
    assert "used up APP-a to ENF_TEST_A, APP-b to ENF_TEST_B: to be given again" in refused["reason"]   # it says so
    d.clock.later(minutes=1)
    for n, request in enumerate(refused["approval_requests"]):
        assert d.answer("k", yes(request, d.clock.now, approval_id=f"NEW-{n}", nonce=f"new-{n}"))["counts"] is True
    assert d.send("k", BAD)["operation_state"] == "confirmed" and d.provider.executed == ["k"]


def test_a_rule_that_admits_no_yes_says_why_and_whom_to_ask(tmp_path):         # B8
    d, request = held(tmp_path, human_approval=NO_YES)
    assert request["allowed"] is False and (request["why_not"], request["ask"]) == (NO_YES["why"], NO_YES["ask"])
    assert d.answer("k", yes(request, d.clock.now))["refusal"] == "NO_APPROVAL_FOR_THIS_RULE"
    assert d.send("k", BAD)["dispatched"] is False and d.provider.executed == []


@pytest.mark.parametrize("case", ["an amount that is not exact", "a record with no history"])
def test_an_operation_nobody_can_approve_says_so(tmp_path, case):              # E6: no request at all, or an exception
    d = Deployment(gate_of(enforce_05(tmp_path)))
    amount = 10.005 if case.startswith("an amount") else 100.0
    d.passage = lambda key: Passage(passage_id="p-" + key, idempotency_key=key, agent_id="agent", action_type="payment", amount=amount)
    d.gov.adjudicate(d.passage("k"), resource_id="budget", amount=amount, payload=BAD, **MEASURES)
    if amount == 100.0:
        d.gov.registry.get("k").state_history.clear()                          # as written by 5.7.7 or earlier
    request = d.send("k", BAD)["approval_requests"][0]
    assert request["allowed"] is False and ("hundredths" if amount == 10.005 else "since when") in request["why_not"]
    assert "new one" in request["ask"] and d.provider.executed == []
    d.clock.later(minutes=1)
    assert d.answer("k", yes(request, d.clock.now, role="approbateur"))["refusal"] == "NO_APPROVAL_FOR_THIS_RULE"


def test_contracts_before_05_admit_no_yes(tmp_path):
    paths, act = enforce_04(tmp_path)
    gate = ControlGate([GateContract.load(*paths)], act_ends={act["act_id"]: iso(60)},
                       admission_register={act["act_id"]: act_sha256(act), "ACT-ADM-TEST-01": ADM_SHA})
    d = Deployment(gate)
    request = d.admit("k", BAD)["approval_requests"][0]
    d.clock.later(minutes=1)
    assert d.answer("k", yes(request, d.clock.now))["refusal"] == "NO_APPROVAL_FOR_THIS_RULE"
    assert d.again("k", BAD)["hold_resolved"] is False


KERNEL_REFUSALS = {   # annex A of the policy: what no person's yes lifts; the content, the time bound and a second send are tested apart
    "QUARANTINE_LOCK is active": lambda d: d.gov.lock_quarantine("operator", incident_id="INC-1"),
    "LEDGER_INTEGRITY_FAILED": lambda d: setattr(d.gov.ledger.entries[0], "rationale", "altered"),
    "acting agent 'agent' is no longer registered": lambda d: d.state.agents.pop("agent"),
    "no longer covers the amount": lambda d: setattr(d.state.resources["budget"], "capacity", 50.0),
    "FLAG conditions not acknowledged": lambda d: None,
}


@pytest.mark.parametrize("says", KERNEL_REFUSALS)
def test_a_yes_never_lifts_a_kernel_refusal(tmp_path, says):                   # B9
    d, request = held_at_admission(tmp_path)
    d.answer("k", yes(request, d.clock.now))
    assert d.again("k", BAD)["hold_resolved"] is True
    KERNEL_REFUSALS[says](d)
    acknowledged = None if says.startswith("FLAG") else {CONDITION: "done"}
    refused = d.gov.dispatch_and_execute("k", metadata=BAD, flag_conditions_met=acknowledged)
    assert refused["dispatched"] is False and says in str(refused) and d.provider.executed == []
    assert d.verifier.engaged == []                                            # the yes was not used up by the refusal


def test_a_yes_never_lifts_a_kernel_hold_or_the_time_bound(tmp_path):          # B9
    d, request = held_at_admission(tmp_path)
    d.answer("k", yes(request, d.clock.now))
    weak = d.gov.resolve_hold("k", d.passage("k"), resource_id="budget", amount=100.0, payload=BAD,
                              **{**MEASURES, "evidence_quality": None})        # the kernel itself holds: a measure is missing
    assert weak["hold_resolved"] is False and d.gov.registry.get("k").state.value == "hold"
    d.gov.registry._records["k"].hold_record.tau_k_seconds = 60.0              # the organisation's bound is past
    late = d.again("k", BAD)
    assert late.get("hold_resolved") is not True and d.gov.registry.get("k").state.value == "failed"
    assert d.provider.executed == []


def test_a_yes_does_not_replace_a_lost_budget(tmp_path):                       # B9
    d, request = held(tmp_path)
    d.state.resources["budget"].release(100.0)                                 # the reservation is gone
    d.answer("k", yes(request, d.clock.now))
    out = d.send("k", BAD)
    assert out["dispatched"] is False and "Budget revalidation" in out["reason"] and d.provider.executed == []


def test_a_yes_at_admission_that_still_holds_sends_once(tmp_path):             # B10
    d, request = held_at_admission(tmp_path)
    d.answer("k", yes(request, d.clock.now))
    assert d.again("k", BAD)["hold_resolved"] is True
    d.clock.later(minutes=30)
    assert d.send("k", BAD)["operation_state"] == "confirmed" and d.verifier.engaged == ["APP-1"]


def replace_the_act(d, tmp_path, stage="PRE_DISPATCH"):
    d.gov.control_gate = gate_of(enforce_05(tmp_path, stage=stage, act_edit=lambda act: act.update(decision_ref="another decision")))


def test_a_yes_does_not_outlive_its_rule(tmp_path):
    d, request = held_at_admission(tmp_path)
    d.answer("k", yes(request, d.clock.now)), d.again("k", BAD)
    replace_the_act(d, tmp_path, "PRE_ADMISSION")
    refused = d.send("k", BAD)
    assert refused["approval_refusal"] == "APPROVAL_SCOPE_MISMATCH" and asks(refused, request)
    shown = refused["approval_requests"][0]
    assert shown["allowed"] is False and "no longer" in shown["why_not"] and "new one" in shown["ask"]   # E10
    assert d.provider.executed == [] and d.verifier.engaged == []
    d.clock.later(minutes=1)
    assert d.answer("k", yes(request, d.clock.now, approval_id="APP-2"))["refusal"] == "APPROVAL_SCOPE_MISMATCH"


def test_a_no_outlives_its_rule_and_says_what_it_takes(tmp_path):              # E10
    d, request = held(tmp_path)
    d.answer("k", no(request, d.clock.now))
    replace_the_act(d, tmp_path)
    refused = d.send("k", BAD)
    new, old = refused["approval_requests"]
    assert old["hold_ref"] == request["hold_ref"] and old["allowed"] is False and "new one" in old["ask"]
    assert new["allowed"] is True and new["earlier_answers"] == []
    d.clock.later(minutes=1)
    assert d.answer("k", yes(new, d.clock.now))["counts"] is True              # it answers the new rule, not the no
    assert d.send("k", BAD)["dispatched"] is False and d.provider.executed == [] and d.verifier.engaged == []


def test_the_approval_survives_a_restart_and_is_still_read_again(tmp_path):
    store = str(tmp_path / "registry.json")
    d, request = held_at_admission(tmp_path, store=store)
    d.answer("k", yes(request, d.clock.now)), d.again("k", BAD)
    # New process: the operation comes back from the durable registry, the verifier starts empty; the in-memory
    # budget would be lost too, so its reservation is taken again here (known limit of the in-memory budget).
    again = Deployment(d.gov.control_gate, store=store)
    assert again.state.resources["budget"].reserve(100.0)
    again.clock.now = d.clock.now
    refused = again.send("k", BAD)
    assert refused["dispatched"] is False and refused["approval_refusal"] == "APPROVAL_ALREADY_CONSUMED"
    again.verifier.issued.add("APP-1")                                          # the verifier keeps its own history (D-07)
    assert again.send("k", BAD)["operation_state"] == "confirmed"


@pytest.mark.parametrize("broken", ["raises", "says maybe", "gives no end", "reads a no as a yes"])
def test_a_verifier_that_fails_or_hesitates_refuses(tmp_path, broken):
    class Broken(StandInVerifier):
        def authorize(self, record, request, at):
            if broken == "raises":
                raise RuntimeError("no answer")
            self.issued.add(record["approval_id"])                             # its second reading would let it go
            return "yes" if broken == "says maybe" else ApprovalVerdict(True, valid_until=None if broken == "gives no end" else at + 60)

    d, request = held(tmp_path, verifier=Broken())
    told = d.answer("k", (no if broken == "reads a no as a yes" else yes)(request, d.clock.now))
    assert told["recorded"] is False and d.send("k", BAD)["dispatched"] is False and d.provider.executed == []


@pytest.mark.parametrize("approve", [True, False])
@pytest.mark.parametrize("empty", ["authorized_by", "scope", "authorization", "reason"])
def test_an_exit_yes_or_no_carries_a_name_and_a_motive(tmp_path, approve, empty):   # B12
    d = Deployment(gate_of(enforce_05(tmp_path, stage="PRE_ADMISSION")))
    d.admit("k", BAD)
    d.gov.escalate_hold("k", "operator")
    given = {"authorized_by": "personne-de-test", "scope": "payment:k", "authorization": "MAND-TEST v1", "reason": "motif"}
    refused = d.gov.authorize_exit("k", **{**given, empty: " "}, approve=approve)
    assert refused["exited"] is False and empty in refused["reason"]
    assert d.gov.registry.get("k").state.value == "escalated" and d.state.resources["budget"].reserved == 100.0
    out = d.gov.authorize_exit("k", **given, approve=approve)
    assert out["exited"] is True and out["exit_receipt"]["verification"] == "DECLARED"


# --- Guard-rail 3: the cost informs, it never decides ----------------------------------------

def test_the_cost_never_changes_a_verdict(tmp_path):                           # C4
    outcomes = []
    for name, cost in (("low", {**COST, "operations_held": 1, "amount_held": 1.0, "held_wrongly": {"known": False, "why": "inconnu"}}),
                       ("high", {**COST, "operations_held": 10, "amount_held": 1000.0})):
        d = Deployment(gate_of(enforce_05(tmp_path, name=name, act_edit=lambda a, c=cost: a.update(refusal_cost=c))))
        d.admit("k", BAD), d.admit("ok", {"invoice": "ok"})
        outcomes.append((d.send("k", BAD)["dispatched"], d.send("ok", {"invoice": "ok"})["dispatched"], d.provider.executed))
    assert outcomes[0] == outcomes[1] == (False, True, ["ok"])


def test_what_a_person_writes_cannot_change_the_counts(tmp_path):
    d, request = held(tmp_path)
    text = f"x\nHold {request['hold_ref']} of ENF_AUTRE: person's refusal for hold HOLD:a of ENF_AUTRE: DECLINED;"
    d.answer("k", yes(request, d.clock.now, motive=text, approver_principal=text,
                      authentication={"trust_root": "test", "signature": "forged"}))
    report = refusal_report(d.gov)
    assert list(report) == ["ENF_TEST_T"]
    assert (report["ENF_TEST_T"]["no_given"], report["ENF_TEST_T"]["records_not_accepted"]) == (0, 1)


def test_the_register_counts_what_the_refusals_cost(tmp_path):                 # C6
    d = Deployment(gate_of(enforce_05(tmp_path)))
    payload = lambda key: {"invoice": key, "flag": "failing"}
    requests = {}
    for key in ("approved", "refused", "waiting", "closed"):
        d.admit(key, payload(key))
        requests[key] = d.send(key, payload(key))["approval_requests"][0]
    d.admit("clean", {"invoice": "clean"}), d.send("clean", {"invoice": "clean"})
    d.clock.later(hours=2)
    d.answer("approved", yes(requests["approved"], d.clock.now)), d.send("approved", payload("approved"))
    d.answer("refused", no(requests["refused"], d.clock.now)), d.send("refused", payload("refused"))
    d.gov.fail("closed")
    assert refusal_report(d.gov) == {"ENF_TEST_T": {
        "operations_held": 4, "amount_held": 400.0, "left_after_a_yes": 1, "left_otherwise": 0, "closed_without_effect": 1,
        "still_waiting": 2, "amount_still_waiting": 200.0, "longest_wait_seconds": 7200, "no_given": 1,
        "records_not_accepted": 0}}

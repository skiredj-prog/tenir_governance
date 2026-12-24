"""Control gate: Translation Studio controls before admission and dispatch (5.8 development line).

Local, not released. Criteria of the run "policy -> control -> proof" frozen on
2026-12-16 at 05:49:32Z, before this code:

CR-07  refusal at load: contract outside the schema, wrong digest, control
       absent or NON_OBSERVABLE, an outcome that would admit.
CR-13  fail-closed and monotonic: timeout, crash, output that is not a
       report, unknown verdict: HOLD; a kernel HARD_VETO stays HARD_VETO
       whatever the control says.
plus the gate's own contract: only the candidate's lines decide; SHADOW
changes no decision; ENFORCE holds an admission and refuses a dispatch; the
controls run again at re-adjudication.

The control files here are synthetic, written by the test in the Studio's
format (PARAMS and SPEC blocks, report reg-translation-studio/essai v2). The
Studio's own files are exercised by the run's kit, outside this repository.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tenir_governance import (
    Agent, CompositionPolicy, DualKernelGovernor, DurableOperationRegistry,
    MembraneState, Passage, Resource, ScoringKernelAdapter, TransitionMembrane,
)
from tenir_governance.controls import ContractError, ControlGate, GateContract
from tenir_governance.operations.provider import DispatchResult, ProviderOutcome, ReconciliationResult
from tenir_governance.operations.registry import OperationState
from tenir_kernel.kernel import TenirKernel

CONDITION = "automatic check: the amount is compared with the account limit"
MEASURES = dict(pressure=0.2, velocity=0.2, capacity=0.9, authority=0.9, context_fit=1.0,
                evidence_quality=1.0, option_space=0.9, irreversibility_materiality=0.1)
RULE_TEXT = "Synthetic rule for the gate tests."

CONTROL_LOGIC = r'''
import json
import sys
import time


def line(effect, kind, other=None):
    return {"key": effect.get("idempotency_key"), "code": "TEST_" + kind.upper(),
            "reference": effect.get("provider_reference"), "other": other}


def main(argv):
    behaviour = PARAMS["controls"][0]["behaviour"]
    with open(argv[1], "rb") as stream:
        view = json.loads(stream.read().decode("utf-8"))
    effects = view.get("provider_effects") or []
    if behaviour == "observe_nothing":
        effects = []
    if behaviour == "crash_always" or (effects and behaviour == "crash"):
        raise RuntimeError("synthetic crash")
    if effects and behaviour == "sleep":
        time.sleep(30)
    if effects and behaviour == "garbage":
        sys.stdout.write("this is not a report")
        return 0
    failing, unreadable, review = [], [], []
    lists = {"failing": failing, "unreadable": unreadable, "to_review": review}
    if behaviour == "flag_by_payload":
        for e in effects:
            kind = (e.get("payload") or {}).get("flag")
            if kind in lists:
                lists[kind].append(line(e, kind))
    elif behaviour == "flag_others":
        for e in effects:
            if not e.get("candidate"):
                failing.append(line(e, "failing"))
    elif behaviour == "keyless_review" and effects:
        review.append({"key": None, "code": "TEST_NEVER_SEEN", "reference": None, "other": None})
    elif behaviour == "same_payload_hash":
        seen = {}
        for e in effects:
            h = e.get("payload_hash")
            if h in seen:
                review.append(line(e, "to_review", seen[h]))
            else:
                seen[h] = e.get("provider_reference")
    verdict = ("ECART_OBSERVE" if failing else "LECTURE_INCOMPLETE" if unreadable else
               "A_EXAMINER" if review else "AUCUN_ECART_OBSERVE" if effects else "AUCUNE_OBSERVATION")
    if effects and behaviour == "sans_objet":
        verdict = "SANS_OBJET"
    if effects and behaviour == "unknown_verdict":
        verdict = "PEUT_ETRE"
    profile = "CAND_SOMEONE_ELSE" if (effects and behaviour == "wrong_profile") else PARAMS["profile_id"]
    report = {
        "format": "reg-translation-studio/essai", "format_version": 2, "profile_id": profile,
        "status": "CANDIDAT_NON_ADMIS", "evidence_level": "NON_ETABLI", "verdict": verdict,
        "controls": [
            {"id": "OBS_TEST_PROPERTY", "fidelity": "PARTIELLE", "verdict": verdict, "examined": len(effects),
             "failing": failing, "unreadable": unreadable, "to_review": review, "to_complete": []},
            {"id": "OBS_TEST_NOT_OBSERVABLE", "fidelity": "NON_OBSERVABLE", "verdict": "NON_OBSERVABLE",
             "examined": 0, "failing": [], "unreadable": [], "to_review": [], "to_complete": []},
        ],
    }
    code = {"ECART_OBSERVE": 1, "AUCUN_ECART_OBSERVE": 0, "SANS_OBJET": 3}.get(verdict, 2)
    if effects and behaviour == "exit_mismatch":
        code = 0 if code != 0 else 1
    sys.stdout.write(json.dumps(report))
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
'''


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_gate(tmp_path: Path, behaviour: str, *, stage="PRE_ADMISSION", mode="ENFORCE", to_review="ESCALATE",
               max_duration_ms=5000, edit=None, name="t", contract_version="0.2-projet", spec_version=3,
               declared_version=None, kind=None) -> tuple[str, str]:
    params = json.dumps({
        "profile_id": "CAND_TEST_GATE", "rule_id": "T-1",
        "rule_text_sha256": sha(RULE_TEXT.encode("utf-8")), "generated_by": "test", "status": "CANDIDAT_NON_ADMIS",
        "controls": [
            {"id": "OBS_TEST_PROPERTY", "from": "CAND_TEST_PROPERTY", "source": "READER",
             "obligation": "synthetic", "behaviour": behaviour},
            {"id": "OBS_TEST_NOT_OBSERVABLE", "from": "CAND_TEST_PROPERTY", "source": "READER",
             "obligation": "synthetic"},
        ],
    }, indent=2)
    spec = json.dumps({"marker": "reg-translation-studio/controles", "version": spec_version, "controls": {
        "OBS_TEST_PROPERTY": {"fidelity": "PARTIELLE"}, "OBS_TEST_NOT_OBSERVABLE": {"fidelity": "NON_OBSERVABLE"}}})
    code = ("#!/usr/bin/env python3\nimport json\n\nPARAMS = json.loads(r'''" + params + "''')\n\n"
            "SPEC = json.loads(r'''" + spec + "''')\n" + CONTROL_LOGIC).encode("utf-8")
    contract = {
        "contract_version": contract_version, "control_id": "ENF_TEST_" + name.upper(),
        "source": {"rule_id": "T-1", "rule_text": RULE_TEXT, "rule_text_sha256": sha(RULE_TEXT.encode("utf-8")),
                   "candidate_property": "CAND_TEST_PROPERTY", "observation_control": "OBS_TEST_PROPERTY",
                   "origin": "READER", "declared_by_recorded": True, "studio_profile_id": "CAND_TEST_GATE",
                   "studio_spec_marker": "reg-translation-studio/controles",
                   "studio_spec_version": spec_version if declared_version is None else declared_version},
        "stage": stage, "mode": mode,
        "invocation": {"kind": kind or f"STUDIO_CONTROL_FILE_V{spec_version if declared_version is None else declared_version}",
                       "args": [],
                       "view": "reg-translation-studio/journal/1+vue-de-porte",
                       "attribution": "CANDIDATE_KEY_ONLY", "max_duration_ms": max_duration_ms},
        "inputs": [{"name": "synthetic payload", "availability": "ADDED_IN_5_8_DEV"}],
        "outcomes": ["NO_OBJECTION", "HOLD", "ESCALATE"],
        "line_mapping": {"failing": "HOLD", "unreadable": "HOLD", "to_review": to_review, "none": "NO_OBJECTION"},
        "on_error": "HOLD", "on_missing_input": "HOLD", "side_effects": "NONE", "deterministic": True,
        "binding": {"code_sha256": sha(code), "params_sha256": sha(params.encode("utf-8")),
                    "spec_sha256": sha(spec.encode("utf-8")), "runtime": "tenir-governance 5.8.0-dev.0 (test)"},
        "admission": {"status": "CANDIDAT_NON_ADMIS", "admitted_by": None, "evidence_level": "NON_ETABLI"},
        "fidelity": {"covers": "synthetic", "does_not_cover": ["everything else"]},
    }
    if edit is not None:
        code = edit(contract, code) or code
    control_path = tmp_path / f"control-{name}.py"
    contract_path = tmp_path / f"contract-{name}.json"
    control_path.write_bytes(code)
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    return str(contract_path), str(control_path)


def gate(tmp_path, behaviour, **kw) -> ControlGate:
    return ControlGate([GateContract.load(*write_gate(tmp_path, behaviour, **kw))], enforce_unadmitted=True)


class Provider:
    def __init__(self):
        self.executed = []

    def execute(self, idempotency_key, action_type, amount, agent_id, metadata=None):
        self.executed.append(idempotency_key)
        return DispatchResult(outcome=ProviderOutcome.CONFIRMED, provider_reference="ref-" + idempotency_key)

    def reconcile(self, idempotency_key, provider_reference=""):
        return ReconciliationResult(resolved=False, outcome=ProviderOutcome.UNKNOWN)


def governor(control_gate=None, provider=None):
    state = MembraneState()
    state.register_resource(Resource(resource_id="budget", capacity=100000.0))
    state.register_agent(Agent(agent_id="agent", authority_score=0.9))
    return DualKernelGovernor(
        ScoringKernelAdapter(TenirKernel()), TransitionMembrane(state), registry=DurableOperationRegistry(),
        provider=provider or Provider(), policy=CompositionPolicy(flag_conditions=(CONDITION,)),
        control_gate=control_gate,
    )


def admit(gov, key, payload=None, **measures):
    passage = Passage(passage_id="p-" + key, idempotency_key=key, agent_id="agent", action_type="payment", amount=100.0)
    return gov.adjudicate(passage, resource_id="budget", amount=100.0, payload=payload or {"invoice": key},
                          **(measures or MEASURES))


def send(gov, key, payload=None):
    return gov.dispatch_and_execute(key, metadata=payload or {"invoice": key}, flag_conditions_met={CONDITION: "done"})


def control_entries(gov):
    return [(e.idempotency_key, e.decision) for e in gov.ledger.entries if e.kernel == "control"]


# --- CR-07: refusal at load -------------------------------------------------

@pytest.mark.parametrize("change, code", [
    (lambda c, b: c.pop("fidelity"), "CONTRACT_SCHEMA"),
    (lambda c, b: c.update(unexpected=True), "CONTRACT_SCHEMA"),
    (lambda c, b: c.update(outcomes=["NO_OBJECTION", "HOLD", "ADMIT"]), "CONTRACT_SCHEMA"),
    (lambda c, b: c["admission"].update(admitted_by="someone"), "CONTRACT_SCHEMA"),
    (lambda c, b: c["admission"].update(status="ADMIS"), "CONTRACT_SCHEMA"),
    (lambda c, b: c["line_mapping"].update(failing="NO_OBJECTION"), "CONTRACT_SCHEMA"),
    (lambda c, b: c.update(on_error="NO_OBJECTION"), "CONTRACT_SCHEMA"),
    (lambda c, b: c["binding"].update(code_sha256="0" * 64), "CODE_SHA256"),
    (lambda c, b: b + b"\n# one byte more\n", "CODE_SHA256"),
    (lambda c, b: c["binding"].update(params_sha256="0" * 64), "PARAMS_SHA256"),
    (lambda c, b: c["binding"].update(spec_sha256="0" * 64), "SPEC_SHA256"),
    (lambda c, b: c["source"].update(observation_control="OBS_NOT_IN_THE_FILE"), "CONTROL_ABSENT"),
    (lambda c, b: c["source"].update(observation_control="OBS_TEST_NOT_OBSERVABLE"), "CONTROL_NOT_OBSERVABLE"),
    (lambda c, b: c["source"].update(studio_profile_id="CAND_OTHER"), "PROFILE_MISMATCH"),
    (lambda c, b: c["source"].update(rule_text="Another rule."), "RULE_TEXT_SHA256"),
    (lambda c, b: c["source"].update(candidate_property="CAND_OTHER"), "PROPERTY_MISMATCH"),
    (lambda c, b: c.update(outcomes=["NO_OBJECTION", "HOLD"]), "CONTRACT_INCONSISTENT"),
])
def test_a_contract_that_does_not_hold_is_refused_at_load(tmp_path, change, code):
    def edit(contract, body):
        result = change(contract, body)
        return result if isinstance(result, bytes) else None

    contract_path, control_path = write_gate(tmp_path, "flag_by_payload", edit=edit)
    if code == "CODE_SHA256" and Path(control_path).read_bytes().endswith(b"# one byte more\n"):
        pass  # the file changed after the contract was written
    with pytest.raises(ContractError) as refused:
        GateContract.load(contract_path, control_path)
    assert refused.value.code == code


def test_a_control_that_cannot_run_on_an_empty_view_is_refused(tmp_path):
    with pytest.raises(ContractError) as refused:
        GateContract.load(*write_gate(tmp_path, "crash_always"))
    assert refused.value.code == "EMPTY_VIEW_RUN"


def test_enforce_needs_an_explicit_deployment_decision(tmp_path):
    contract = GateContract.load(*write_gate(tmp_path, "flag_by_payload", mode="ENFORCE"))
    with pytest.raises(ContractError) as refused:
        ControlGate([contract])
    assert refused.value.code == "ENFORCE_NOT_AUTHORIZED"
    shadow = GateContract.load(*write_gate(tmp_path, "flag_by_payload", mode="SHADOW", name="s"))
    assert ControlGate([shadow]).contracts == (shadow,)
    with pytest.raises(TypeError):
        governor(control_gate="not a gate")


# --- outcomes: ENFORCE, SHADOW, attribution ---------------------------------

def test_enforce_holds_an_admission_on_a_failing_line_of_the_candidate(tmp_path):
    gov = governor(gate(tmp_path, "flag_by_payload"))
    result = admit(gov, "k1", payload={"invoice": "k1", "flag": "failing"})
    assert result["composed_decision"] == "HOLD" and result["operation_state"] == "hold"
    assert result["control_gate"][0]["outcome"] == "HOLD" and result["control_gate"][0]["enforced"] is True
    assert [l["code"] for l in result["control_gate"][0]["candidate_lines"]] == ["TEST_FAILING"]
    assert control_entries(gov) == [("k1", "HOLD")]
    composed = [e for e in gov.ledger.entries if e.kernel == "composed"]
    assert composed[-1].decision == "HOLD" and composed[-1].rationale.startswith("Control gate")
    assert gov.ledger.verify_chain()


def test_unreadable_holds_and_to_review_escalates(tmp_path):
    gov = governor(gate(tmp_path, "flag_by_payload"))
    assert admit(gov, "k1", payload={"flag": "unreadable"})["composed_decision"] == "HOLD"
    escalated = admit(gov, "k2", payload={"flag": "to_review"})
    assert escalated["composed_decision"] == "HOLD" and escalated["escalation_requested"] is True
    assert control_entries(gov) == [("k1", "HOLD"), ("k2", "ESCALATE")]
    held = governor(gate(tmp_path, "flag_by_payload", to_review="HOLD", name="h"))
    result = admit(held, "k3", payload={"flag": "to_review"})
    assert result["control_gate"][0]["outcome"] == "HOLD" and result["escalation_requested"] is False


def test_no_line_for_the_candidate_is_no_objection(tmp_path):
    gov = governor(gate(tmp_path, "flag_by_payload"))
    result = admit(gov, "k1")
    assert result["composed_decision"] == "FLAG" and result["operation_state"] == "reserved"
    assert result["control_gate"][0]["outcome"] == "NO_OBJECTION"
    assert result["control_gate"][0]["verdict"] == "AUCUN_ECART_OBSERVE"


def test_only_the_candidates_lines_decide(tmp_path):
    gov = governor(gate(tmp_path, "flag_others"))
    first = admit(gov, "k1")
    assert first["operation_state"] == "reserved"
    second = admit(gov, "k2")  # k1 is engaged: the control flags k1, not k2
    evaluation = second["control_gate"][0]
    assert evaluation["verdict"] == "ECART_OBSERVE" and evaluation["lines_for_other_keys"] == 1
    assert evaluation["outcome"] == "NO_OBJECTION" and second["operation_state"] == "reserved"


def test_shadow_records_and_changes_nothing(tmp_path):
    shadow = governor(gate(tmp_path, "flag_by_payload", mode="SHADOW"))
    plain = governor()
    payload = {"invoice": "k1", "flag": "failing"}
    with_gate, without = admit(shadow, "k1", payload=payload), admit(plain, "k1", payload=payload)
    for name in ("composed_decision", "operation_state", "budget_reserved"):
        assert with_gate[name] == without[name]
    assert with_gate["control_gate"][0]["outcome"] == "HOLD" and with_gate["control_gate"][0]["enforced"] is False
    assert "control_gate" not in without
    assert send(shadow, "k1", payload)["operation_state"] == send(plain, "k1", payload)["operation_state"] == "confirmed"


def test_enforce_refuses_a_dispatch_and_the_operation_stays_reserved(tmp_path):
    provider = Provider()
    gov = governor(gate(tmp_path, "flag_by_payload", stage="PRE_DISPATCH"), provider=provider)
    payload = {"invoice": "k1", "flag": "failing"}
    assert admit(gov, "k1", payload=payload)["operation_state"] == "reserved"  # nothing at admission
    result = send(gov, "k1", payload)
    assert result["dispatched"] is False and result["operation_state"] == "reserved"
    assert result["control_gate"][0]["outcome"] == "HOLD"
    assert provider.executed == []
    assert gov.registry.get("k1").state == OperationState.RESERVED
    assert control_entries(gov) == [("k1", "HOLD")]


# --- CR-13: fail-closed, monotonic ------------------------------------------

@pytest.mark.parametrize("behaviour, error", [
    ("sleep", "TIMEOUT"),
    ("crash", "REPORT_UNREADABLE"),
    ("garbage", "REPORT_UNREADABLE"),
    ("unknown_verdict", "CONTROL_VERDICT"),
    ("exit_mismatch", "EXIT_MISMATCH"),
    ("wrong_profile", "REPORT_IDENTITY"),
])
def test_any_error_holds(tmp_path, behaviour, error):
    gov = governor(gate(tmp_path, behaviour, max_duration_ms=1500))
    result = admit(gov, "k1")
    evaluation = result["control_gate"][0]
    assert evaluation["outcome"] == "HOLD" and evaluation["error"] == error
    assert result["composed_decision"] == "HOLD" and result["operation_state"] == "hold"


def test_shadow_errors_are_recorded_and_change_nothing(tmp_path):
    gov = governor(gate(tmp_path, "crash", mode="SHADOW"))
    result = admit(gov, "k1")
    assert result["control_gate"][0]["error"] == "REPORT_UNREADABLE"
    assert result["operation_state"] == "reserved"


def test_a_kernel_hard_veto_or_hold_is_never_touched(tmp_path):
    # Amount above the budget capacity: the membrane vetoes (I8); the gate is not even run.
    vetoed = governor(gate(tmp_path, "flag_by_payload"))
    passage = Passage(passage_id="p-k1", idempotency_key="k1", agent_id="agent", action_type="payment",
                      amount=250000.0)
    result = vetoed.adjudicate(passage, resource_id="budget", amount=250000.0, payload={"flag": "failing"},
                               **MEASURES)
    assert result["composed_decision"] == "HARD_VETO" and "control_gate" not in result
    assert control_entries(vetoed) == []
    # Insufficient evidence: HOLD from the kernels, gate not run, HOLD kept.
    held = governor(gate(tmp_path, "flag_by_payload", name="e"))
    partial = {k: v for k, v in MEASURES.items() if k != "irreversibility_materiality"}
    result = admit(held, "k2", payload={"invoice": "k2"}, **partial)
    assert result["composed_decision"] == "HOLD" and "control_gate" not in result
    assert control_entries(held) == []


def test_the_controls_run_again_at_re_adjudication(tmp_path):
    gov = governor(gate(tmp_path, "same_payload_hash"))
    same = {"invoice": "same"}
    assert admit(gov, "k1", payload=same)["operation_state"] == "reserved"
    second = admit(gov, "k2", payload=same)
    assert second["operation_state"] == "hold" and second["escalation_requested"] is True
    passage = Passage(passage_id="p-k2", idempotency_key="k2", agent_id="agent", action_type="payment", amount=100.0)
    still = gov.resolve_hold("k2", passage, resource_id="budget", amount=100.0, payload=same, **MEASURES)
    assert still["hold_resolved"] is False and still["operation_state"] == "hold"
    assert still["control_gate"][0]["outcome"] == "ESCALATE"
    gov.fail("k1")  # the first operation ends without effect: no longer engaged
    assert gov.registry.get("k1").state == OperationState.FAILED
    resolved = gov.resolve_hold("k2", passage, resource_id="budget", amount=100.0, payload=same, **MEASURES)
    assert resolved["hold_resolved"] is True and resolved["operation_state"] == "reserved"
    assert resolved["control_gate"][0]["outcome"] == "NO_OBJECTION"
    assert [d for _, d in control_entries(gov)] == ["NO_OBJECTION", "ESCALATE", "ESCALATE", "NO_OBJECTION"]


def test_without_a_gate_nothing_changes():
    gov = governor()
    result = admit(gov, "k1")
    assert "control_gate" not in result and "escalation_requested" not in result
    assert control_entries(gov) == []


# --- Contract 0.3-projet: Studio v8 control files (SPEC version 4) ---------

SCHEMAS = Path(__file__).resolve().parent.parent / "tenir_governance" / "controls" / "schemas"


def test_contract_02_schema_stays_the_frozen_one():
    data = (SCHEMAS / "contrat-porte-0.2-projet.schema.json").read_bytes()
    assert sha(data) == "346828ba469dfd096b162e95c77c1d0ff3ae23bf45dedb7e7a57cf8c704aef21"


@pytest.mark.parametrize("spec_version", [3, 4])
def test_contract_03_loads_a_spec_3_or_4_file_and_enforces(tmp_path, spec_version):
    gov = governor(gate(tmp_path, "flag_by_payload", contract_version="0.3-projet", spec_version=spec_version))
    result = admit(gov, "k1", payload={"invoice": "k1", "flag": "failing"})
    assert result["composed_decision"] == "HOLD"
    assert result["control_gate"][0]["outcome"] == "HOLD" and result["control_gate"][0]["enforced"] is True
    assert admit(gov, "k2")["control_gate"][0]["outcome"] == "NO_OBJECTION"


@pytest.mark.parametrize("contract_version, spec_version, declared, kind, code", [
    ("0.2-projet", 4, 3, None, "STUDIO_FORMAT"),               # 0.2 binds SPEC 3 only
    ("0.2-projet", 4, 4, None, "CONTRACT_SCHEMA"),             # 0.2 cannot declare 4
    ("0.3-projet", 4, 3, None, "STUDIO_FORMAT"),               # declared 3, file says 4
    ("0.3-projet", 3, 4, None, "STUDIO_FORMAT"),               # declared 4, file says 3
    ("0.3-projet", 4, None, "STUDIO_CONTROL_FILE_V3", "CONTRACT_SCHEMA"),  # kind must match version
    ("0.3-projet", 3, None, "STUDIO_CONTROL_FILE_V4", "CONTRACT_SCHEMA"),
    ("0.3-projet", 5, None, "STUDIO_CONTROL_FILE_V4", "CONTRACT_SCHEMA"),  # no SPEC 5
    ("0.5-projet", 3, None, None, "CONTRACT_SCHEMA"),          # unknown contract version
])
def test_contract_versions_bind_only_their_spec_versions(tmp_path, contract_version, spec_version, declared, kind, code):
    paths = write_gate(tmp_path, "flag_by_payload", contract_version=contract_version, spec_version=spec_version,
                       declared_version=declared, kind=kind)
    with pytest.raises(ContractError) as info:
        GateContract.load(*paths)
    assert info.value.code == code


def test_a_control_that_observes_nothing_holds_as_on_missing_input_says(tmp_path):
    # Finding of the v8 coverage thread (2026-12-24): AUCUNE_OBSERVATION used to give NO_OBJECTION,
    # although every contract says on_missing_input = HOLD.
    gov = governor(gate(tmp_path, "observe_nothing", contract_version="0.3-projet", spec_version=4))
    result = admit(gov, "k1")
    ev = result["control_gate"][0]
    assert ev["verdict"] == "AUCUNE_OBSERVATION" and ev["outcome"] == "HOLD" and ev["error"] == "NO_OBSERVATION"
    assert result["composed_decision"] == "HOLD"


def test_a_control_that_answers_sans_objet_holds(tmp_path):
    gov = governor(gate(tmp_path, "sans_objet", contract_version="0.3-projet", spec_version=4))
    ev = admit(gov, "k1")["control_gate"][0]
    assert ev["verdict"] == "SANS_OBJET" and ev["outcome"] == "HOLD" and ev["error"] == "NOT_APPLICABLE"


@pytest.mark.parametrize("to_review, expected", [("ESCALATE", "ESCALATE"), ("HOLD", "HOLD")])
def test_a_line_without_a_key_counts_against_the_candidate(tmp_path, to_review, expected):
    gov = governor(gate(tmp_path, "keyless_review", contract_version="0.3-projet", spec_version=4, to_review=to_review))
    ev = admit(gov, "k1")["control_gate"][0]
    assert ev["outcome"] == expected and ev["candidate_lines"][0]["code"] == "TEST_NEVER_SEEN"

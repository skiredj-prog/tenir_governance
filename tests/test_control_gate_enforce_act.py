"""Gate contract 0.4-projet: the ENFORCE act of the admission authority (5.8 development line).

REG-ARCH admission policy, PA-10 (adopted by the owner for the pilot on 2026-12-24). An ENFORCE
contract carries the act; the gate enforces it only when the deployment's register of acts in force
holds the act with the same digest and gives it an end date. Otherwise the contract returns to
SHADOW and says so. The act is not a qualification and no control passes anything.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone

import pytest

from tenir_governance.controls import ControlGate, GateContract
from tenir_governance.controls.gate import ContractError, act_sha256, contract_schema, subject_sha256

from test_control_gate import admit, governor, write_gate

POLICY_SHA = "0" * 64
ADM_SHA = "4" * 64


def act_for(contract: dict, **over) -> dict:
    act = {
        "act_format": "reg-arch/acte-enforce/0.1-projet", "act_id": "ACT-ENF-TEST-01",
        "holder": {"name": "Titulaire de test", "role": "D-01a", "kind": "HUMAIN"},
        "decided_at": "2026-12-24T06:00:00Z", "decision_ref": "carte de test",
        "policy": {"ref": "POLITIQUE-ADMISSION-v0.1-projet.md", "sha256": POLICY_SHA},
        "scope": {"organisation": "projet de test", "property_family": "synthétique"},
        "property": {"id": "T-PROP", "candidate_property": "CAND_TEST_PROPERTY", "version": "1", "state": "ADMITTED",
                     "admission_act": {"id": "ACT-ADM-TEST-01", "sha256": ADM_SHA}},
        "control": {"control_id": contract["control_id"], "code_sha256": contract["binding"]["code_sha256"],
                    "contract_version": "0.4-projet", "stage": contract["stage"]},
        "subject_sha256": subject_sha256(contract),
        "does_not_cover": list(contract["fidelity"]["does_not_cover"]),
        "on_error": "HOLD",
        "shadow_results": [{"ref": "run SHADOW de test", "sha256": "1" * 64}],
    }
    act.update(over)
    return act


def enforce_04(tmp_path, *, act_edit=None, contract_edit=None, name="t"):
    """Writes a 0.4 ENFORCE contract with its act; returns (paths, act)."""
    holder = {}

    def edit(contract, code):
        contract["contract_version"] = "0.4-projet"
        contract["source"]["studio_spec_version"] = 3
        contract["admission"] = {"status": "CANDIDAT_NON_ADMIS", "admitted_by": None,
                                 "evidence_level": "NON_ETABLI", "enforce_act": None}
        act = act_for(contract)
        if act_edit:
            act_edit(act)
        contract["admission"] = {"status": "ENFORCE_ADMIS", "admitted_by": act["holder"]["name"],
                                 "evidence_level": "NON_ETABLI", "enforce_act": act}
        if contract_edit:
            contract_edit(contract)
        holder["act"] = contract["admission"]["enforce_act"]
        return code

    paths = write_gate(tmp_path, "flag_by_payload", mode="ENFORCE", edit=edit, name=name)
    return paths, holder["act"]


def test_schema_04_requires_an_act_exactly_when_enforce():
    from jsonschema import Draft202012Validator
    v = Draft202012Validator(contract_schema("0.4-projet"))
    adm = lambda **kw: {"admission": dict({"status": "CANDIDAT_NON_ADMIS", "admitted_by": None,
                                           "evidence_level": "NON_ETABLI", "enforce_act": None}, **kw)}
    errors = lambda mode, a: [e for e in v.iter_errors(dict(a, mode=mode)) if list(e.absolute_path)[:1] == ["admission"]]
    assert errors("SHADOW", adm()) == []
    assert errors("ENFORCE", adm())                                   # ENFORCE without an act
    assert errors("SHADOW", adm(status="ENFORCE_ADMIS", admitted_by="x"))  # SHADOW cannot claim one


def test_an_act_in_the_register_enforces_without_the_test_flag(tmp_path):
    paths, act = enforce_04(tmp_path)
    contract = GateContract.load(*paths)
    # PA-10: an act of this format carries no end date; the register gives it, or the control only observes.
    gate = ControlGate([contract], admission_register={act["act_id"]: act_sha256(act), "ACT-ADM-TEST-01": ADM_SHA},
                       act_ends={act["act_id"]: "2027-03-24T06:00:00Z"})
    assert gate.demoted == {}
    gov = governor(gate)
    gov.clock = lambda: datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)
    result = admit(gov, "k1", payload={"invoice": "k1", "flag": "failing"})
    assert result["composed_decision"] == "HOLD"
    ev = result["control_gate"][0]
    assert ev["enforced"] is True and ev["enforce_act_id"] == "ACT-ENF-TEST-01" and ev["demoted"] == ""
    rationale = [e.rationale for e in gov.ledger.entries if e.kernel == "control"][0]
    assert "Enforced under act ACT-ENF-TEST-01" in rationale and "not a qualification" in rationale


@pytest.mark.parametrize("register, reason", [
    ({}, "not in the register"),                                   # withdrawn, or never registered
    ({"ACT-ENF-TEST-01": "f" * 64}, "differs from the register's"),  # another act under the same id
    ("enforce only", "ACT-ADM-TEST-01 is not in force"),           # property's admission withdrawn
    ("bad property", "ACT-ADM-TEST-01 differs"),
])
def test_an_act_not_in_force_returns_the_contract_to_shadow(tmp_path, register, reason):
    paths, act = enforce_04(tmp_path)
    if register == "enforce only":
        register = {act["act_id"]: act_sha256(act)}
    elif register == "bad property":
        register = {act["act_id"]: act_sha256(act), "ACT-ADM-TEST-01": "5" * 64}
    gate = ControlGate([GateContract.load(*paths)], admission_register=register)
    assert reason in gate.demoted["ENF_TEST_T"]
    result = admit(governor(gate), "k1", payload={"invoice": "k1", "flag": "failing"})
    ev = result["control_gate"][0]
    assert ev["mode"] == "SHADOW" and ev["enforced"] is False and ev["outcome"] == "HOLD"
    assert result["composed_decision"] != "HOLD"


def test_the_loaded_contract_is_not_changed_by_a_gate(tmp_path):
    paths, _ = enforce_04(tmp_path)
    contract = GateContract.load(*paths)
    ControlGate([contract], admission_register={})
    assert contract.mode == "ENFORCE" and contract.demoted == ""


def test_contracts_without_an_act_still_need_the_test_flag(tmp_path):
    paths = write_gate(tmp_path, "flag_by_payload", contract_version="0.3-projet", mode="ENFORCE")
    with pytest.raises(ContractError) as info:
        ControlGate([GateContract.load(*paths)], admission_register={"x": "0" * 64})
    assert info.value.code == "ENFORCE_NOT_AUTHORIZED"


@pytest.mark.parametrize("act_edit, contract_edit, code", [
    (lambda a: a["control"].update(code_sha256="2" * 64), None, "ACT_SUBJECT"),
    (lambda a: a["control"].update(stage="PRE_DISPATCH"), None, "ACT_SUBJECT"),
    (lambda a: a["property"].update(candidate_property="CAND_OTHER"), None, "ACT_SUBJECT"),
    (lambda a: a.update(subject_sha256="3" * 64), None, "ACT_SUBJECT"),
    (None, lambda c: c["invocation"].update(max_duration_ms=4000), "ACT_SUBJECT"),   # contract changed after the act
    (lambda a: a.update(does_not_cover=["autre chose"]), None, "ACT_DOES_NOT_COVER"),
    (None, lambda c: c["admission"].update(admitted_by="quelqu'un d'autre"), "ACT_HOLDER"),
    (lambda a: a["holder"].update(kind="IA"), None, "CONTRACT_SCHEMA"),                # no AI holder
    (lambda a: a.update(shadow_results=[]), None, "CONTRACT_SCHEMA"),                  # CH-7: a SHADOW run first
    (lambda a: a["property"].update(state="CANDIDATE"), None, "CONTRACT_SCHEMA"),       # property must be ADMITTED
    (lambda a: a.update(on_error="NO_OBJECTION"), None, "CONTRACT_SCHEMA"),
])
def test_an_inconsistent_act_is_refused_at_load(tmp_path, act_edit, contract_edit, code):
    paths, _ = enforce_04(tmp_path, act_edit=act_edit, contract_edit=contract_edit)
    with pytest.raises(ContractError) as info:
        GateContract.load(*paths)
    assert info.value.code == code


def test_subject_is_the_same_contract_in_shadow(tmp_path):
    paths, act = enforce_04(tmp_path)
    contract = json.loads(open(paths[0], encoding="utf-8").read())
    shadow = copy.deepcopy(contract)
    shadow["mode"] = "SHADOW"
    shadow["admission"] = {"status": "CANDIDAT_NON_ADMIS", "admitted_by": None, "evidence_level": "NON_ETABLI",
                           "enforce_act": None}
    assert subject_sha256(shadow) == subject_sha256(contract) == act["subject_sha256"]

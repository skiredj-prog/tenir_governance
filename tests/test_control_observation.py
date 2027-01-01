"""Contract 0.5-projet with Studio SPEC 5 and 6 (SHADOW only), and the observation pass."""
import copy
import hashlib
import json

import pytest

from tenir_governance.controls import (
    BusinessEventError, ContractError, ControlGate, GateContract, export_journal, observe,
)
from tests.test_control_gate import admit, control_entries, governor, send, write_gate

NO_APPROVAL = {"allowed": False, "why": "observation only", "ask": "the owner"}
UNTIL = "2020-01-31T00:00:00Z"

# A control that reads business events: every NOTICE needs an ANSWER, judged only once 10 days have passed.
EVENT_LOGIC = '''
import sys
from datetime import datetime, timedelta


def main(argv):
    journal = json.load(open(argv[1], encoding="utf-8"))
    t = lambda x: datetime.strptime(x, "%Y-%m-%dT%H:%M:%SZ")
    events, until = journal["events"], t(journal.get("events_observed_until", "1970-01-01T00:00:00Z"))
    line = lambda e, code: {"key": e["subject"], "code": code, "reference": e.get("at"), "other": None}
    failing, unreadable, review = [], [], []
    notices = [e for e in events if e["type"] == "NOTICE"]
    for e in notices:
        try:
            at = t(e["at"])
        except (TypeError, ValueError):
            unreadable.append(line(e, "BAD_TIME"))
            continue
        if not any(x["type"] == "ANSWER" and x["subject"] == e["subject"] for x in events):
            (failing if until > at + timedelta(days=10) else review).append(line(e, "NO_ANSWER"))
    behaviour = PARAMS["controls"][0]["behaviour"]
    if behaviour == "crash" and notices:
        raise RuntimeError("synthetic")
    verdict = ("ECART_OBSERVE" if failing else "LECTURE_INCOMPLETE" if unreadable else "A_EXAMINER" if review
               else "AUCUN_ECART_OBSERVE" if notices else "SANS_OBJET" if behaviour == "sans_objet" else "AUCUNE_OBSERVATION")
    control = lambda i, f, v: {"id": i, "fidelity": f, "verdict": v, "examined": len(notices) if f == "PARTIELLE" else 0,
                               "failing": [], "unreadable": [], "to_review": [], "to_complete": []}
    first = control("OBS_TEST_PROPERTY", "PARTIELLE", verdict)
    first.update(failing=failing, unreadable=unreadable, to_review=review)
    sys.stdout.write(json.dumps({
        "format": "reg-translation-studio/essai", "format_version": 2, "profile_id": PARAMS["profile_id"],
        "status": "CANDIDAT_NON_ADMIS", "evidence_level": "NON_ETABLI", "verdict": verdict,
        "controls": [first, control("OBS_TEST_NOT_OBSERVABLE", "NON_OBSERVABLE", "NON_OBSERVABLE")]}))
    return {"ECART_OBSERVE": 1, "AUCUN_ECART_OBSERVE": 0, "SANS_OBJET": 3}.get(verdict, 2)


raise SystemExit(main(sys.argv))
'''


def files(tmp_path, *, spec=6, mode="SHADOW", behaviour="events", version="0.5-projet", name="t", kind=None):
    def edit(contract, code):
        code = code[:code.index(b"''')\n", code.index(b"\nSPEC = ")) + 5] + EVENT_LOGIC.encode()
        contract["binding"]["code_sha256"] = hashlib.sha256(code).hexdigest()
        if version in ("0.4-projet", "0.5-projet"):
            contract["admission"]["enforce_act"] = None
        if version == "0.5-projet":
            contract["human_approval"] = dict(NO_APPROVAL)
        return code
    return write_gate(tmp_path, behaviour, spec_version=spec, mode=mode, contract_version=version, edit=edit, name=name, kind=kind)


def contract(tmp_path, **kw):
    return GateContract.load(*files(tmp_path, **kw))


def event(kind, subject, at, **more):
    return {"type": kind, "subject": subject, "at": at, **more}


def journal(until="2020-02-10T00:00:00Z"):
    out = export_journal(governor())
    out["events_observed_until"] = until
    return out


def one(contracts, events, *, until=UNTIL, base=None):
    return observe(contracts, base or journal(), business_events=events, declared_by="Salma R.",
                   complete_until=until)["observations"][0]


# --- Contract 0.5-projet and the SPEC versions ------------------------------

@pytest.mark.parametrize("spec", [3, 4, 5, 6])
def test_contract_05_loads_spec_3_to_6_in_shadow(tmp_path, spec):
    assert contract(tmp_path, spec=spec).mode == "SHADOW"


@pytest.mark.parametrize("spec", [5, 6])
def test_spec_5_and_6_are_refused_in_enforce_with_their_own_code(tmp_path, spec):
    with pytest.raises(ContractError) as refused:
        contract(tmp_path, spec=spec, mode="ENFORCE")
    assert refused.value.code == "SHADOW_ONLY"


@pytest.mark.parametrize("version", ["0.2-projet", "0.3-projet", "0.4-projet"])
@pytest.mark.parametrize("spec", [5, 6])
def test_earlier_contracts_still_refuse_spec_5_and_6(tmp_path, version, spec):
    with pytest.raises(ContractError) as refused:
        contract(tmp_path, spec=spec, version=version)
    assert refused.value.code == "CONTRACT_SCHEMA"


@pytest.mark.parametrize("spec, kind", [(5, 6), (6, 5), (5, 4), (4, 5)])
def test_the_kind_names_the_spec_version(tmp_path, spec, kind):
    with pytest.raises(ContractError) as refused:
        contract(tmp_path, spec=spec, kind=f"STUDIO_CONTROL_FILE_V{kind}")
    assert refused.value.code == "CONTRACT_SCHEMA"


def test_at_the_gate_such_a_control_sees_nothing_and_changes_nothing(tmp_path):
    gov = governor(ControlGate([contract(tmp_path)]))
    plain = governor()
    assert admit(gov, "k")["composed_decision"] == admit(plain, "k")["composed_decision"] == "FLAG"
    send(gov, "k"), send(plain, "k")
    assert gov.provider.executed == plain.provider.executed == ["k"]
    assert len(control_entries(gov)) == 1
    entry = next(e for e in gov.ledger.entries if e.kernel == "control")
    assert "NO_OBSERVATION" in entry.rationale and "shadow mode" in entry.rationale


# --- The observation pass ---------------------------------------------------

def test_every_line_is_returned_whatever_its_key(tmp_path):
    seen = one([contract(tmp_path)], [
        event("NOTICE", "a", "2020-01-01T09:00:00Z"), event("ANSWER", "a", "2020-01-02T09:00:00Z"),
        event("NOTICE", "b", "2020-01-01T09:00:00Z"), event("NOTICE", "c", "2020-01-30T09:00:00Z"),
        event("NOTICE", "d", "no time")])
    assert (seen["status"], seen["verdict"], seen["examined"]) == ("OBSERVED", "ECART_OBSERVE", 4)
    assert [[l["key"] for l in seen[k]] for k in ("failing", "unreadable", "to_review")] == [["b"], ["d"], ["c"]]
    assert seen["does_not_cover"] == ["everything else"] and seen["evidence_level"] == "NON_ETABLI"


def test_nothing_observed_is_not_no_deviation(tmp_path):
    c = contract(tmp_path)
    assert observe([c], journal())["observations"][0]["status"] == "NOTHING_OBSERVED"
    assert one([c], [event("NOTICE", "a", "2020-01-01T09:00:00Z"), event("ANSWER", "a", "2020-01-02T09:00:00Z")])["status"] == "OBSERVED"
    assert one([contract(tmp_path, behaviour="sans_objet", name="u")], [event("OTHER", "a", "2020-01-01T09:00:00Z")])["status"] == "NOT_APPLICABLE"


def test_a_control_that_fails_is_an_error_not_a_finding(tmp_path):
    seen = one([contract(tmp_path, behaviour="crash")], [event("NOTICE", "a", "2020-01-01T09:00:00Z")])
    assert (seen["status"], seen["error"], seen["verdict"], seen["failing"]) == ("ERROR", "REPORT_UNREADABLE", None, [])


@pytest.mark.parametrize("feed, runtime, kind", [
    ("2020-01-05T00:00:00Z", "2020-02-10T00:00:00Z", "to_review"),   # a late feed: the answer may exist
    ("2020-02-10T00:00:00Z", "2020-01-05T00:00:00Z", "to_review"),
    ("2020-02-10T00:00:00Z", "2020-02-10T00:00:00Z", "failing")])
def test_a_deadline_is_judged_at_the_earlier_of_the_two_horizons(tmp_path, feed, runtime, kind):
    seen = one([contract(tmp_path)], [event("NOTICE", "a", "2020-01-01T09:00:00Z")], until=feed, base=journal(runtime))
    assert [l["key"] for l in seen[kind]] == ["a"]


@pytest.mark.parametrize("bad", [
    "text", {"subject": "a", "at": "2020-01-01T09:00:00Z"}, event("OUTCOME_UNKNOWN", "a", "2020-01-01T09:00:00Z"),
    event("OUTCOME_QUERIED", "a", "2020-01-01T09:00:00Z"), event("NOTICE", "a", "2020-01-01T09:00:00Z", written_by="runtime"),
    event("NOTICE", "a", "2020-02-01T00:00:01Z"), event("NOTICE", "a", "2020-01-01T09:00:00Z", value=float("nan"))])
def test_events_the_pass_refuses(tmp_path, bad):
    with pytest.raises(BusinessEventError):
        one([contract(tmp_path)], [bad])


@pytest.mark.parametrize("who, until", [(None, UNTIL), (" ", UNTIL), ("Salma R.", None), ("Salma R.", "2020-01-31")])
def test_business_events_need_a_declarant_and_a_horizon(tmp_path, who, until):
    with pytest.raises(BusinessEventError):
        observe([contract(tmp_path)], journal(), business_events=[event("NOTICE", "a", "2020-01-01T09:00:00Z")],
                declared_by=who, complete_until=until)


def test_the_result_names_its_inputs_and_modifies_none(tmp_path):
    base, events = journal(), [event("NOTICE", "a", "2020-01-01T09:00:00Z")]
    kept = copy.deepcopy((base, events))
    c = contract(tmp_path)
    result = observe([c], base, business_events=events, declared_by="Salma R.", complete_until=UNTIL)
    assert (base, events) == kept
    assert result == observe([c], base, business_events=events, declared_by="Salma R.", complete_until=UNTIL)
    assert result["effect_on_decisions"] == "NONE" and result["observed_until"] == UNTIL
    declared = result["business_events"]
    assert (declared["declared_by"], declared["count"], declared["verified"]) == ("Salma R.", 1, False)
    canonical = json.dumps(events, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    assert declared["sha256"] == hashlib.sha256(canonical).hexdigest()
    assert result["observations"][0]["code_sha256"] == c.code_sha256


def test_a_foreign_journal_or_contract_is_refused(tmp_path):
    with pytest.raises(BusinessEventError):
        observe([contract(tmp_path)], {"format": "other"})
    with pytest.raises(TypeError):
        observe([{}], journal())

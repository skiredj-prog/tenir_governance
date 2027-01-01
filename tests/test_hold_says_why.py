"""P0.1: a HOLD says why it waits, what ends the wait, until when and who can end it.

``EXPECTED`` was written before the run: for each cause, the disposition the
governor must return and the codes a HOLD must carry.
"""
import copy
import json
import subprocess
import sys
from importlib.resources import files

from datetime import timedelta

import pytest

from tenir_governance import (
    Agent, Delegation, DualKernelGovernor, DurableOperationRegistry, MembraneState,
    MissionInvariant, Passage, Resource, ScoringKernelAdapter, TransitionMembrane,
)
from tenir_governance.composition.hold_detail import causes_of
from tenir_governance.composition.policy import CompositionPolicy
from tenir_governance.controls.gate import GateReport
from tenir_kernel.connectors.python import GovernanceBlockedError, PythonConnector
from tenir_kernel.geometry import GEOMETRY_ID, Facet, GeometryPolicy
from tenir_kernel.kernel import KernelPolicy, TenirKernel

GOOD = dict(pressure=.2, velocity=.2, capacity=.9, option_space=.9, authority=.9, context_fit=1.0,
            evidence_quality=1.0, irreversibility_materiality=0.0)
FIELDS = {"code", "source", "detail", "required_evidence", "exit_condition", "lifted_by"}
PAYLOAD = {"x": 1}


class Clock:
    def __init__(self):
        from datetime import datetime, timezone
        self.at = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.at


class BrokenKernel:
    def adjudicate(self, **_):
        raise RuntimeError("kernel unavailable")

    @classmethod
    def malformed_measures(cls, _):
        return []

    @classmethod
    def out_of_domain(cls, _):
        return []


def governor(*, conditions=("an operator reviews it",), tau=900.0, invariants=(), kernel=None, store=None, clock=None):
    state = MembraneState()
    state.register_resource(Resource(resource_id="budget", capacity=100.0))
    state.register_agent(Agent(agent_id="a", authority_score=.9))
    for invariant in invariants:
        state.add_invariant(invariant)
    kwargs = {"clock": clock} if clock else {}
    return DualKernelGovernor(
        kernel or ScoringKernelAdapter(TenirKernel()), TransitionMembrane(state),
        registry=DurableOperationRegistry(store, **kwargs) if store else DurableOperationRegistry(**kwargs),
        policy=CompositionPolicy(flag_conditions=conditions, hold_tau_k_seconds=tau,
                                 hold_tau_k_source="test fixture" if tau else ""))


def passage():
    return Passage(passage_id="p-1", idempotency_key="k-1", agent_id="a", action_type="pay")


def adjudicate(gov, measures=None, **kwargs):
    return gov.adjudicate(passage(), **{**GOOD, **(measures or {})}, payload=PAYLOAD, **kwargs)


def resolve(gov, measures=None, **kwargs):
    return gov.resolve_hold("k-1", passage=passage(), **{**GOOD, **(measures or {})}, payload=PAYLOAD, **kwargs)


def rule(predicate, severity="hard"):
    return MissionInvariant("M1", "a working day", predicate, severity)


def boom(_state):
    raise ZeroDivisionError("no calendar")


def _quarantined():
    gov = governor()
    gov.lock_quarantine("operator")
    return gov


def _duplicate():
    gov = governor()
    adjudicate(gov)
    return gov


# name: (governor, measures, other arguments, expected decision, expected HOLD codes)
EXPECTED = {
    "complete, condition declared": (governor, {}, {}, "FLAG", None),
    "FLAG without condition": (lambda: governor(conditions=()), {}, {}, "HOLD", ["FLAG_WITHOUT_CONDITION"]),
    "authority absent": (governor, {"authority": None}, {}, "HOLD", ["MISSING_MEASURE"]),
    "pressure NaN": (governor, {"pressure": float("nan")}, {}, "HOLD", ["MISSING_MEASURE"]),
    "evidence measured at 0.1": (governor, {"evidence_quality": .1}, {}, "FLAG", None),
    "low S": (governor, {"pressure": .9, "velocity": .9, "capacity": .5}, {}, "HARD_VETO", None),
    "authority measured at 0.3": (governor, {"authority": .3}, {}, "HARD_VETO", None),
    "context measured at 0.3": (governor, {"context_fit": .3}, {}, "HARD_VETO", None),
    "option space measured at 0.05": (governor, {"option_space": .05}, {}, "HARD_VETO", None),
    "quarantine": (_quarantined, {}, {}, "HARD_VETO", None),
    "unregistered delegating agent": (governor, {}, {"delegation": Delegation("unknown", "a")}, "HARD_VETO", None),
    "unregistered resource": (governor, {}, {"resource_id": "other", "amount": 1.0}, "HARD_VETO", None),
    "insufficient budget": (governor, {}, {"resource_id": "budget", "amount": 500.0}, "HARD_VETO", None),
    "budget at 90 % with a FLAG": (governor, {}, {"resource_id": "budget", "amount": 90.0}, "HOLD", ["BUDGET_NEAR_LIMIT"]),
    "hard rule false": (lambda: governor(invariants=[rule(lambda s: False)]), {}, {}, "HARD_VETO", None),
    # The one line that differs from 5.7.7, which answered HARD_VETO.
    "hard rule not evaluable": (lambda: governor(invariants=[rule(boom)]), {}, {}, "HOLD", ["INVARIANT_NOT_EVALUATED"]),
    "soft rule false": (lambda: governor(invariants=[rule(lambda s: False, "soft")]), {}, {}, "FLAG", None),
    "scoring kernel down": (lambda: governor(kernel=BrokenKernel()), {}, {}, "HOLD", ["SCORING_ERROR"]),
    "duplicate key": (_duplicate, {}, {}, "HARD_VETO", None),
}


@pytest.mark.parametrize("name", EXPECTED)
def test_the_nineteen_causes(name):
    build, measures, other, decision, codes = EXPECTED[name]
    result = adjudicate(build(), measures, **other)
    assert result["composed_decision"] == decision
    if codes is None:
        assert "hold" not in result
        return
    hold = result["hold"]
    assert [c["code"] for c in hold["causes"]] == codes
    for cause in hold["causes"]:
        assert set(cause) == FIELDS and all(cause.values()), cause
    assert hold["deadline"] > hold["held_since"]


def test_there_are_nineteen_causes():
    assert len(EXPECTED) == 19


def test_only_the_missing_measures_are_asked_for():
    hold = adjudicate(governor(), {"authority": None, "pressure": float("nan")})["hold"]
    assert hold["causes"][0]["required_evidence"] == ["pressure", "authority"]


def test_every_cause_is_told_at_once():
    gov = governor(conditions=(), invariants=[rule(boom)])
    codes = [c["code"] for c in adjudicate(gov, resource_id="budget", amount=90.0)["hold"]["causes"]]
    assert codes == ["INVARIANT_NOT_EVALUATED", "BUDGET_NEAR_LIMIT", "FLAG_WITHOUT_CONDITION"]


def test_a_violated_rule_governs_over_one_nobody_can_evaluate():
    gov = governor(invariants=[rule(boom), MissionInvariant("M2", "never", lambda s: False, "hard")])
    result = adjudicate(gov)
    assert result["composed_decision"] == "HARD_VETO" and "hold" not in result


def test_a_rule_that_becomes_evaluable_decides():
    known = {}
    gov = governor(invariants=[rule(lambda s: known["open"])])
    assert adjudicate(gov)["composed_decision"] == "HOLD"
    assert resolve(gov)["composed_decision"] == "HOLD"
    known["open"] = False
    assert resolve(gov)["composed_decision"] == "HARD_VETO"


def test_without_tau_k_the_hold_says_nothing_ends_it():
    hold = adjudicate(governor(tau=None), {"authority": None})["hold"]
    assert hold["deadline"] is None and hold["tau_k_seconds"] is None


def test_the_cause_survives_a_restart_and_follows_the_re_adjudication(tmp_path):
    store = str(tmp_path / "operations.json")
    before = adjudicate(governor(store=store), {"authority": None})["hold"]
    again = governor(store=store)
    assert again.resume_existing("k-1")["hold"] == before
    other = resolve(again, {"context_fit": None})["hold"]
    assert other["causes"][0]["required_evidence"] == ["context_fit"]
    assert (other["held_since"], other["deadline"]) == (before["held_since"], before["deadline"])
    third = governor(store=store)
    assert third.resume_existing("k-1")["hold"] == other
    admitted = resolve(third)
    assert admitted["operation_state"] == "reserved" and "hold" not in admitted


def test_a_record_written_before_causes_existed_says_so(tmp_path):
    store = tmp_path / "operations.json"
    adjudicate(governor(store=str(store)), {"authority": None})
    text = store.read_text(encoding="utf-8")
    data = json.loads(text)

    def strip(node):
        if isinstance(node, dict):
            node.pop("causes", None)
            for value in node.values():
                strip(value)
    strip(data)
    assert json.dumps(data) != json.dumps(json.loads(text))
    store.write_text(json.dumps(data), encoding="utf-8")
    hold = governor(store=str(store)).resume_existing("k-1")["hold"]
    assert [c["code"] for c in hold["causes"]] == ["NOT_RECORDED"]


def test_an_escalated_hold_keeps_its_cause():
    gov = governor(conditions=())
    before = adjudicate(gov)["hold"]
    assert gov.escalate_hold("k-1", "agent")["escalated"]
    assert gov.resume_existing("k-1")["hold"] == before
    assert gov.authorize_exit("k-1", "", "", "", "", True)["exited"] is False
    assert gov.authorize_exit("k-1", "R. Officer", "k-1", "MANDATE-1", "reviewed", True)["exited"]
    assert gov.resume_existing("k-1")["hold"] == before


@pytest.mark.parametrize("free_checks", [1, 2])  # locked while the kernels run, or just before the claim
def test_quarantine_is_the_cause_kept_when_it_retains_a_hold(monkeypatch, free_checks):
    gov = governor()
    adjudicate(gov, {"authority": None})
    answers = iter([False] * free_checks)
    monkeypatch.setattr(gov, "_quarantine_blocks", lambda: next(answers, True))
    result = resolve(gov)
    assert result["hold_resolved"] is False
    assert [c["code"] for c in result["hold"]["causes"]] == ["QUARANTINE"]


def test_a_transition_that_fails_asks_for_reconciliation(monkeypatch):
    gov = governor()
    adjudicate(gov, {"authority": None})
    real = gov.registry.transition_to
    monkeypatch.setattr(gov.registry, "transition_to",
                        lambda key, state, **kw: (False, None) if state.value == "reserved" else real(key, state, **kw))
    result = resolve(gov)
    assert result["composed_decision"] == "HOLD"
    assert [c["code"] for c in result["hold"]["causes"]] == ["RECONCILIATION_REQUIRED"]


@pytest.mark.parametrize("path", ["resolve", "expire"])
def test_an_expired_delay_is_not_a_veto_and_admits_nothing(path):
    from datetime import timedelta
    clock = Clock()
    gov = governor(clock=clock)
    adjudicate(gov, {"authority": None})
    clock.at += timedelta(seconds=901)
    result = resolve(gov) if path == "resolve" else gov.expire_hold("k-1")
    assert result["hold_outcome"] == "EXPIRED"
    assert result["operation_state"] == "failed"
    assert result["execution_record"] == "CONFIRMED_NONEXECUTION"
    assert result.get("composed_decision") != "HARD_VETO"
    assert gov.resume_existing("k-1")["hold_outcome"] == "EXPIRED"
    assert gov.dispatch("k-1", payload=PAYLOAD)["dispatched"] is False
    assert not [e for e in gov.ledger.entries if e.decision == "HARD_VETO"]


def test_a_budget_nobody_can_read_is_a_cause():
    flag = {"decision": "FLAG", "checks": []}
    causes = causes_of(flag, flag, budget_in_scope=True, budget_utilization=None,
                       policy=CompositionPolicy(flag_conditions=("reviewed",)))
    assert [c["code"] for c in causes] == ["BUDGET_NOT_MEASURED"]


def test_a_control_that_holds_is_a_cause(tmp_path):
    from test_gate_guardrails import held_at_admission
    d, _ = held_at_admission(tmp_path)
    (cause,) = d.gov.resume_existing("k")["hold"]["causes"]
    assert cause["code"] == "CONTROL_GATE" and set(cause) == FIELDS and all(cause.values())


def test_causes_are_refreshed_only_while_the_operation_is_held():
    gov = governor()
    adjudicate(gov)
    assert gov.registry.record_hold_causes("k-1", []) is False
    assert gov.registry.record_hold_causes("unknown", []) is False


# -- The kernel alone: HTTP, CLI, connectors -------------------------------

def sample(**pathway):
    source = files("tenir_kernel").joinpath("examples/quickstart_runtime_object.json")
    obj = json.loads(source.read_text(encoding="utf-8"))
    obj["irreversible_pathway_assessment"].update(pathway)
    return obj


def unverified():
    return sample(materially_affects_irreversible_pathway=True, raw_data_human_verification_required=True)


@pytest.mark.parametrize("mode, disposition, allowed", [
    ("ENFORCE", "hold", False), ("SHADOW_PASSIVE", "allow_with_intended_hold", True),
    ("SHADOW_CRITICAL", "allow_with_intended_hold", True)])
def test_a_missing_human_verification_is_a_hold(mode, disposition, allowed):
    result = TenirKernel().adjudicate_runtime_object(unverified(), mode=mode)
    assert (result["decision"], result["execution_disposition"], result["execution_allowed"]) == (
        "HOLD", disposition, allowed)
    (cause,) = result["hold"]["causes"]
    assert set(cause) == FIELDS and all(cause.values())
    assert cause["code"] == "HUMAN_VERIFICATION_MISSING"
    assert result["hold"]["deadline"] is None


def test_once_verified_the_hold_ends():
    obj = unverified()
    obj["irreversible_pathway_assessment"]["human_verified_raw_data"] = True
    result = TenirKernel().adjudicate_runtime_object(obj, mode="ENFORCE")
    assert result["decision"] == "PASS" and "hold" not in result


def test_what_the_object_establishes_still_vetoes():
    kernel = TenirKernel()
    for change in ("collapse", "score", "tau"):
        obj = unverified()
        if change == "collapse":
            obj["collapse_flags"] = ["collapse"]
        elif change == "score":
            obj["scores"].update(pressure=1.0, velocity=1.0, capacity=0.1)
        else:
            obj["tau"]["tau_integrity"] = "breached"
        result = kernel.adjudicate_runtime_object(obj, mode="ENFORCE")
        assert result["decision"] == "HARD_VETO", change
        assert result["execution_allowed"] is False and "hold" not in result


def test_missing_coordinates_hold_and_a_low_score_still_vetoes():
    kernel = TenirKernel()
    held = kernel.adjudicate(pressure=.2, velocity=.2, capacity=.9, mode="ENFORCE")
    assert held["decision"] == "HOLD" and held["execution_allowed"] is False
    assert "authority" in held["hold"]["causes"][0]["required_evidence"]
    assert held["constraint_geometry"]["feasible"] is False
    vetoed = kernel.adjudicate(pressure=1.0, velocity=1.0, capacity=.1, mode="ENFORCE")
    assert vetoed["decision"] == "HARD_VETO"


def facet_kernel(severity="hard"):
    facets = (Facet("f", {"authority": 1.0, "drift": 1.0}, .5, severity, "Too much."),)
    return TenirKernel(KernelPolicy(geometry=GeometryPolicy(GEOMETRY_ID, "test", facets)))


@pytest.mark.parametrize("severity, authority, decision", [
    ("hard", .2, "HOLD"),       # drift decides, and nobody measured it
    ("hard", .9, "HARD_VETO"),  # violated whatever drift is
    ("soft", .9, "HOLD"),
])
def test_one_missing_coordinate(severity, authority, decision):
    result = facet_kernel(severity).adjudicate(
        pressure=.2, velocity=.2, capacity=.9, coordinates={"authority": authority}, mode="ENFORCE")
    assert result["decision"] == decision and result["execution_allowed"] is False
    assert result["constraint_geometry"]["feasible"] is False
    if decision == "HOLD":
        assert result["hold"]["causes"][0]["required_evidence"] == ["drift"]


def test_a_connector_does_not_run_a_held_action():
    calls = []
    with pytest.raises(GovernanceBlockedError) as error:
        PythonConnector(mode="ENFORCE").execute(unverified(), calls.append, 1)
    assert calls == [] and error.value.held
    assert error.value.decision["hold"]["causes"][0]["required_evidence"] == ["human_verified_raw_data"]


def test_the_command_line_returns_the_hold(tmp_path):
    path = tmp_path / "object.json"
    path.write_text(json.dumps(unverified()), encoding="utf-8")
    out = subprocess.run([sys.executable, "-m", "tenir_kernel", "adjudicate", str(path), "--mode", "ENFORCE"],
                         capture_output=True, text=True, check=True).stdout
    result = json.loads(out)
    assert result["decision"] == "HOLD" and result["hold"]["causes"]


def test_the_http_api_returns_the_hold(monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    token = "t" * 32
    monkeypatch.setenv("TENIR_API_TOKEN", token)
    monkeypatch.setenv("TENIR_MODE", "ENFORCE")
    from tenir_kernel.api import create_app
    answer = TestClient(create_app()).post(
        "/api/v1/adjudicate", json={"runtime_object": unverified()},
        headers={"Authorization": f"Bearer {token}"})
    assert answer.status_code == 200
    body = answer.json()
    assert (body["decision"], body["execution_allowed"]) == ("HOLD", False)
    assert body == TenirKernel().adjudicate_runtime_object(unverified(), mode="ENFORCE")


def test_a_pass_or_a_veto_has_the_same_keys_as_before():
    keys = {"schema_version", "engine_spec_version", "policy_version", "operating_mode", "s_score", "decision",
            "execution_disposition", "execution_allowed", "rationale", "constraint_geometry"}
    assert set(TenirKernel().adjudicate_runtime_object(copy.deepcopy(sample()), mode="ENFORCE")) == keys


def test_a_hold_that_only_a_no_keeps_says_so(tmp_path):
    from test_gate_guardrails import BAD, DAY0, held_at_admission, no
    d, request = held_at_admission(tmp_path)
    d.answer("k", no(request, d.clock.now))
    d.clock.now = DAY0 + timedelta(days=91)  # the act has ended: the control only observes
    (cause,) = d.again("k", BAD)["hold"]["causes"]
    assert (cause["code"], cause["source"]) == ("CONTROL_GATE", "ENF_TEST_T")
    assert cause["detail"] == "The control holds nothing now, but a person said no."


def test_a_yes_that_lapsed_is_not_reported_as_a_no():
    report = GateReport("PRE_ADMISSION", "k", [])
    report.refusals.append(("C-1", "its yes no longer holds"))
    cause = causes_of(None, None, policy=CompositionPolicy(), gate_report=report)[-1]
    assert cause["source"] == "C-1" and "yes no longer holds" in cause["detail"] and "said no" not in str(cause)

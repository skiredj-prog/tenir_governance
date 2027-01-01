# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
# This module is an extension on top of KB3 and TENIR 2.0 schema 1.2.
# It is NOT canonical, NOT doctrinal. It carries implementation-level
# governance enforcement authority only.
"""What a HOLD says about itself (5.8 development line).

A HOLD suspends one operation (RFC-0 §4). To be workable it has to say five
things: why the operation waits, what evidence is missing, what ends the wait,
until when, and who can end it. ``causes_of`` states the first three and the
last for every cause that holds at the same time; ``hold_view`` adds the
deadline, read from the record the registry keeps.

Nothing here decides: the decision is ``compose()``, the flag-condition rule
and the control gate. This module only reports what they saw.

``lifted_by`` names a role in the deployment, not a verified identity.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping

from .decisions import Decision
from ..objects.invariant import NotEvaluated

HOLD_FORMAT = "tenir-gov/hold/1"

# Cause codes. Stable: a caller may branch on them.
MISSING_MEASURE = "MISSING_MEASURE"
FLAG_WITHOUT_CONDITION = "FLAG_WITHOUT_CONDITION"
BUDGET_NEAR_LIMIT = "BUDGET_NEAR_LIMIT"
BUDGET_NOT_MEASURED = "BUDGET_NOT_MEASURED"
SCORING_ERROR = "SCORING_ERROR"
MEMBRANE_ERROR = "MEMBRANE_ERROR"
INVARIANT_NOT_EVALUATED = "INVARIANT_NOT_EVALUATED"
CONTROL_GATE = "CONTROL_GATE"
QUARANTINE = "QUARANTINE"
RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
SCORING_HOLD = "SCORING_HOLD"
MEMBRANE_HOLD = "MEMBRANE_HOLD"
OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
OPERATION_IN_PROGRESS = "OPERATION_IN_PROGRESS"
NOT_RECORDED = "NOT_RECORDED"

_AGAIN = "resolve_hold() is called again and "


def cause(code: str, source: str, detail: str, required_evidence: list[str],
          exit_condition: str, lifted_by: str) -> dict[str, Any]:
    return {"code": code, "source": source, "detail": detail,
            "required_evidence": required_evidence,
            "exit_condition": exit_condition, "lifted_by": lifted_by}


def quarantine_cause(detail: str) -> dict[str, Any]:
    return cause(QUARANTINE, "quarantine", detail, ["the authorized release of QUARANTINE_LOCK"],
                 "The quarantine is released, then " + _AGAIN + "admits the operation.",
                 "the authority the deployment's quarantine verifier accepts")


def reconciliation_cause(detail: str) -> dict[str, Any]:
    return cause(RECONCILIATION_REQUIRED, "governor", detail,
                 ["the actual state of the reservation and of the operation record"],
                 "The reservation is reconciled, then " + _AGAIN + "completes.",
                 "the operator of the deployment")


def attempt_cause(other: Any) -> dict[str, Any]:
    """Another attempt at the same business operation is open."""
    if other.state.value in ("dispatching", "unknown"):
        code = OUTCOME_UNKNOWN
        detail = (f"Attempt '{other.idempotency_key}' at the same operation was sent and its outcome "
                  "is not known. Sending again could produce the effect twice.")
    else:
        code = OPERATION_IN_PROGRESS
        detail = f"Attempt '{other.idempotency_key}' at the same operation is still open ({other.state.value})."
    return cause(code, other.idempotency_key, detail,
                 [f"the outcome of attempt '{other.idempotency_key}'"],
                 _AGAIN + "the other attempt is closed without effect. If it had its effect, this one is refused "
                 "when both name the same operation_id.",
                 "whoever can reconcile the other attempt with the provider")


def causes_of(
    scoring: Mapping[str, Any] | None,
    membrane: Mapping[str, Any] | None,
    *,
    scoring_error: str = "",
    membrane_error: str = "",
    budget_in_scope: bool = False,
    budget_utilization: float | None = None,
    policy: Any,
    gate_report: Any = None,
    other_attempt: Any = None,
) -> list[dict[str, Any]]:
    """Every cause that holds this operation, not only the one the rationale names.

    Lifting one of two causes would leave the operation held, so the caller is
    told both at once.
    """
    causes: list[dict[str, Any]] = []
    hold, flag = Decision.HOLD.value, Decision.FLAG.value

    if scoring is None:
        causes.append(cause(
            SCORING_ERROR, "scoring kernel", scoring_error or "no decision returned",
            ["a result of the scoring kernel"],
            "The scoring kernel answers, and " + _AGAIN + "the result admits the operation.",
            "the operator of the deployment"))
    elif scoring["decision"] == hold:
        if scoring.get("insufficient_evidence"):
            causes.append(cause(
                MISSING_MEASURE, "scoring kernel", str(scoring.get("rationale", "")),
                list(scoring.get("unknown_inputs") or ()),
                _AGAIN + "every missing measure is supplied; both kernels then run in full.",
                "whoever can measure the missing input; the caller supplies it"))
        elif scoring.get("hold_causes"):
            causes.extend(scoring["hold_causes"])
        else:
            causes.append(cause(
                SCORING_HOLD, "scoring kernel", str(scoring.get("rationale", "")),
                ["the evidence the rationale names"],
                _AGAIN + "the scoring kernel no longer holds.", "the caller"))

    if membrane is None:
        causes.append(cause(
            MEMBRANE_ERROR, "membrane", membrane_error or "no decision returned",
            ["a result of the membrane"],
            "The membrane answers, and " + _AGAIN + "the result admits the operation.",
            "the operator of the deployment"))
    elif membrane["decision"] == hold:
        checks = [c for c in membrane.get("checks", ()) if c.get("decision") == hold]
        for check in checks:
            if isinstance(check.get("rationale"), NotEvaluated):
                causes.append(cause(
                    INVARIANT_NOT_EVALUATED, str(check["check_id"]), str(check["rationale"]),
                    [f"an evaluation of the hard rule {check['check_id']}"],
                    "The rule can be evaluated, and " + _AGAIN + "it is satisfied. If it is violated, the operation is refused.",
                    "the owner of the rule"))
            else:
                causes.append(cause(
                    MEMBRANE_HOLD, str(check["check_id"]), str(check.get("rationale", "")),
                    ["the evidence the check names"],
                    _AGAIN + "the check no longer holds.", "the caller"))
        if not checks:
            causes.append(cause(
                MEMBRANE_HOLD, "membrane", str(membrane.get("rationale", "")),
                ["the evidence the rationale names"],
                _AGAIN + "the membrane no longer holds.", "the caller"))

    if flag in ((scoring or {}).get("decision"), (membrane or {}).get("decision")):
        threshold = policy.budget_escalation_threshold
        if budget_in_scope and budget_utilization is None:
            causes.append(cause(
                BUDGET_NOT_MEASURED, "composition", "A FLAG stands while the budget use is unknown.",
                ["the current use of the budget"],
                "The budget can be read, and " + _AGAIN + "its use is under the escalation threshold.",
                "the owner of the budget"))
        elif budget_utilization is not None and budget_utilization >= threshold:
            causes.append(cause(
                BUDGET_NEAR_LIMIT, "composition",
                f"A FLAG stands and the budget use would reach {budget_utilization:.0%} (threshold {threshold:.0%}).",
                [f"a budget use under {threshold:.0%}, or measures that raise no FLAG"],
                "Budget is freed or its limit raised, and " + _AGAIN + "its use is under the threshold.",
                "the owner of the budget"))
        if not policy.flag_conditions:
            causes.append(cause(
                FLAG_WITHOUT_CONDITION, "composition policy",
                "A FLAG stands and the policy declares no condition under which it may be admitted.",
                ["at least one flag_conditions entry in the policy"],
                "The policy declares its conditions, and " + _AGAIN + "the FLAG is admitted under them.",
                "the owner of the composition policy"))

    if gate_report is not None:
        for e in gate_report.evaluations:
            if e.enforced:
                causes.append(cause(
                    CONTROL_GATE, e.control_id, f"{e.outcome}: {e.detail or e.error or e.verdict or 'no detail'}",
                    ["an operation that satisfies the rule, or the signed yes of a person the act of the rule admits"],
                    _AGAIN + "the control objects to nothing, or a yes that still holds answers it.",
                    "the person named in approval_requests, when the act of the rule allows one"))
        for control_id, why in gate_report.refusals:
            causes.append(cause(
                CONTROL_GATE, control_id, f"The control holds nothing now, but {why}.",
                ["a signed yes to the request as approval_requests shows it, with every no it has received"],
                "A mandated person signs that yes, and " + _AGAIN + "it still holds.",
                "the person named in approval_requests, when the act of the rule allows one"))
    if other_attempt is not None:
        causes.append(attempt_cause(other_attempt))
    return causes


def deadline_of(hold: Any) -> str | None:
    """ISO deadline, or None when no τ_K is declared or the start is unreadable."""
    if hold is None or not hold.tau_k_seconds or hold.tau_k_seconds <= 0:
        return None
    try:
        return (datetime.fromisoformat(hold.hold_start) + timedelta(seconds=float(hold.tau_k_seconds))).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def hold_view(record: Any) -> dict[str, Any] | None:
    """The HOLD of an operation as the registry keeps it, the same after a restart."""
    hold = getattr(record, "hold_record", None)
    if hold is None:
        return None
    causes = list(hold.causes) or [cause(
        NOT_RECORDED, "registry", "This operation was held before causes were kept with it.",
        ["the evidence named in the ledger entries of the operation"],
        "resolve_hold() is called with complete evidence.", "the caller")]
    return {
        "format": HOLD_FORMAT,
        "causes": causes,
        "held_since": hold.hold_start or None,
        "tau_k_seconds": hold.tau_k_seconds or None,
        "tau_k_source": hold.tau_k_source,
        # None: the policy declares no τ_K, so nothing ends this wait by itself.
        "deadline": deadline_of(hold),
    }

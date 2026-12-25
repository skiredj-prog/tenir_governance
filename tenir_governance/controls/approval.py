"""A mandated person's yes or no to one operation that a gate control holds (5.8 development line).

Until this module, a person could close an operation the gate held, never let it go. REG-ARCH describes
the approval (candidate contract D-05 0.4.3: record, mandate, versions, suspension, consumption) and does
not say how a gate asks for one; this module is that missing side, and nothing more:

1. when a control holds an operation, the runtime writes the REQUEST and keeps it with the operation: which
   operation (its own record, never the caller's description), which control, which version of the rule
   (digest of the gate contract, act included), what the control found or that it could not run, since when
   the operation is held;
2. a person signs a D-05 approval record, yes or no, that answers that request;
3. ``DualKernelGovernor.answer_hold`` receives it, apart from any attempt to admit or to send. The runtime
   checks what only it can know: the record answers a request it made, inside its dates, given after the hold,
   by someone other than the requesting agent, for a control whose contract allows a yes. The deployment's
   ``approval_verifier`` checks who signed and under which mandate (D-05). An accepted answer is kept with the
   operation; every answer is ledgered, accepted or not;
4. admission and dispatch read what was kept. Immediately before the claim, every yes the operation relies on
   is read again, by the runtime then by the verifier, which consumes it.

A person has the last word. A no counts as soon as it is received, whatever its date, and holds the operation even
when the control has stopped objecting. Only a yes to the same request, signed after the no was received, lifts it;
whoever is asked again is shown the earlier answers. Closing the operation is a separate act.

No verifier configured: every answer is refused. The runtime holds no key that could sign one. A yes lifts the
hold of the control it names and nothing else: never a kernel decision, the quarantine, a budget, tau_K, the
ledger check, or another control. It is an authorization with a provenance: it says who authorized what, under
which mandate and why. It does not say that the decision was right, nor that the person understood it.

This is article PA-12 of the REG-ARCH admission policy v0.4-projet, adopted by the owner for the pilot on
2026-12-24. The approval contract D-05 and the gate G-05 are not adopted and no mandate is granted: the
pilot has no verifier and refuses every yes. Written with AI assistance, not reviewed independently.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from dataclasses import asdict, dataclass
from typing import Any, Mapping, Protocol, runtime_checkable

# D-05 0.4.3 record fields the runtime itself reads. The verifier reads the others.
TEXT_FIELDS = ("approval_id", "motive", "approver_principal", "role", "mandate_ref", "operation_fingerprint",
               "attempt_id", "policy_version", "channel", "nonce", "responds_to_hold")
TIME_FIELDS = ("not_before", "expires_at", "decided_at")  # integers: seconds since the epoch, as in D-05


def canonical(value: Any) -> bytes:
    """The canonical form of the D-05 model (sorted keys, compact). Not JCS (RFC 8785): C-21 stays open."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def fingerprint(operation: Mapping[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical(dict(operation))).hexdigest()


def answer_sha256(answer: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical(dict(answer))).hexdigest()


def minor_units(amount: float) -> int | None:
    """The amount in hundredths, as an integer (D-05 ceilings are integers); None when it is not exact."""
    cents = round(float(amount) * 100)
    return cents if abs(float(amount) * 100 - cents) < 1e-6 else None


@dataclass(frozen=True)
class ApprovalRequest:
    """What a person is asked. Built by the runtime from its own record."""

    operation: dict
    operation_fingerprint: str
    attempt_id: str
    control_id: str
    stage: str
    policy_version: str      # digest of the gate contract: rule text, control code, act
    act_id: str
    rule_text: str
    found: dict              # the control's answer for this operation; an error means the rule was not checked
    hold_ref: str            # changes with what was found: a yes to one finding does not answer another
    held_at: int | None      # None: the operation's record does not say
    allowed: bool
    role: str = ""
    max_validity_hours: int = 0
    why_not: str = ""
    ask: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ApprovalVerdict:
    """The verifier's answer. ``refusal`` is a stable code (D-05 codes when the verifier is D-05's)."""

    accepted: bool
    refusal: str = ""
    mandate: str = ""        # reference and version of the mandate relied on
    valid_until: int = 0
    method: str = ""         # how the signature was verified
    flags: tuple = ()


@runtime_checkable
class ApprovalVerifier(Protocol):
    """What the governor asks of the deployment's verifier. Neither method may raise on a malformed record."""

    def authorize(self, record: Mapping[str, Any], request: ApprovalRequest, at: int) -> ApprovalVerdict:
        """Is this record a valid yes for this request now? Issues an authorization; consumes nothing.

        A person's signed no (decision REFUSED) is answered ``APPROVAL_REFUSED`` once its signature is
        verified, and only then: the runtime records it under that person's name and the operation stays
        held. A person may sign a new yes to the same request once an earlier one has expired, was withdrawn
        or was followed by a no: a verifier that refuses it leaves the operation without human recourse.
        """
        ...

    def engage(self, receipt: Mapping[str, Any], at: int) -> ApprovalVerdict:
        """Called immediately before the claim, with what was kept of the yes: does it still hold? If so it is consumed."""
        ...


def operation_of(record) -> dict:
    """The operation as the runtime recorded it; its amount in hundredths, None when that is not exact.

    Currency is not on the runtime's operation record: it is not here either. A mandate ceiling that names a
    currency therefore refuses (D-05 AV-19), which is the safe side.
    """
    return {"action": record.action_type, "agent": record.agent_id, "target": record.resource_id or "",
            "parameters": {"amount": minor_units(record.amount), "payload_sha256": record.payload_hash}}


def request_for(contract, record, evaluation) -> ApprovalRequest:
    """The request for one control that holds one operation; it says why when no yes is possible."""
    operation, held_at = operation_of(record), _held_at(record)
    says = contract.contract.get("human_approval") or {
        "allowed": False, "why": f"contract {contract.contract_version} does not say whether a person may approve",
        "ask": "the admission authority"}
    if operation["parameters"]["amount"] is None or held_at is None:
        says = {"allowed": False, "ask": "whoever requested this operation, for a new one",
                "why": "its amount is not a whole number of hundredths, so no record can name it exactly" if held_at is not None
                else "its record, written by 5.7.7 or earlier, does not say since when it waits"}
    found = {"outcome": evaluation.outcome, "error": evaluation.error or "",
             "lines": [dict(line) for line in evaluation.candidate_lines]}
    reference = hashlib.sha256(canonical([contract.control_id, contract.stage, contract.contract_sha256,
                                          record.idempotency_key, found])).hexdigest()
    return ApprovalRequest(
        operation=operation, operation_fingerprint=fingerprint(operation), attempt_id=record.idempotency_key,
        control_id=contract.control_id, stage=contract.stage, policy_version=contract.contract_sha256,
        act_id=contract.enforce_act_id, rule_text=contract.contract["source"]["rule_text"], found=found,
        hold_ref=f"HOLD:{contract.control_id}:{reference[:32]}", held_at=held_at, allowed=bool(says["allowed"]),
        role=says.get("role", ""), max_validity_hours=int(says.get("max_validity_hours", 0)),
        why_not=says.get("why", ""), ask=says.get("ask", ""))


def _held_at(record) -> int | None:
    """Since when the operation waits: its HOLD, or its reservation when the gate refuses the dispatch."""
    if record.hold_record is not None and record.state.value in ("hold", "escalated"):
        at = record.hold_record.hold_start
    else:  # a record written by 5.7.7 or earlier has no history
        at = next((s["at"] for s in reversed(record.state_history) if s["state"] == record.state.value), "")
    return int(datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()) if at else None


def readable(answer: Any) -> dict | None:
    """The runtime's own copy of a record, as a signature covers it; None for anything else."""
    try:
        return json.loads(canonical(dict(answer)))
    except (TypeError, ValueError, RecursionError):
        return None


def runtime_refusal(answer: dict | None, request: ApprovalRequest | None, at: int) -> str:
    """The checks the runtime does not delegate; "" when they all hold. ``request`` None: it asked no such thing."""
    if answer is None or any(not isinstance(answer.get(n), str) or not answer[n].strip() for n in TEXT_FIELDS):
        return "APPROVAL_RECORD_INCOMPLETE"
    if any(isinstance(answer.get(n), bool) or not isinstance(answer.get(n), int) for n in TIME_FIELDS):
        return "APPROVAL_RECORD_INCOMPLETE"
    if answer.get("decision") not in ("APPROVED", "REFUSED"):
        return "APPROVAL_RECORD_INCOMPLETE"
    if request is None or (
            answer["attempt_id"], answer["policy_version"], answer["responds_to_hold"], answer["operation_fingerprint"]) != (
            request.attempt_id, request.policy_version, request.hold_ref, request.operation_fingerprint):
        return "APPROVAL_SCOPE_MISMATCH"
    if not request.allowed:
        return "NO_APPROVAL_FOR_THIS_RULE"
    if answer["role"] != request.role:
        return "APPROVAL_ROLE_NOT_ADMITTED"
    if answer["approver_principal"] == request.operation["agent"]:
        return "APPROVER_IS_THE_REQUESTER"
    if answer["decision"] == "REFUSED":
        return ""  # a no only holds: it does not lapse, and a clock that is off does not undo it
    if answer["decided_at"] <= request.held_at:
        return "APPROVAL_PREDATES_HOLD"
    if answer["decided_at"] > at:
        return "APPROVAL_DECIDED_AFTER_USE"
    if answer["expires_at"] - answer["decided_at"] > request.max_validity_hours * 3600:
        return "APPROVAL_VALIDITY_TOO_LONG"
    if not answer["not_before"] <= at < answer["expires_at"]:
        return "APPROVAL_EXPIRED"
    return ""


def receipt(answer: Mapping[str, Any], request: ApprovalRequest, verdict: ApprovalVerdict | None, at: int) -> dict:
    """What is kept of an accepted answer: the request, who answered what, under which mandate, why, when, verified how.

    A no has no verdict: its signature is verified, its mandate is the one it states. A yes counts from its date, a no
    from its reception: a signer's clock that runs slow does not let the operation go.
    """
    said_yes = answer["decision"] == "APPROVED"
    return {
        **request.to_dict(), "approval_id": answer["approval_id"], "decision": answer["decision"],
        "approver": answer["approver_principal"], "mandate": verdict.mandate if said_yes else answer["mandate_ref"],
        "motive": answer["motive"], "decided_at": answer["decided_at"], "counts_from": answer["decided_at"] if said_yes else at,
        "valid_until": min(answer["expires_at"], verdict.valid_until) if said_yes else 0, "received_at": at,
        "method": verdict.method if said_yes else "verified", "flags": list(verdict.flags) if said_yes else [],
        "record_sha256": answer_sha256(answer),
    }


def last_word(record, hold_ref: str) -> dict | None:
    """The answer that counts for one request: the latest (see ``receipt``), a no before a yes at the same second."""
    answers = [a for a in record.approval_answers if a["hold_ref"] == hold_ref]
    return max(reversed(answers), key=lambda a: (a["counts_from"], a["decision"] == "REFUSED"), default=None)


def shown(asked: Mapping[str, Any], record, stands: bool) -> dict:
    """A kept request as a person sees it now: with the answers already given, and whether a yes is still possible."""
    earlier = [{name: a[name] for name in ("approval_id", "decision", "approver", "motive", "decided_at")}
               for a in record.approval_answers if a["hold_ref"] == asked["hold_ref"]]
    changed = {} if stands else {"allowed": False, "ask": "whoever requested this operation, for a new one",
                                 "why_not": "its rule or its content is no longer the one this request names"}
    return {**asked, **changed, "earlier_answers": earlier}


def lapsed(answer: Mapping[str, Any], at: int) -> str:
    """Why this answer does not let the operation go now, as far as the runtime can see alone; "" when it does."""
    if answer["decision"] != "APPROVED":
        return "APPROVAL_REFUSED"
    return "" if at < answer["valid_until"] else "APPROVAL_EXPIRED"


def open_requests(record, lifted=()) -> list[str]:
    """The requests whose last answer must be a yes for this operation to leave.

    Those a yes answered at admission, those a yes lifts now (``lifted``), and those a person said no to: a control
    that has stopped objecting does not undo a person's no.
    """
    refs = [a["hold_ref"] for a in record.approvals] + list(lifted) + [
        a["hold_ref"] for a in record.approval_answers if a["decision"] == "REFUSED"]
    return list(dict.fromkeys(refs))

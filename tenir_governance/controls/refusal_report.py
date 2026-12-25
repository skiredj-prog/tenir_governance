"""What the gate's holds have cost so far, per control (5.8 development line, policy article PA-13).

Read from the decision ledger and the operation registry; nothing is recorded here and nothing here is read by a
verdict. It answers the questions a review of an ENFORCE act asks: how many operations did this control hold, for how
much, how many left after a person's yes, how many otherwise, how many were closed without effect, how many still
wait, which ones and since when, how many times a person said no. The figures the act was granted on stand beside
these counts when the contract carries them. Amounts are the runtime's: it does not record a currency.
"""
from __future__ import annotations

import re
from datetime import datetime

_HELD = re.compile(r"^Control gate (?:PRE_ADMISSION|PRE_DISPATCH): (\S+) evaluated .*enforce mode: (?:dispatch refused|admission held)", re.S)
_NOT_KEPT = re.compile(r"^Hold HOLD:\S+ of (\S+): approval record ")  # before anything a person wrote
_LEFT, _WAITING = {"dispatching", "unknown", "confirmed"}, {"hold", "reserved", "escalated"}


def refusal_report(governor) -> dict[str, dict]:
    entries, now = list(governor.ledger.entries), datetime.fromisoformat(governor._now_iso())
    first: dict[tuple[str, str], datetime] = {}
    not_kept: dict[str, int] = {}
    for entry in entries:
        if entry.kernel == "control" and (m := _HELD.match(entry.rationale)):
            first.setdefault((m.group(1), entry.idempotency_key), datetime.fromisoformat(entry.timestamp))
        elif entry.kernel == "approval" and entry.decision == "REFUSED" and (m := _NOT_KEPT.match(entry.rationale)):
            not_kept[m.group(1)] = not_kept.get(m.group(1), 0) + 1
    said_no = [a["control_id"] for r in governor.registry.all_records() for a in r.approval_answers
               if a["decision"] == "REFUSED"]
    acts = {c.control_id: c.enforce_act for c in governor.control_gate.contracts if c.enforce_act} if governor.control_gate else {}
    report: dict[str, dict] = {}
    for (control, key), since in sorted(first.items()):
        record = governor.registry.get(key)
        line = report.setdefault(control, {
            "operations_held": 0, "amount_held": 0.0, "left_after_a_yes": 0, "left_otherwise": 0,
            "closed_without_effect": 0, "still_waiting": 0, "amount_still_waiting": 0.0,
            "longest_wait_seconds": 0, "waiting": [], "no_given": said_no.count(control),
            "records_not_accepted": not_kept.get(control, 0),
            "announced": (acts.get(control) or {}).get("refusal_cost")})
        amount, state = float(record.amount), record.state.value
        line["operations_held"] += 1
        line["amount_held"] += amount
        if state in _LEFT:
            line["left_after_a_yes" if any(a["control_id"] == control for a in record.approvals) else "left_otherwise"] += 1
        elif state in _WAITING:
            line["still_waiting"] += 1
            line["amount_still_waiting"] += amount
            line["longest_wait_seconds"] = max(line["longest_wait_seconds"], int((now - since).total_seconds()))
            line["waiting"].append({"idempotency_key": key, "since": since.isoformat(), "amount": amount})
        else:
            line["closed_without_effect"] += 1
    return report

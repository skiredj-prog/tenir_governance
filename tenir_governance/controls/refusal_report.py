"""What the gate's holds have cost so far, per control (5.8 development line, policy article PA-13).

Read from the decision ledger and the operation registry; nothing is recorded here and nothing here is read by a
verdict. It answers the questions a review of an ENFORCE act asks: how many operations did this control hold, for how
much, how many left after a person's yes, how many otherwise, how many were closed without effect, how many still
wait and since when, how many times a person said no. Amounts are the runtime's: it does not record a currency.
"""
from __future__ import annotations

import re
from datetime import datetime

_HELD = re.compile(r"^Control gate (?:PRE_ADMISSION|PRE_DISPATCH): (\S+) evaluated .*enforce mode: (?:dispatch refused|admission held)", re.S)
_ANSWER = re.compile(r"^Hold HOLD:\S+ of (\S+): ")  # the start of the entry, before anything a person wrote
_LEFT, _WAITING = {"dispatching", "unknown", "confirmed"}, {"hold", "reserved", "escalated"}


def refusal_report(governor) -> dict[str, dict]:
    entries, now = list(governor.ledger.entries), datetime.fromisoformat(governor._now_iso())
    first: dict[tuple[str, str], datetime] = {}
    answers: dict[tuple[str, str], int] = {}
    for entry in entries:
        if entry.kernel == "control" and (m := _HELD.match(entry.rationale)):
            first.setdefault((m.group(1), entry.idempotency_key), datetime.fromisoformat(entry.timestamp))
        elif entry.kernel == "approval" and (m := _ANSWER.match(entry.rationale)):
            answer = (m.group(1), entry.decision)
            answers[answer] = answers.get(answer, 0) + 1
    report: dict[str, dict] = {}
    for (control, key), since in sorted(first.items()):
        record = governor.registry.get(key)
        line = report.setdefault(control, {
            "operations_held": 0, "amount_held": 0.0, "left_after_a_yes": 0, "left_otherwise": 0,
            "closed_without_effect": 0, "still_waiting": 0, "amount_still_waiting": 0.0,
            "longest_wait_seconds": 0, "no_given": answers.get((control, "DECLINED"), 0),
            "records_not_accepted": answers.get((control, "REFUSED"), 0)})
        amount, state = float(record.amount), record.state.value
        line["operations_held"] += 1
        line["amount_held"] += amount
        if state in _LEFT:
            line["left_after_a_yes" if any(a["control_id"] == control for a in record.approvals) else "left_otherwise"] += 1
        elif state in _WAITING:
            line["still_waiting"] += 1
            line["amount_still_waiting"] += amount
            line["longest_wait_seconds"] = max(line["longest_wait_seconds"], int((now - since).total_seconds()))
        else:
            line["closed_without_effect"] += 1
    return report

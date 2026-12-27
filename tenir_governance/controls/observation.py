"""Observation pass: Studio controls run on a deployment's journal, with declared business events.

5.8 development line, local, not released. Every control read here is a
candidate, whatever act a register holds; its evidence level is NON_ETABLI.

Why it exists. The gate evaluates one candidate operation and keeps only the
lines that carry its key. Most Studio v8 to v10 controls (deadlines, retention,
an owner identified at account opening) are about business events: a notice was
received, an account was opened. The runtime records none of them, so at the
gate these controls see nothing. Here they read the exported journal
(``export_journal``) plus the business events the deployment passes, after the
facts, and every line is returned.

``observe`` takes no governor: it cannot admit, hold, escalate or write to the
ledger. The mode and stage of a contract are not used.

What the caller declares, and the pass does not verify: that the business
events are true, complete, and dated by a clock that agrees with the
runtime's. The result names who declared them, their digest, and the time up
to which they are complete. A deadline is judged against the earlier of that
time and the journal's, so a late feed cannot turn a pending act into a
missing one.

"Nothing observed" is a result of its own (``NOTHING_OBSERVED``): it is never
reported as compliance.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from typing import Any, Iterable

from .gate import GateContract
from .journal import FORMAT, FORMAT_VERSION, OUTCOME_QUERIED, OUTCOME_UNKNOWN

RESULT_FORMAT = "tenir-governance/observation"
RESULT_VERSION = 1
RUNTIME_EVENT_TYPES = frozenset({OUTCOME_UNKNOWN, OUTCOME_QUERIED})
EVENT_FIELDS = frozenset({"type", "subject", "at", "value", "unit", "note", "basis"})
WRITTEN_BY = "business_events"
OBSERVED, NOTHING_OBSERVED, NOT_APPLICABLE, ERROR = "OBSERVED", "NOTHING_OBSERVED", "NOT_APPLICABLE", "ERROR"
_TIME = "%Y-%m-%dT%H:%M:%SZ"


class BusinessEventError(ValueError):
    """A set of business events, or a journal, that the pass refuses to read."""


def _bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _time(text: Any, name: str) -> datetime:
    try:
        return datetime.strptime(text, _TIME)
    except (TypeError, ValueError):
        raise BusinessEventError(f"{name} is not a time YYYY-MM-DDTHH:MM:SSZ: {text!r}") from None


def _checked(events: Iterable[dict], until: datetime) -> list[dict]:
    """The events, each stamped as passed by the caller. An unreadable time is kept: the control reports it."""
    checked = []
    for i, event in enumerate(events):
        if not isinstance(event, dict):
            raise BusinessEventError(f"event {i} is not an object")
        unknown = set(event) - EVENT_FIELDS
        if unknown:
            raise BusinessEventError(f"event {i} has fields the pass does not read: {sorted(unknown)}")
        if not isinstance(event.get("type"), str) or not event["type"]:
            raise BusinessEventError(f"event {i} has no type")
        if event["type"] in RUNTIME_EVENT_TYPES:
            raise BusinessEventError(f"event {i}: only the runtime writes {event['type']}")
        try:
            at = datetime.strptime(event.get("at"), _TIME)
        except (TypeError, ValueError):
            at = None
        if at is not None and at > until:
            raise BusinessEventError(f"event {i} is later than the time up to which the events are declared complete")
        checked.append({**copy.deepcopy(event), "written_by": WRITTEN_BY})
    return checked


def observe(contracts: Iterable[GateContract], journal: dict, *, business_events: Iterable[dict] = (),
            declared_by: str | None = None, complete_until: str | None = None) -> dict:
    """Every contract's control on ``journal`` plus ``business_events``; a report, never a decision.

    ``journal``: what ``export_journal`` returned; it is not modified.
    ``declared_by`` and ``complete_until`` are required with business events: who
    says these events happened, and up to when none is missing.
    """
    contracts = list(contracts)
    if not all(isinstance(c, GateContract) for c in contracts):
        raise TypeError("observe takes GateContract objects (GateContract.load)")
    if not isinstance(journal, dict) or journal.get("format") != FORMAT or journal.get("format_version") != FORMAT_VERSION:
        raise BusinessEventError(f"the journal is not {FORMAT} version {FORMAT_VERSION}")
    events = list(business_events)
    view = copy.deepcopy(journal)
    declared = None
    if events:
        if not isinstance(declared_by, str) or not declared_by.strip():
            raise BusinessEventError("business events need declared_by: who says they happened")
        until = _time(complete_until, "complete_until")
        journal_until = _time(journal.get("events_observed_until"), "the journal's events_observed_until")
        try:
            digest = hashlib.sha256(_bytes(events)).hexdigest()
        except (TypeError, ValueError):
            raise BusinessEventError("the business events are not JSON values") from None
        view["events"] = view.get("events", []) + _checked(events, until)
        view["events_observed_until"] = min(until, journal_until).strftime(_TIME)
        declared = {"declared_by": declared_by, "complete_until": complete_until, "count": len(events),
                    "sha256": digest, "verified": False}
        view["source"] = {**view.get("source", {}), "business_events": declared}
    view_bytes = _bytes(view)
    return {
        "format": RESULT_FORMAT, "format_version": RESULT_VERSION,
        "effect_on_decisions": "NONE",
        "journal_sha256": hashlib.sha256(_bytes(journal)).hexdigest(),
        "view_sha256": hashlib.sha256(view_bytes).hexdigest(),
        "observed_until": view.get("events_observed_until"),
        "business_events": declared,
        "observations": [_observation(c, view_bytes) for c in sorted(contracts, key=lambda c: c.control_id)],
    }


def _observation(contract: GateContract, view_bytes: bytes) -> dict:
    out = {
        "control_id": contract.control_id, "rule_id": contract.rule_id,
        "observation_control": contract.observation_control, "code_sha256": contract.code_sha256,
        "contract_sha256": contract.contract_sha256, "status": ERROR, "verdict": None, "examined": 0,
        "failing": [], "unreadable": [], "to_review": [], "error": None, "detail": "",
        "does_not_cover": list(contract.contract["fidelity"]["does_not_cover"]), "evidence_level": "NON_ETABLI",
    }
    proc, error, detail = contract.run(view_bytes)
    if proc is None:
        return {**out, "error": error, "detail": detail}
    control, error, detail, verdict = contract.read_control(proc.returncode, proc.stdout)
    out["verdict"] = verdict
    out["report_sha256"] = hashlib.sha256(proc.stdout).hexdigest()
    if control is None:
        return {**out, "error": error, "detail": detail}
    status = {"AUCUNE_OBSERVATION": NOTHING_OBSERVED, "SANS_OBJET": NOT_APPLICABLE}.get(verdict, OBSERVED)
    return {**out, "status": status, "examined": control.get("examined", 0),
            **{kind: copy.deepcopy(control[kind]) for kind in ("failing", "unreadable", "to_review")}}

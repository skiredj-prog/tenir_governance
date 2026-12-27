"""Journal export from the runtime's own records (5.8 development line).

Writes the journal read by the controls of the REG Translation Studio:
format ``reg-translation-studio/journal``, version 1 (the Studio's
``interfaces/journal-v1.schema.json``). Up to 5.7.7 such a journal was written
by a scenario script; its timed events (``events``) carried the scenario's
clock, because the runtime timestamped neither its operations nor its queries
to the provider. With candidate requirement X7 both are in the runtime's
records, and this module derives the events from them alone:

* ``OUTCOME_UNKNOWN``: an operation entered state ``unknown`` (the registry's
  ``state_history``, stamped by the runtime clock);
* ``OUTCOME_QUERIED``: the provider was queried about an outcome (a ledger
  entry of kernel ``reconciliation``, one per ``provider.reconcile()`` call,
  whatever the answer).

Times are written ``YYYY-MM-DDTHH:MM:SSZ``, truncated to the second, as the
format requires; a time the runtime cannot normalise is written as recorded,
and a control reads it as unreadable. ``events_observed_until`` is the runtime
clock at the export.

What the export does not contain, and says so:

* provider effects: the runtime does not observe them. ``provider_effects`` is
  what the caller passes (a provider's own record), copied as given;
* ledger entries of other kernels than scoring, membrane and composed: the
  format admits only those three in ``ledger``; the others (reconciliation,
  hold_lifecycle, api, control...) are in ``ledger_other_kernels``. Together
  the two lists are the whole chain, which ``source.ledger_chains_valid``
  reports as verified or not.

An exported journal carries no signature: ``source.signed`` is false.
``seal_journal`` signs the exact bytes of one, apart from it, with the
deployment's receipt keys. Nothing here decides anything.
"""
from __future__ import annotations

import copy
import json
import platform
from dataclasses import asdict
from typing import Any, Iterable

from ..receipts import ReceiptError
from ..runtime_clock import utc_isoformat, whole_second_utc

FORMAT = "reg-translation-studio/journal"
FORMAT_VERSION = 1
FORMAT_1_KERNELS = ("scoring", "membrane", "composed")
OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
OUTCOME_QUERIED = "OUTCOME_QUERIED"


def _instant(text: Any) -> Any:
    try:
        return whole_second_utc(text)
    except (TypeError, ValueError):
        return text


def runtime_events(records: Iterable, ledger_entries: Iterable) -> list[dict]:
    """Timed events derived from runtime records only (see the module docstring)."""
    events = []
    for record in records:
        previous = None
        for step in getattr(record, "state_history", None) or []:
            state = step.get("state") if isinstance(step, dict) else None
            if state == "unknown" and previous != "unknown":
                events.append({
                    "type": OUTCOME_UNKNOWN, "subject": record.idempotency_key,
                    "at": _instant(step.get("at")), "written_by": "runtime",
                    "basis": "registry state history: the operation entered state unknown",
                })
            previous = state
    for entry in ledger_entries:
        if entry.kernel == "reconciliation":
            events.append({
                "type": OUTCOME_QUERIED, "subject": entry.idempotency_key,
                "at": _instant(entry.timestamp), "written_by": "runtime",
                "answer": entry.decision,
                "basis": f"ledger entry {entry.entry_id}: provider queried about the outcome",
            })
    events.sort(key=lambda e: (str(e["at"]), e["type"] != OUTCOME_UNKNOWN, e["subject"]))
    return events


def operation_view(record, deployment: str) -> dict:
    """One operation as the format reads it (the full record, plus the deployment).

    ``flag_conditions_met`` is ``{}`` when nothing was acknowledged (the record
    holds None; the format requires an object): both read as "not acknowledged".
    """
    data = record.to_dict()
    if data.get("flag_conditions_met") is None:
        data["flag_conditions_met"] = {}
    data["deployment"] = deployment
    return data


def ledger_views(entries: Iterable, deployment: str) -> tuple[list[dict], list[dict]]:
    """Split ledger entries into the format's ``ledger`` and ``ledger_other_kernels``."""
    in_format, other = [], []
    for entry in entries:
        data = asdict(entry)
        data["deployment"] = deployment
        (in_format if entry.kernel in FORMAT_1_KERNELS else other).append(data)
    return in_format, other


def export_journal(
    governor,
    *,
    provider_effects: Iterable[dict] = (),
    deployment: str = "deployment",
    synthetic: bool = False,
    scenario: str | None = None,
    title: str | None = None,
) -> dict:
    """The journal of one deployment, from its registry and ledger (see the module docstring)."""
    from .. import __version__

    records = governor.registry.all_records()
    snapshot = copy.deepcopy(governor.ledger)
    entries = list(snapshot.entries)
    chain_valid = bool(snapshot.verify_chain())
    ledger, other = ledger_views(entries, deployment)
    source = {
        "product": "TENIR-Gov", "package": "tenir-governance",
        "runtime_version": __version__, "python_version": platform.python_version(),
        "synthetic": bool(synthetic), "signed": False,
        "ledger_chains_valid": {deployment: chain_valid},
        "event_clock": "runtime clock (X7): registry state history and reconciliation ledger entries",
        "exporter": "tenir_governance.controls.journal",
        "provider_effects": "as passed by the caller; the runtime does not observe provider effects",
    }
    if scenario is not None:
        source["scenario"] = scenario
    if title is not None:
        source["title"] = title
    return {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "source": source,
        "operations": [operation_view(r, deployment) for r in records],
        "provider_effects": [dict(e) for e in provider_effects],
        "ledger": ledger,
        "ledger_other_kernels": other,
        "events": runtime_events(records, entries),
        "events_observed_until": whole_second_utc(utc_isoformat(governor.clock)),
    }


def journal_bytes(journal: dict) -> bytes:
    """The bytes of a journal to keep: their SHA-256 is the ``journal_sha256`` of a seal and of ``observe``."""
    return json.dumps(journal, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def seal_journal(governor, journal: dict) -> dict:
    """Sign ``journal_bytes(journal)`` with the governor's receipt keys, as a document of its own.

    The ledger's hash chain shows an entry changed in place, not a chain cut at
    its end or hashed again, and it does not cover the operations (amounts,
    states) nor the provider's record. The seal covers every byte.
    ``receipts.verify_journal_seal`` checks it without the runtime. It proves
    what the holder of the keys exported and when by the runtime's clock, not
    that the journal was complete or true.
    """
    from .. import __version__

    if governor.receipt_signer is None:
        raise ReceiptError("a journal is sealed with the governor's receipt_signer, and none is configured")
    return governor.receipt_signer.seal(
        journal_bytes(journal), timestamp=utc_isoformat(governor.clock), runtime_version=__version__)

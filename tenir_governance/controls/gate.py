"""Control gate: Translation Studio controls evaluated before admission and dispatch.

5.8 development line, not released. Every control file read here is a
candidate, not admitted (``CANDIDAT_NON_ADMIS``, evidence ``NON_ETABLI``); a
contract may carry an ENFORCE act from 0.4-projet on, never evidence.

What crosses from the Studio to the runtime (gate contract
``reg-translation-studio/contrat-porte/0.5-projet``, or the earlier ``0.4-projet``,
``0.3-projet`` and ``0.2-projet``, schemas in ``schemas/``; 0.2-projet is vendored byte for byte
from the frozen plan, 0.3-projet derives from it):

1. the control file the Studio wrote (marker ``reg-translation-studio/controles``,
   version 3 under 0.2-projet; version 3 or 4, matching the contract's
   ``invocation.kind``, under 0.3-projet and 0.4-projet; 3 to 6 under
   0.5-projet, 5 and 6 in SHADOW only), byte for byte, never rewritten;
2. a gate contract that designates, in that file, the observation control to
   evaluate, the stage (PRE_ADMISSION or PRE_DISPATCH), the mode (SHADOW or
   ENFORCE), fixed arguments, a maximum duration, and the SHA-256 of the file,
   of its PARAMS text and of its SPEC text.

At load (``GateContract.load``) a contract is refused, before any governor is
built, when it fails the schema, when a digest does not match, when the
designated control is absent from the file or is not PARTIELLE (a
NON_OBSERVABLE part is never wired), when the file's identity differs from the
contract's, or when one run on an empty view does not end in a usable verdict.
Who may switch a control to ENFORCE is the admission authority (decision
D-RPC-01; REG-ARCH admission policy v0.4-projet, PA-10, adopted for the pilot). From contract
``0.4-projet`` on, an ENFORCE contract carries that authority's act (holder,
admitted property, the control's code digest, the digest of the same contract
in SHADOW, its "does not cover" word for word, HOLD on error, the SHADOW runs
cited by digest), checked at load. ``ControlGate`` enforces it only when the
deployment's register of acts in force (``admission_register``: act id ->
``act_sha256``) holds that act with the same digest; otherwise the contract
returns to SHADOW and every evaluation says why. An ENFORCE contract without
an act (0.2-projet, 0.3-projet) is refused unless the deployment says
explicitly that it enforces controls nobody has admitted
(``enforce_unadmitted=True``), kept for tests. The act is not a
qualification, and no control ever passes anything.

An act ends. In contract ``0.5-projet`` it carries the dates it takes effect, is
reviewed and ends (90 days at most), and what refusing cost in the SHADOW run it
cites; an act of a 0.4-projet contract takes its end and its review date from the deployment's
register (``act_ends``, ``act_reviews``). Before it takes effect, from its end on, or when it has no end, the
contract is in SHADOW and every evaluation says why; a review date that has passed is
shown and changes nothing. A 0.5-projet contract also says whether a mandated person may
approve an operation this control holds, in which role, for how long, or why not and
whom to ask (``approval``). The cost is never read by a verdict.

At each evaluation the runtime writes a gate view: a journal of format 1 (the
registry's operations; as effects, the engaged operations -- RESERVED,
DISPATCHING, UNKNOWN or CONFIRMED -- then the candidate operation last, with
its payload; the ledger; the runtime's timed events), copies the verified
control bytes next to it, runs them in a separate process
(``python -I -S -B``, bounded time, minimal environment) and reads the report.
Only the report's lines that carry the candidate's idempotency key decide: a
failing or unreadable line gives HOLD, a line to review gives the contract's
``to_review`` outcome (ESCALATE or HOLD), no line gives NO_OBJECTION. Any
error -- timeout, crash, output that is not the expected report, a verdict the
gate does not know, an exit code that does not match the verdict -- gives
HOLD. The outcome can only take permission away: the governor applies it in
ENFORCE mode only, and never to soften a decision.

Declared limits: process isolation only (no network or file-system sandbox);
the gate view is a snapshot, not linearized with concurrent admissions; the
effects in the view are the runtime's engaged operations, not effects
observed at a provider; the gate view and the ledger copy cost O(N) per
evaluation.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from importlib.resources import files
from typing import Any, Iterable

from ..runtime_clock import utc_isoformat, whole_second_utc
from .journal import FORMAT, FORMAT_VERSION, ledger_views, operation_view, runtime_events

CONTRACT_VERSION = "0.5-projet"
CONTRACT_SCHEMA = "contrat-porte-0.5-projet.schema.json"
# Each contract version the gate reads, with its schema and the Studio SPEC
# versions it may bind. 0.2-projet stays readable for the contracts already
# written; 0.3-projet adds SPEC version 4 (Translation Studio v8).
CONTRACT_SCHEMAS = {
    "0.2-projet": ("contrat-porte-0.2-projet.schema.json", (3,)),
    "0.3-projet": ("contrat-porte-0.3-projet.schema.json", (3, 4)),
    "0.4-projet": ("contrat-porte-0.4-projet.schema.json", (3, 4)),
    "0.5-projet": ("contrat-porte-0.5-projet.schema.json", (3, 4, 5, 6)),
}
# 0.4-projet adds the ENFORCE act (REG-ARCH admission policy, PA-10): an
# ENFORCE contract carries the act of the admission authority, and
# the gate applies it only when the deployment's register of acts holds that
# act with the same digest. See ControlGate.
# 0.5-projet adds the three guard-rails of the admission policy v0.4-projet: the act carries its
# effective, review and end dates (PA-10) and the cost of refusing (PA-13); the contract says whether
# a mandated person may approve an operation the control holds (PA-12, see approval.py).
ACT_FORMAT = "reg-arch/acte-enforce/0.2-projet"
# SPEC 5 and 6 (Translation Studio v9 and v10) read business events the runtime does not record; at
# the gate they see nothing. 0.5-projet reads them in SHADOW only and refuses ENFORCE at load
# (SHADOW_ONLY). Provisional: the SPEC version stands in for the real criterion, the nature of the
# rule (obligation, recommendation, faculty). ``observation`` runs them on the whole journal.
SHADOW_ONLY_SPECS = (5, 6)
LONGEST_ACT_DAYS = 90  # PA-10, for the acts that do not name their policy's; the 0.5 schema has the same maximum
CANDIDATE_ADMISSION = {"status": "CANDIDAT_NON_ADMIS", "admitted_by": None,
                       "evidence_level": "NON_ETABLI", "enforce_act": None}
STUDIO_MARKER = "reg-translation-studio/controles"
STUDIO_VERSION = 3  # the version of contract 0.2-projet; see CONTRACT_SCHEMAS
REPORT_FORMAT = "reg-translation-studio/essai"
REPORT_VERSION = 2
VIEW = "reg-translation-studio/journal/1+vue-de-porte"
PRE_ADMISSION, PRE_DISPATCH = "PRE_ADMISSION", "PRE_DISPATCH"
SHADOW, ENFORCE = "SHADOW", "ENFORCE"
NO_OBJECTION, HOLD, ESCALATE = "NO_OBJECTION", "HOLD", "ESCALATE"
ENGAGED_STATES = ("reserved", "dispatching", "unknown", "confirmed")
# Exit codes of a Studio control file, by overall verdict; any other verdict exits 2.
EXIT_BY_VERDICT = {"ECART_OBSERVE": 1, "AUCUN_ECART_OBSERVE": 0, "SANS_OBJET": 3}
# Verdicts of the designated control after which the candidate's lines decide.
# Any other (JOURNAL_ILLISIBLE, A_COMPLETER, NON_OBSERVABLE, unknown) holds.
READ_VERDICTS = frozenset({
    "ECART_OBSERVE", "LECTURE_INCOMPLETE", "A_EXAMINER", "AUCUNE_OBSERVATION",
    "AUCUN_ECART_OBSERVE", "SANS_OBJET",
})
# Verdicts a run on an empty view may end in, at load.
EMPTY_VIEW_VERDICTS = frozenset({"AUCUNE_OBSERVATION", "SANS_OBJET", "AUCUN_ECART_OBSERVE"})
_PARAMS_RE = re.compile(r"^PARAMS = json\.loads\(r'''(.*?)'''\)$", re.M | re.S)
_SPEC_RE = re.compile(r"^SPEC = json\.loads\(r'''(.*?)'''\)$", re.M | re.S)


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def subject_sha256(contract: dict) -> str:
    """The digest an ENFORCE act binds: the same contract in SHADOW, not admitted.

    The SHADOW contract that was run before the act (PA-10, CH-7) and the
    ENFORCE contract that carries the act have the same subject.
    """
    subject = copy.deepcopy(contract)
    subject["mode"] = SHADOW
    subject["admission"] = dict(CANDIDATE_ADMISSION)
    return _sha256(_canonical(subject))


def act_sha256(act: dict) -> str:
    """The digest of an ENFORCE act, as a register of acts records it (canonical JSON)."""
    return _sha256(_canonical(act))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _instant(text: str) -> datetime:
    """A date with its time zone. Anything else is refused at load, not discovered at an evaluation."""
    try:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise ContractError("ACT_DATES", f"unreadable date {text!r}") from exc
    if at.tzinfo is None:
        raise ContractError("ACT_DATES", f"the date {text!r} names no time zone")
    return at


def _check_act_length(start: str, end: str, longest: int) -> None:
    if not timedelta(0) < _instant(end) - _instant(start) <= timedelta(days=longest):
        raise ContractError("ACT_DATES", f"an act ends after it starts, {longest} days later at most")


def _check_act_dates(act: dict) -> None:
    """PA-10: decided, then effective, then reviewed, then ended, within the policy's longest duration."""
    decided, effective, review, end = (_instant(act[k]) for k in ("decided_at", "effective_at", "review_at", "expires_at"))
    if not decided <= effective < review < end:
        raise ContractError("ACT_DATES", "the act's dates must follow each other: decided, effective, review, end")
    _check_act_length(act["effective_at"], act["expires_at"], act["policy"]["max_duration_days"])


def _check_refusal_cost(act: dict) -> None:
    """PA-13: the numbers on the card hold together and come from a SHADOW run the act cites.

    Read here, at load, and nowhere else: the cost never enters a verdict.
    """
    cost = act["refusal_cost"]
    if cost["source"] not in act["shadow_results"]:
        raise ContractError("ACT_COST", "the cost of refusing comes from a run the act does not cite")
    wrongly = cost["held_wrongly"]
    if (cost["operations_held"] > cost["operations_seen"] or cost["amount_held"] > cost["amount_seen"]
            or (wrongly["known"] and (wrongly["operations"] > cost["operations_held"]
                                      or wrongly["amount"] > cost["amount_held"]))):
        raise ContractError("ACT_COST", "the numbers of the cost of refusing contradict each other")
    renewed = act["renews"]
    if renewed and (renewed["act_id"] == act["act_id"] or renewed["cost_source_sha256"] == cost["source"]["sha256"]):
        raise ContractError("ACT_COST", "an act that renews another one is a new act, with a cost computed again (PA-10, 5)")


class ContractError(ValueError):
    """A gate contract or a control file refused at load. ``code`` says why."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def studio_parts(text: str) -> tuple[str, str]:
    """The PARAMS and SPEC JSON texts of a Studio control file, as written."""
    params = _PARAMS_RE.findall(text)
    spec = _SPEC_RE.findall(text)
    if len(params) != 1 or len(spec) != 1:
        raise ContractError("STUDIO_FORMAT", "the file does not hold exactly one PARAMS and one SPEC block")
    return params[0], spec[0]


def contract_schema(version: str = CONTRACT_VERSION) -> dict:
    name = CONTRACT_SCHEMAS[version][0]
    return json.loads(files("tenir_governance.controls").joinpath("schemas").joinpath(name)
                      .read_text(encoding="utf-8"))


def empty_view(stage: str = PRE_ADMISSION) -> dict:
    """A gate view with nothing in it, for the run at load."""
    from .. import __version__

    return {
        "format": FORMAT, "format_version": FORMAT_VERSION,
        "source": {"product": "TENIR-Gov", "runtime_version": __version__, "synthetic": True,
                   "signed": False, "ledger_chains_valid": {"porte": True}, "view": VIEW,
                   "stage": stage, "note": "empty view, run once when the contract is loaded"},
        "operations": [], "provider_effects": [], "ledger": [], "events": [],
    }


def build_view(governor, candidate: dict, stage: str) -> dict:
    """The gate view for one candidate operation (see the module docstring)."""
    from .. import __version__

    records = governor.registry.all_records()
    snapshot = copy.deepcopy(governor.ledger)
    entries = list(snapshot.entries)
    key = candidate["idempotency_key"]
    ledger, other = ledger_views(entries, "porte")
    effects = [
        {"idempotency_key": r.idempotency_key, "provider_reference": "porte:engagee:" + r.idempotency_key,
         "action_type": r.action_type, "agent_id": r.agent_id, "amount": r.amount, "payload": None,
         "payload_hash": r.payload_hash, "engaged_state": r.state.value}
        for r in records
        if r.idempotency_key != key and r.state.value in ENGAGED_STATES
    ]
    for entry in other:  # what persons were asked and answered is read by the governor, never by a control (PA-12, PA-13)
        if entry["kernel"] == "approval":
            entry["rationale"] = "withheld from the controls: an answer to a request of the gate"
    operations = [operation_view(r, "porte") for r in records]
    for operation in operations:
        for name in ("approval_requests", "approval_answers", "approvals"):
            del operation[name]
    effects.append({
        "idempotency_key": key, "provider_reference": "porte:candidate:" + key,
        "action_type": candidate["action_type"], "agent_id": candidate["agent_id"],
        "amount": candidate["amount"], "payload": candidate.get("payload"),
        "payload_hash": candidate["payload_hash"], "candidate": True,
    })
    return {
        "format": FORMAT, "format_version": FORMAT_VERSION,
        "source": {
            "product": "TENIR-Gov", "package": "tenir-governance", "runtime_version": __version__,
            "synthetic": False, "signed": False,
            "ledger_chains_valid": {"porte": bool(snapshot.verify_chain())},
            "view": VIEW, "stage": stage, "candidate": key,
            "note": ("built by the runtime at the gate: the effects listed are the runtime's engaged "
                     "operations and the candidate, not effects observed at a provider"),
        },
        "operations": operations,
        "provider_effects": effects,
        "ledger": ledger,
        "ledger_other_kernels": other,
        "events": runtime_events(records, entries),
        "events_observed_until": whole_second_utc(utc_isoformat(governor.clock)),
    }


def _minimal_environment() -> dict:
    # -I already ignores PYTHON* variables; keep only what Windows needs to start.
    return {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}


@dataclass
class GateEvaluation:
    """One control evaluated for one candidate operation at one stage."""

    control_id: str
    stage: str
    mode: str
    observation_control: str
    outcome: str
    verdict: str | None = None
    exit_code: int | None = None
    candidate_lines: list = field(default_factory=list)
    lines_for_other_keys: int = 0
    error: str | None = None
    detail: str = ""
    duration_ms: int = 0
    view_sha256: str = ""
    report_sha256: str = ""
    code_sha256: str = ""
    contract_sha256: str = ""
    profile_id: str = ""
    rule_id: str = ""
    enforce_act_id: str = ""
    demoted: str = ""
    act_ends: str = ""      # end date of the act this evaluation was enforced under
    act_reviewed: bool = True  # False: an older act, whose review date the deployment did not give
    review_due: str = ""    # the act's review date, once it is past
    lifted_by: str = ""     # approval_id of the person's yes that lifted this hold (PA-12)

    @property
    def enforced(self) -> bool:
        """True when this evaluation takes permission away (ENFORCE, not NO_OBJECTION, not lifted by a yes)."""
        return self.mode == ENFORCE and self.outcome != NO_OBJECTION and not self.lifted_by

    def to_dict(self) -> dict:
        return {
            "control_id": self.control_id, "stage": self.stage, "mode": self.mode,
            "observation_control": self.observation_control, "outcome": self.outcome,
            "enforced": self.enforced, "verdict": self.verdict, "exit_code": self.exit_code,
            "candidate_lines": list(self.candidate_lines),
            "lines_for_other_keys": self.lines_for_other_keys,
            "error": self.error, "detail": self.detail, "duration_ms": self.duration_ms,
            "view_sha256": self.view_sha256, "report_sha256": self.report_sha256,
            "code_sha256": self.code_sha256, "contract_sha256": self.contract_sha256,
            "profile_id": self.profile_id, "rule_id": self.rule_id,
            "enforce_act_id": self.enforce_act_id, "demoted": self.demoted, "act_ends": self.act_ends,
            "review_due": self.review_due, "lifted_by": self.lifted_by,
        }

    def rationale(self) -> str:
        lines = ", ".join(f"{l['kind']} {l['code']}" for l in self.candidate_lines) or "none"
        if self.mode == SHADOW and self.demoted:
            effect = f"shadow mode (ENFORCE contract returned to SHADOW: {self.demoted}): the decision is not changed"
        elif self.mode == SHADOW:
            effect = "shadow mode: the decision is not changed"
        elif self.outcome == NO_OBJECTION:
            effect = "enforce mode: no objection"
        elif self.stage == PRE_DISPATCH:
            effect = "enforce mode: dispatch refused, the operation stays reserved"
        elif self.outcome == ESCALATE:
            effect = "enforce mode: admission held, escalation requested"
        else:
            effect = "enforce mode: admission held"
        error = f" Error {self.error}: {self.detail}." if self.error else ""
        return (
            f"Control gate {self.stage}: {self.control_id} evaluated {self.observation_control} "
            f"(Studio profile {self.profile_id}, rule {self.rule_id}, code sha256 {self.code_sha256[:16]}, "
            f"contract sha256 {self.contract_sha256[:16]}); verdict {self.verdict}; candidate lines: {lines}; "
            f"outcome {self.outcome}; {effect}.{error} View sha256 {self.view_sha256[:16]}, "
            f"report sha256 {self.report_sha256[:16] or '-'}. {self.standing()}"
        )

    def standing(self) -> str:
        if self.mode == ENFORCE and self.enforce_act_id:
            due = f" Its review has been due since {self.review_due}." if self.review_due else ""
            due = due or ("" if self.act_reviewed else " The deployment gave no review date for this act.")
            return (f"Enforced under act {self.enforce_act_id} of the admission authority, until {self.act_ends}; "
                    f"not a qualification, not evidence of conformance.{due}")
        return "Candidate control, not admitted."


@dataclass
class GateReport:
    """Every control evaluated at one stage for one candidate."""

    stage: str
    idempotency_key: str
    evaluations: list[GateEvaluation]
    # Read by the governor from what persons answered (approval.py):
    lifted: list = field(default_factory=list)    # the yes answers that lift a hold of this run
    refusals: list = field(default_factory=list)  # (control, why): it holds nothing now, but the last answer is not a yes
    requests: list = field(default_factory=list)  # what a person can still be asked

    @property
    def restricts(self) -> bool:
        return any(e.enforced for e in self.evaluations) or bool(self.refusals)

    @property
    def escalation_requested(self) -> bool:
        return any(e.enforced and e.outcome == ESCALATE for e in self.evaluations)

    def as_list(self) -> list[dict]:
        return [e.to_dict() for e in self.evaluations]

    def _holding(self) -> str:
        return ", ".join([f"{e.control_id} {e.outcome}" for e in self.evaluations if e.enforced]
                         + [f"{control_id} ({why})" for control_id, why in self.refusals])

    def hold_rationale(self) -> str:
        names = self._holding()
        text = f"Control gate ({self.stage}, enforce mode) holds the admission: {names}."
        if self.escalation_requested:
            text += " Escalation requested; escalating stays an operator act (escalate_hold)."
        return text + " Candidate controls, not admitted."

    def dispatch_refusal(self) -> str:
        return (f"Control gate ({self.stage}, enforce mode) refuses the dispatch: {self._holding()}. "
                "No claim, no effect; the operation stays reserved. Candidate controls, not admitted.")


class GateContract:
    """A gate contract and the Studio control file it designates, verified at load."""

    def __init__(self, contract: dict, contract_bytes: bytes, code: bytes, params: dict, spec: dict):
        self.contract = contract
        self.contract_sha256 = _sha256(contract_bytes)
        self.code = code
        self.code_sha256 = _sha256(code)
        self.params = params
        self.spec = spec
        source, invocation = contract["source"], contract["invocation"]
        self.control_id = contract["control_id"]
        self.stage = contract["stage"]
        self.mode = contract["mode"]
        self.observation_control = source["observation_control"]
        self.profile_id = source["studio_profile_id"]
        self.rule_id = source["rule_id"]
        self.args = list(invocation["args"])
        self.max_duration_ms = int(invocation["max_duration_ms"])
        self.to_review = contract["line_mapping"]["to_review"]
        self.contract_version = contract["contract_version"]
        self.enforce_act = contract["admission"].get("enforce_act")
        self.subject_sha256 = subject_sha256(contract)
        self.act_sha256 = act_sha256(self.enforce_act) if self.enforce_act else ""
        self.enforce_act_id = ""  # set by ControlGate when the register holds the act
        self.demoted = ""         # set by ControlGate when an ENFORCE contract returns to SHADOW
        act = self.enforce_act or {}  # dates of the act; 0.4-projet acts have none, the register gives their end
        self.act_effective_at = act.get("effective_at", "")
        self.act_review_at = act.get("review_at", "")
        self.act_ends = act.get("expires_at", "")
        self.review_due = ""

    @classmethod
    def load(cls, contract_path: str, control_path: str) -> "GateContract":
        try:
            with open(contract_path, "rb") as stream:
                contract_bytes = stream.read()
            contract = json.loads(contract_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ContractError("CONTRACT_UNREADABLE", f"{type(exc).__name__}: {exc}") from None
        try:
            with open(control_path, "rb") as stream:
                code = stream.read()
        except OSError as exc:
            raise ContractError("CONTROL_UNREADABLE", f"{type(exc).__name__}: {exc}") from None
        return cls.from_bytes(contract_bytes, code)

    @classmethod
    def from_bytes(cls, contract_bytes: bytes, code: bytes) -> "GateContract":
        from jsonschema import Draft202012Validator

        try:
            contract = json.loads(contract_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ContractError("CONTRACT_UNREADABLE", f"{type(exc).__name__}: {exc}") from None
        version = contract.get("contract_version") if isinstance(contract, dict) else None
        if version not in CONTRACT_SCHEMAS:
            raise ContractError("CONTRACT_SCHEMA", f"/contract_version: {version!r} is not one of {sorted(CONTRACT_SCHEMAS)}")
        declared_spec = contract["source"].get("studio_spec_version") if isinstance(contract.get("source"), dict) else None
        if declared_spec in SHADOW_ONLY_SPECS and declared_spec in CONTRACT_SCHEMAS[version][1] and contract.get("mode") == ENFORCE:  # before the schema, for a code of its own
            raise ContractError("SHADOW_ONLY", f"a SPEC {declared_spec} control file is read in SHADOW only (provisional limit)")
        errors = sorted(Draft202012Validator(contract_schema(version)).iter_errors(contract),
                        key=lambda e: [str(p) for p in e.absolute_path])
        if errors:
            first = errors[0]
            where = "/" + "/".join(str(p) for p in first.absolute_path)
            raise ContractError("CONTRACT_SCHEMA", f"{where}: {first.message}")
        source, binding = contract["source"], contract["binding"]
        if _sha256(code) != binding["code_sha256"]:
            raise ContractError("CODE_SHA256", "the control file does not have the digest the contract binds")
        try:
            text = code.decode("utf-8")
        except UnicodeDecodeError:
            raise ContractError("STUDIO_FORMAT", "the control file is not UTF-8") from None
        params_text, spec_text = studio_parts(text)
        if _sha256(params_text.encode("utf-8")) != binding["params_sha256"]:
            raise ContractError("PARAMS_SHA256", "the PARAMS text does not have the digest the contract binds")
        if _sha256(spec_text.encode("utf-8")) != binding["spec_sha256"]:
            raise ContractError("SPEC_SHA256", "the SPEC text does not have the digest the contract binds")
        try:
            params, spec = json.loads(params_text), json.loads(spec_text)
        except ValueError:
            raise ContractError("STUDIO_FORMAT", "PARAMS or SPEC is not JSON") from None
        if not isinstance(params, dict) or not isinstance(spec, dict):
            raise ContractError("STUDIO_FORMAT", "PARAMS and SPEC must be JSON objects")
        allowed = CONTRACT_SCHEMAS[version][1]
        if spec.get("marker") != STUDIO_MARKER or spec.get("version") not in allowed:
            raise ContractError("STUDIO_FORMAT", f"SPEC is not a reg-translation-studio/controles version in {list(allowed)}")
        if spec.get("version") != source["studio_spec_version"]:
            raise ContractError("STUDIO_FORMAT", "SPEC version differs from source.studio_spec_version")
        if params.get("profile_id") != source["studio_profile_id"]:
            raise ContractError("PROFILE_MISMATCH", "PARAMS.profile_id differs from source.studio_profile_id")
        if params.get("rule_id") != source["rule_id"] or params.get("rule_text_sha256") != source["rule_text_sha256"]:
            raise ContractError("RULE_MISMATCH", "the file's rule differs from the contract's")
        if _sha256(source["rule_text"].encode("utf-8")) != source["rule_text_sha256"]:
            raise ContractError("RULE_TEXT_SHA256", "source.rule_text does not have the digest it declares")
        if params.get("status") != "CANDIDAT_NON_ADMIS":
            raise ContractError("STUDIO_STATUS", "the file does not say CANDIDAT_NON_ADMIS")
        controls = params.get("controls") if isinstance(params.get("controls"), list) else []
        named = [c for c in controls if isinstance(c, dict) and c.get("id") == source["observation_control"]]
        if len(named) != 1:
            raise ContractError("CONTROL_ABSENT", f"{source['observation_control']} is not exactly once in PARAMS.controls")
        fidelity = ((spec.get("controls") or {}).get(source["observation_control"]) or {}).get("fidelity")
        if fidelity == "NON_OBSERVABLE":
            raise ContractError("CONTROL_NOT_OBSERVABLE", f"{source['observation_control']} is NON_OBSERVABLE: never wired")
        if fidelity != "PARTIELLE":
            raise ContractError("CONTROL_FIDELITY", f"{source['observation_control']} has fidelity {fidelity!r}, not PARTIELLE")
        if named[0].get("from") != source["candidate_property"]:
            raise ContractError("PROPERTY_MISMATCH", "the control's candidate property differs from the contract's")
        if named[0].get("source") != source["origin"]:
            raise ContractError("ORIGIN_MISMATCH", "the control's origin differs from the contract's")
        outcomes = set(contract["outcomes"])
        mapped = {contract["line_mapping"][k] for k in ("failing", "unreadable", "to_review", "none")}
        if not mapped <= outcomes:
            raise ContractError("CONTRACT_INCONSISTENT", f"line_mapping uses outcomes the contract does not declare: {sorted(mapped - outcomes)}")
        act = contract["admission"].get("enforce_act")
        if act is not None:
            ctl = act["control"]
            if ctl["control_id"] != contract["control_id"] or ctl["stage"] != contract["stage"]:
                raise ContractError("ACT_SUBJECT", "the act names another control or stage")
            if act["property"]["candidate_property"] != source["candidate_property"]:
                raise ContractError("ACT_SUBJECT", "the act names another candidate property")
            if ctl["code_sha256"] != binding["code_sha256"]:
                raise ContractError("ACT_SUBJECT", "the act binds another control file")
            if act["subject_sha256"] != subject_sha256(contract):
                raise ContractError("ACT_SUBJECT", "the act binds another contract (subject digest differs)")
            if act["holder"]["name"] != contract["admission"]["admitted_by"]:
                raise ContractError("ACT_HOLDER", "admission.admitted_by differs from the act's holder")
            if act["does_not_cover"] != contract["fidelity"]["does_not_cover"]:
                raise ContractError("ACT_DOES_NOT_COVER", "the act does not repeat the contract's does_not_cover word for word")
            if "expires_at" in act:
                _check_act_dates(act)
                _check_refusal_cost(act)
        loaded = cls(contract, contract_bytes, code, params, spec)
        probe = loaded.evaluate(json.dumps(empty_view(loaded.stage), sort_keys=True).encode("utf-8"),
                                "porte:aucune-operation")
        # On an empty view, observing nothing is the expected answer (NO_OBSERVATION is not a fault here).
        if probe.error not in (None, "NO_OBSERVATION", "NOT_APPLICABLE") or probe.verdict not in EMPTY_VIEW_VERDICTS:
            raise ContractError("EMPTY_VIEW_RUN", f"one run on an empty view ended in verdict {probe.verdict!r}"
                                f"{', error ' + probe.error + ': ' + probe.detail if probe.error else ''}")
        return loaded

    def _evaluation(self, outcome: str, **fields) -> GateEvaluation:
        return GateEvaluation(
            control_id=self.control_id, stage=self.stage, mode=self.mode,
            observation_control=self.observation_control, outcome=outcome,
            code_sha256=self.code_sha256, contract_sha256=self.contract_sha256,
            profile_id=self.profile_id, rule_id=self.rule_id,
            enforce_act_id=self.enforce_act_id, demoted=self.demoted,
            act_ends=self.act_ends if self.mode == ENFORCE else "", act_reviewed=bool(self.act_review_at),
            review_due=self.review_due, **fields,
        )

    def run(self, view_bytes: bytes) -> tuple[subprocess.CompletedProcess | None, str, str]:
        """The verified control bytes on one journal, in a separate process: (process, error, detail). Never raises."""
        try:
            with tempfile.TemporaryDirectory(prefix="tenir-control-") as workdir:
                code_path = os.path.join(workdir, "control.py")
                view_path = os.path.join(workdir, "view.json")
                with open(code_path, "wb") as stream:
                    stream.write(self.code)
                with open(view_path, "wb") as stream:
                    stream.write(view_bytes)
                try:
                    return subprocess.run(
                        [sys.executable, "-I", "-S", "-B", code_path, view_path, *self.args],
                        cwd=workdir, env=_minimal_environment(), stdin=subprocess.DEVNULL,
                        capture_output=True, timeout=self.max_duration_ms / 1000.0,
                    ), "", ""
                except subprocess.TimeoutExpired:
                    return None, "TIMEOUT", f"no report within {self.max_duration_ms} ms"
        except Exception as exc:  # launching failed: fail closed
            return None, "LAUNCH_FAILED", type(exc).__name__

    def read_control(self, returncode: int, stdout: bytes) -> tuple[dict | None, str, str, str | None]:
        """The designated control in a report: (control, error, detail, verdict); the control is None on an error."""
        try:
            report = json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None, "REPORT_UNREADABLE", f"exit code {returncode}, output is not a JSON report", None
        if not isinstance(report, dict) or report.get("format") != REPORT_FORMAT or report.get("format_version") != REPORT_VERSION:
            return None, "REPORT_FORMAT", "not a reg-translation-studio/essai version 2 report", None
        if report.get("profile_id") != self.profile_id or report.get("status") != "CANDIDAT_NON_ADMIS":
            return None, "REPORT_IDENTITY", "the report's profile or status differs from the contract's", None
        overall = report.get("verdict")
        if not isinstance(overall, str) or EXIT_BY_VERDICT.get(overall, 2) != returncode:
            return None, "EXIT_MISMATCH", f"exit code {returncode} does not match verdict {overall!r}", None
        controls = report.get("controls") if isinstance(report.get("controls"), list) else []
        named = [c for c in controls if isinstance(c, dict) and c.get("id") == self.observation_control]
        if len(named) != 1:
            return None, "REPORT_FORMAT", f"{self.observation_control} is not exactly once in the report", None
        control = named[0]
        verdict = control.get("verdict")
        if control.get("fidelity") != "PARTIELLE":
            return None, "REPORT_FORMAT", "the designated control is not PARTIELLE in the report", verdict
        if verdict not in READ_VERDICTS:
            return None, "CONTROL_VERDICT", f"verdict {verdict!r}: the control did not read the view", verdict
        for kind in ("failing", "unreadable", "to_review"):
            lines = control.get(kind)
            if not isinstance(lines, list) or not all(isinstance(l, dict) for l in lines):
                return None, "REPORT_FORMAT", f"{kind} is not a list of lines", verdict
        return control, "", "", verdict

    def evaluate(self, view_bytes: bytes, candidate_key: str) -> GateEvaluation:
        """Run the control on one gate view; the outcome for ``candidate_key``. Never raises."""
        view_sha256 = _sha256(view_bytes)
        started = time.monotonic()
        proc, error, detail = self.run(view_bytes)
        duration_ms = int((time.monotonic() - started) * 1000)
        if proc is None:
            return self._evaluation(HOLD, error=error, detail=detail, view_sha256=view_sha256, duration_ms=duration_ms)
        return self._read_report(proc.returncode, proc.stdout, candidate_key, view_sha256, duration_ms)

    def _read_report(self, returncode: int, stdout: bytes, key: str, view_sha256: str, duration_ms: int) -> GateEvaluation:
        common = dict(view_sha256=view_sha256, duration_ms=duration_ms, exit_code=returncode,
                      report_sha256=_sha256(stdout) if stdout else "")

        def refused(error: str, detail: str, verdict=None) -> GateEvaluation:
            return self._evaluation(HOLD, error=error, detail=detail, verdict=verdict, **common)

        control, error, detail, verdict = self.read_control(returncode, stdout)
        if control is None:
            return refused(error, detail, verdict)
        if verdict == "AUCUNE_OBSERVATION":
            # The control observed nothing in the view: the input it reads is missing. The contract
            # says on_missing_input = HOLD (const in every schema); before this, the gate read it
            # as NO_OBJECTION (finding of the v8 coverage thread, 2026-12-24).
            return refused("NO_OBSERVATION", "the control observed nothing in the view: on_missing_input HOLD", verdict)
        if verdict == "SANS_OBJET":
            # The control says the rule does not apply to this view. The gate cannot tell a rule that
            # truly does not apply from an input it cannot see: fail closed (REG-ARCH, 2026-12-24).
            return refused("NOT_APPLICABLE", "the control answered SANS_OBJET: the gate does not read it as no objection", verdict)
        mine, others = [], 0
        for kind in ("failing", "unreadable", "to_review"):
            for line in control[kind]:
                # A line that names no key (a missing event, NEVER_SEEN) cannot be put on another
                # operation: it counts against the candidate (REG-ARCH, 2026-12-24).
                if line.get("key") == key or line.get("key") in (None, ""):
                    mine.append({"kind": kind, "code": str(line.get("code")),
                                 "reference": line.get("reference"), "other": line.get("other")})
                else:
                    others += 1
        kinds = {l["kind"] for l in mine}
        if "failing" in kinds or "unreadable" in kinds:
            outcome = HOLD
        elif "to_review" in kinds:
            outcome = self.to_review
        else:
            outcome = NO_OBJECTION
        return self._evaluation(outcome, verdict=verdict, candidate_lines=mine,
                                lines_for_other_keys=others, **common)


class ControlGate:
    """The gate contracts of one deployment (see the module docstring)."""

    def __init__(self, contracts: Iterable[GateContract], *, enforce_unadmitted: bool = False,
                 admission_register: dict | None = None, act_ends: dict | None = None,
                 act_reviews: dict | None = None):
        """``admission_register``: act_id -> act digest (``act_sha256``), the acts in force for this
        deployment, as the admission authority's register lists them (withdrawn acts are not in
        it): ENFORCE acts and the G-03 admission acts of the properties they cite. From version
        0.4-projet on, an ENFORCE contract is enforced when the register holds both its act and its
        property's admission act, each with the same digest. One whose act is absent or differs returns to SHADOW (PA-10: a
        withdrawn act, or a changed code or contract, ends ENFORCE) and says so in every
        evaluation. An ENFORCE contract that carries no act (0.2-projet, 0.3-projet) is refused
        unless ``enforce_unadmitted=True``, which stays for tests and pilots that say so.

        ``act_ends`` and ``act_reviews``: act_id -> end date and act_id -> review date, from the same register,
        for the acts written before contract 0.5-projet (they cannot carry them). The end comes LONGEST_ACT_DAYS
        after the act was decided at most, the review before the end. An act without an end date holds nothing:
        its contract returns to SHADOW (PA-10). Without a review date, every evaluation says that none was given. Such
        an act enforces from the moment it is in the register: it states no other date. Both dates are compared
        with the deployment's clock at each evaluation.

        ``register_sha256`` is the digest of the three as given (``act_sha256`` of an object with those three
        keys), empty without a register. Signed receipts cover it, so that an act rewritten later, even the
        admission act of a property that is only observed, no longer matches them.
        """
        register = dict(admission_register or {})
        ends, reviews = dict(act_ends or {}), dict(act_reviews or {})
        contracts = list(contracts)
        if not all(isinstance(c, GateContract) for c in contracts):
            raise TypeError("ControlGate takes GateContract objects (GateContract.load)")
        ids = [c.control_id for c in contracts]
        if len(ids) != len(set(ids)):
            raise ContractError("DUPLICATE_CONTROL_ID", "two contracts share a control_id")
        for i, c in enumerate(contracts):
            if not isinstance(c, GateContract) or c.mode != ENFORCE or c.enforce_act is None:
                continue
            c = contracts[i] = copy.copy(c)  # this gate's reading; the loaded contract is not changed
            act_id = c.enforce_act["act_id"]
            prop = c.enforce_act["property"]["admission_act"]
            if register.get(act_id) == c.act_sha256 and register.get(prop["id"]) == prop["sha256"]:
                c.enforce_act_id = act_id
                if not c.act_ends and ends.get(act_id):  # an older act: its dates come from the register
                    decided = c.enforce_act["decided_at"]
                    _check_act_length(decided, ends[act_id], LONGEST_ACT_DAYS)
                    c.act_ends, c.act_review_at = ends[act_id], reviews.get(act_id, "")
                    if c.act_review_at and not _instant(decided) < _instant(c.act_review_at) < _instant(c.act_ends):
                        raise ContractError("ACT_DATES", "an act is reviewed after it is decided and before it ends")
                if not c.act_ends:
                    c.mode, c.demoted = SHADOW, f"act {act_id} has no end date"
            elif enforce_unadmitted:
                continue
            else:
                c.mode = SHADOW
                if act_id not in register:
                    c.demoted = f"act {act_id} is not in the register of acts in force"
                elif register[act_id] != c.act_sha256:
                    c.demoted = f"act {act_id} differs from the register's (digest {c.act_sha256[:16]})"
                elif prop["id"] not in register:
                    c.demoted = f"the property's admission act {prop['id']} is not in force"
                else:
                    c.demoted = f"the property's admission act {prop['id']} differs from the register's"
        if not enforce_unadmitted and any(c.mode == ENFORCE and not c.enforce_act_id for c in contracts):
            raise ContractError(
                "ENFORCE_NOT_AUTHORIZED",
                "an ENFORCE contract of a control nobody has admitted needs enforce_unadmitted=True; "
                "who may switch a control to ENFORCE is an owner decision",
            )
        self.contracts = tuple(sorted(contracts, key=lambda c: c.control_id))
        self.register_sha256 = "" if admission_register is None else act_sha256(
            {"admission_register": register, "act_ends": ends, "act_reviews": reviews})
        self.enforce_unadmitted = bool(enforce_unadmitted)
        self.demoted = {c.control_id: c.demoted for c in self.contracts if c.demoted}

    def at(self, stage: str) -> tuple[GateContract, ...]:
        return tuple(c for c in self.contracts if c.stage == stage)

    def rules(self) -> list[dict[str, str]]:
        """What this gate decides with, one entry per contract; every signed receipt covers it (``policy_sha256``).

        ``mode`` and ``demoted`` are what the register gave when the gate was made. Whether an
        act blocks at the time of a receipt also depends on its dates, which are here.
        """
        return [{
            "control_id": c.control_id, "stage": c.stage, "mode": c.mode, "demoted": c.demoted,
            "contract_sha256": c.contract_sha256, "code_sha256": c.code_sha256,
            "act_id": c.enforce_act_id, "act_effective_at": c.act_effective_at, "act_ends": c.act_ends,
        } for c in self.contracts]

    @staticmethod
    def as_of(c: GateContract, now: datetime) -> GateContract:
        """The contract as its act's dates make it at ``now``: SHADOW before the act takes effect and from its end on."""
        if c.mode != ENFORCE or not c.act_ends:
            return c
        c = copy.copy(c)
        if c.act_effective_at and now < _instant(c.act_effective_at):
            c.mode, c.demoted = SHADOW, f"act {c.enforce_act_id} takes effect on {c.act_effective_at}"
        elif now >= _instant(c.act_ends):
            c.mode, c.demoted = SHADOW, f"act {c.enforce_act_id} ended on {c.act_ends}; only a new act enforces again"
        elif c.act_review_at and now >= _instant(c.act_review_at):
            c.review_due = c.act_review_at
        return c

    def evaluate(self, stage: str, governor, candidate: dict) -> GateReport | None:
        """Every contract of ``stage`` for one candidate; None when the stage has none. Never raises."""
        contracts = self.at(stage)
        if not contracts:
            return None
        key = candidate["idempotency_key"]
        try:
            now = _instant(utc_isoformat(governor.clock))
            contracts = tuple(self.as_of(c, now) for c in contracts)
            view_bytes = json.dumps(build_view(governor, candidate, stage), sort_keys=True,
                                    ensure_ascii=False, allow_nan=False).encode("utf-8")
        except Exception as exc:  # no view, no evaluation: fail closed
            return GateReport(stage, key, [
                c._evaluation(HOLD, error="VIEW_FAILED", detail=type(exc).__name__) for c in contracts
            ])
        return GateReport(stage, key, [c.evaluate(view_bytes, key) for c in contracts])

    def contract(self, control_id: str) -> GateContract:
        return next(c for c in self.contracts if c.control_id == control_id)

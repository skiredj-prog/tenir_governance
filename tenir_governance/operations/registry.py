"""Durable operation registry and dispatch state machine.

Per review 3 §1: the idempotency key must be durably claimed BEFORE dispatch,
not checked in-memory after. The state machine is:

    CREATED → RESERVED → DISPATCHING → CONFIRMED | FAILED | UNKNOWN

Every transition must be durably recorded before proceeding to the next step.
If the process crashes at any point, recovery can determine the exact state:

    CREATED     — operation registered, not yet authorized
    RESERVED    — budget reserved, authorization granted, not yet dispatching
    DISPATCHING — dispatch in progress (external call sent, response not received)
                  Recovery: RECONCILE — do not blindly resend
    CONFIRMED   — external system confirmed the effect occurred (terminal)
    FAILED      — external system confirmed no effect occurred (terminal)
    UNKNOWN     — outcome uncertain after reconciliation (terminal-ish: needs human)

The critical correctness property: the transition from RESERVED → DISPATCHING
must be atomic with claiming the dispatch. If two workers try to dispatch the
same operation, exactly one succeeds.

For the prototype, durability is simulated via a file-backed store. In
production, this would be a transactional database with write-ahead logging.
"""
# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
# This module is an extension on top of KB3 and TENIR 2.0 schema 1.2.
# It is NOT canonical, NOT doctrinal. It carries implementation-level
# governance enforcement authority only.
from __future__ import annotations

import json
import os
import tempfile
import threading
import hashlib
from datetime import datetime, timezone
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict, replace
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Optional
from uuid import uuid4

from .payload_binding import EMPTY_PAYLOAD_HASH
from .file_lock import acquire_file_lock
from ..runtime_clock import utc_isoformat



def _verify_quarantine_release(
    verifier, *, authorized_by: str, scope: str, authorization: str,
    reason: str, lock_id: str,
) -> dict | None:
    """Accept only a trusted verifier's scoped, lock-bound attestation.

    The input strings and the ceremony label are NOT authentication.
    A caller cannot supply the attestation directly. Integrations must
    configure a verifier that authenticates the claimant and validates
    the token/signature, scope, nonce and replay rules.
    """
    if not callable(verifier) or not lock_id:
        return None
    try:
        proof = verifier(
            authorized_by=authorized_by, scope=scope, authorization=authorization,
            reason=reason, lock_id=lock_id,
        )
    except Exception:
        return None
    if not isinstance(proof, dict):
        return None
    if (proof.get("authorized") is not True
            or proof.get("principal") != authorized_by
            or proof.get("scope") != scope
            or proof.get("lock_id") != lock_id
            or not isinstance(proof.get("authorization_id"), str)
            or not proof["authorization_id"].strip()):
        return None
    return {
        "principal": authorized_by,
        "scope": scope,
        "lock_id": lock_id,
        "authorization_id": proof["authorization_id"],
    }


class OperationState(str, Enum):
    """States in the dispatch state machine.

    Per review 3 §1: every legal state transition, its durable write, and
    the behavior if the process dies immediately before or after it must be
    defined.

    HOLD lifecycle (per doctrine v7.1 and Blueprint v4.4):
        HOLD is a first-class protocol state — a designed suspension of agency
        under pressure, not a system failure. The operation is not denied; it
        is pending evidence or review. HOLD may resolve to:
          - RESERVED (evidence becomes sufficient → PASS/FLAG)
          - FAILED (τ_K expires → fail-closed, NOT auto-resolve)
          - ESCALATED (escalation to risk officer — absorbing until authorized)

        ESCALATED is an absorbing state: it remains until an authorization
        model defines who signs, under what scope, and with which receipt.
        A time-based exit from ESCALATED is rejected: τ_K expiry produces
        UNKNOWN, not resolution (per v7.1 §19).

    QUARANTINE_LOCK is distinct from HOLD (per v7.1 §6):
        HOLD withholds admission for the specific decision. QUARANTINE_LOCK
        blocks ALL new admission and dispatch for the LEI until an authorized
        release. The two must not be treated as interchangeable.
    """
    CREATED = "created"
    HOLD = "hold"                    # Suspended pending evidence/review
    RESERVED = "reserved"
    DISPATCHING = "dispatching"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    UNKNOWN = "unknown"
    ESCALATED = "escalated"          # Absorbing — awaiting authorized exit

    @property
    def is_terminal(self) -> bool:
        """Terminal states: no further transitions possible.

        CONFIRMED and FAILED are fully terminal. UNKNOWN is not terminal:
        it can be reconciled to CONFIRMED or FAILED via the provider.
        """
        return self in (OperationState.CONFIRMED, OperationState.FAILED)

    @property
    def is_dispatched(self) -> bool:
        """Has this operation been dispatched (or may have been)?"""
        return self in (OperationState.DISPATCHING, OperationState.CONFIRMED, OperationState.UNKNOWN)

    @property
    def may_have_been_dispatched(self) -> bool:
        """Per review 3 §1: recovery must distinguish 'definitely not
        dispatched' from 'may have been dispatched'.

        DISPATCHING and UNKNOWN mean the operation may have been dispatched.
        CONFIRMED means it definitely was. CREATED, HOLD, RESERVED, and
        ESCALATED mean it definitely was not.
        """
        return self in (OperationState.DISPATCHING, OperationState.CONFIRMED, OperationState.UNKNOWN)

    @property
    def is_holding(self) -> bool:
        """Is this operation in a HOLD-related state (not yet authorized)?"""
        return self in (OperationState.HOLD, OperationState.ESCALATED)


# Legal transitions
_LEGAL_TRANSITIONS = {
    OperationState.CREATED: {OperationState.RESERVED, OperationState.HOLD, OperationState.FAILED},
    OperationState.HOLD: {OperationState.RESERVED, OperationState.FAILED, OperationState.ESCALATED},
    OperationState.RESERVED: {OperationState.DISPATCHING, OperationState.FAILED},
    OperationState.DISPATCHING: {OperationState.CONFIRMED, OperationState.FAILED, OperationState.UNKNOWN},
    OperationState.ESCALATED: {OperationState.HOLD, OperationState.FAILED, OperationState.UNKNOWN},
    OperationState.UNKNOWN: {OperationState.CONFIRMED, OperationState.FAILED},  # reconcilable
    OperationState.CONFIRMED: set(),  # terminal
    OperationState.FAILED: set(),  # terminal
}


@dataclass
class ExitReceipt:
    """Receipt for an authorized exit from HOLD or QUARANTINE_LOCK.

    Per v7.1 §19: ESCALATED remains absorbing until an authorization model
    defines who signs, under what scope, and with which receipt. A time-based
    exit is rejected: expiry produces UNKNOWN, not resolution.

    Per Blueprint v4.4 §5: overrides constitutionnels uniquement via
    Ceremony G-R5-001 (authentification opérateur).
    """
    authorized_by: str = ""
    scope: str = ""
    timestamp: str = ""
    authorization: str = ""  # e.g., "ceremony-G-R5-001", "risk-officer-override"
    reason: str = ""
    verification: str = "DECLARED"  # D-05 status: stated by the caller, nobody checked who signed

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ExitReceipt":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class HoldRecord:
    """Metadata for the HOLD lifecycle of an operation.

    Per doctrine v7.1: HOLD is a first-class protocol state — a designed
    suspension of agency under pressure, not a system failure. The operation
    is not denied; it is pending evidence or review.

    Fields:
        hold_start: ISO timestamp when HOLD was entered
        tau_k_seconds: temporal validity bound — the organization's reaction
                       time to understand a situation and exercise its veto
        tau_k_source: where τ_K was derived from (SLA, regulatory, etc.)
        escalated_at: ISO timestamp when escalated to ESCALATED (if applicable)
        escalated_by: who initiated the escalation
        exit_reason: why the hold ended ("resolved", "expired", "escalated",
                     "authorized_exit", "failed")
        exit_receipt: receipt for authorized exits (None for expired/failed)
        resolved_at: ISO timestamp when re-adjudication resolved the HOLD to
                     admission (empty if never resolved). Lets dispatch tell
                     a resolution inside τ_K from one outside it.
        exhaustion_disposition: disposition applied when τ_K was exhausted
                     ("fail-closed"), empty otherwise.
        exhausted_at: advance point where the exhaustion was applied
                     (resolve_hold, escalate_hold, authorize_exit, dispatch).
        execution_record: canonical record of what is known of the effect at
                     closure ("CONFIRMED_NONEXECUTION" when the attempt was
                     never dispatched). The runtime label stays FAILED.
        causes: why the operation waits, one mapping per cause (code, source,
                     detail, required_evidence, exit_condition, lifted_by; see
                     composition.hold_detail). Empty in a record written
                     before 5.8.
    """
    hold_start: str = ""
    tau_k_seconds: float = 0.0
    tau_k_source: str = ""
    escalated_at: str = ""
    escalated_by: str = ""
    exit_reason: str = ""
    exit_receipt: ExitReceipt | None = None
    resolved_at: str = ""
    exhaustion_disposition: str = ""
    exhausted_at: str = ""
    execution_record: str = ""
    causes: list = field(default_factory=list)

    @property
    def is_escalated(self) -> bool:
        return bool(self.escalated_at)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["exit_receipt"] = self.exit_receipt.to_dict() if self.exit_receipt else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "HoldRecord":
        d = dict(d)
        er = d.pop("exit_receipt", None)
        exit_receipt = ExitReceipt.from_dict(er) if er else None
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__},
                   exit_receipt=exit_receipt)


@dataclass(frozen=True)
class NonExecutionAttestation:
    """Proof that a dispatched attempt produced no effect (RFC-4 v0.3 §2.3,
    manuscript v7.2 §4.4 ``non_execution_attested``, decision T7).

    It is bound to one attempt (``idempotency_key``), names who attests
    (``source``: provider, provider-reconciliation, operator, ...), carries the
    attestation itself (a provider reference, a signed statement, ...) and when
    it was made. It is persisted with the operation and never replaced.

    Since 5.7.6 the runtime authenticates an attestation before it counts as
    proof. An attestation supplied by a caller carries ``key_id`` and
    ``signature`` over :meth:`signing_payload`; the governor verifies it with
    the verifier it was configured with (``attestation_verifier``) and records
    a copy with ``verified_by_runtime=True`` and ``verification`` naming the
    method. An attestation the runtime builds itself from the provider's own
    answer (``dispatch_and_execute``, ``reconcile_unknown``) is verified by
    construction (``verification="provider-channel"``). The registry persists
    verified attestations only. Whether non-execution is true of the external
    world remains assumption A: verification binds the proof to a declared
    attester, it does not observe the world.
    """
    idempotency_key: str
    source: str
    attestation: str
    attested_at: str
    observed_effect_count: int = 0
    verified_by_runtime: bool = False
    # Authentication of a caller-supplied attestation (5.7.6). key_id names a
    # key the governor's attestation verifier knows; signature is the hex
    # signature of signing_payload() under that key.
    key_id: str = ""
    signature: str = ""
    # How the runtime verified it, set by the runtime only (e.g.
    # "hmac-sha256:ops-key", "provider-channel"). Empty while unverified.
    verification: str = ""

    def validate(self) -> None:
        for name in ("idempotency_key", "source", "attestation", "attested_at"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"non_execution_attested.{name} is required")
        try:
            datetime.fromisoformat(self.attested_at)
        except ValueError as e:
            raise ValueError("non_execution_attested.attested_at must be an ISO 8601 time") from e
        if isinstance(self.observed_effect_count, bool) or self.observed_effect_count != 0:
            raise ValueError("non_execution_attested requires an observed effect count of 0")
        for name in ("key_id", "signature", "verification"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"non_execution_attested.{name} must be a string")
        if self.verified_by_runtime not in (True, False):
            raise ValueError("non_execution_attested.verified_by_runtime must be a boolean")
        if self.verified_by_runtime and not self.verification.strip():
            raise ValueError("a verified attestation names its verification method")
        if not self.verified_by_runtime and self.verification:
            raise ValueError("verification is set by the runtime once it has verified the attestation")

    def signing_payload(self) -> bytes:
        """Canonical bytes an attester signs: the attested facts, nothing else.

        Neither the signature nor the runtime's verification fields are part
        of it, so a verified copy keeps the same payload as the signed input.
        """
        return json.dumps(
            {
                "idempotency_key": self.idempotency_key,
                "source": self.source,
                "attestation": self.attestation,
                "attested_at": self.attested_at,
                "observed_effect_count": self.observed_effect_count,
                "key_id": self.key_id,
            },
            sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        ).encode("utf-8")

    def verified(self, method: str) -> "NonExecutionAttestation":
        """The runtime's verified copy of this attestation (same facts)."""
        if not isinstance(method, str) or not method.strip():
            raise ValueError("a verification method is required")
        return replace(self, verified_by_runtime=True, verification=method)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "NonExecutionAttestation":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class OperationRecord:
    """A durable record of an operation's lifecycle.

    Per review 3 §1: the key should be durably claimed before dispatch, with
    an explicit state machine. This record is the durable claim.

    HOLD lifecycle fields are populated when the operation enters HOLD state
    and updated through the hold lifecycle (resolve, escalate, expire, exit).
    """
    idempotency_key: str
    passage_id: str
    agent_id: str
    action_type: str
    amount: float = 0.0
    resource_id: str = ""
    state: OperationState = OperationState.CREATED
    # 5.8 development line (candidate requirement X7): written by the
    # registry with the deployment's runtime clock, ISO 8601 in UTC.
    # created_at: when the registry accepted the record (register()).
    # updated_at: when its state last changed; other writes to the record
    # (budget flags, acknowledgements, commit gate) do not move it.
    # Values supplied by a caller are replaced at registration. Empty in
    # records written by 5.7.7 and earlier, which never filled them.
    created_at: str = ""
    updated_at: str = ""
    # The composed decision that authorized this operation
    composed_decision: str = ""
    # Which worker/process claimed the dispatch (for cross-process coordination)
    dispatch_claimed_by: str = ""
    # Budget ownership flags (single source of truth for reserve/commit):
    #   budget_reserved  — a reservation is currently held for this operation
    #   budget_committed — the reservation was committed (consumed) at dispatch
    budget_reserved: bool = False
    budget_committed: bool = False
    # HOLD lifecycle metadata (None unless operation has been in HOLD)
    hold_record: HoldRecord | None = None
    # Appended to preserve positional-constructor compatibility for legacy fields.
    # Durable SingleHostLockBackend reservation owning this operation budget.
    # Empty only for legacy records or operations without a budget reservation.
    reservation_id: str = ""
    # SHA-256 of the canonical JSON action payload approved at adjudication.
    # The empty-object digest is the backwards-compatible default.
    payload_hash: str = EMPTY_PAYLOAD_HASH
    # Immutable execution identity used by the optional Profile S commit gate.
    # These fields are appended after the legacy record fields to preserve the
    # positional constructor contract for existing integrations.
    operation_id: str = ""
    institutional_scope: str = ""
    payload_digest: str = ""
    # Profile S commit authorization is opt-in per operation.  The request and
    # signed receipts are stored as canonical JSON-safe envelopes so recovery
    # can resume after either authority call commits but its reply is lost.
    commit_gate_required: bool = False
    commit_authorization_request: dict | None = None
    commit_authorization_receipt: dict | None = None
    commit_dispatch_claim_id: str = ""
    commit_consumption_receipt: dict | None = None
    # Persisted authorization substate.  This remains separate from the
    # provider lifecycle so TRUST_UNKNOWN/HOLD can block a RESERVED operation
    # without pretending that an external effect may have occurred.
    commit_authorization_status: str = ""
    commit_consumption_status: str = ""
    commit_gate_last_reason: str = ""
    commit_gate_events: list[dict] = field(default_factory=list)
    # Persisted proof of non-execution for a dispatched attempt (T7), as
    # NonExecutionAttestation.to_dict(). None unless one was accepted.
    non_execution_attested: dict | None = None
    # Mandate recorded at admission (5.7.6), re-validated before dispatch:
    # the delegation in scope, whether the acting agent was registered, and
    # the version of the composition policy that admitted the operation.
    delegating_agent_id: str = ""
    delegatee_agent_id: str = ""
    agent_registered_at_admission: bool = False
    policy_version: str = ""
    # RFC-0 §4: the conditions a FLAG admission declared (from the policy),
    # and how each was acknowledged at dispatch (condition -> statement).
    flag_conditions: list[str] = field(default_factory=list)
    flag_conditions_met: dict | None = None
    # 5.8 development line (X7): every state the record entered, in order,
    # with the time the registry recorded it: [{"state": ..., "at": ...}].
    # The first entry is the registration (state "created"). Appended last
    # to keep the positional constructor contract.
    state_history: list[dict] = field(default_factory=list)
    # PA-12 (controls.approval): what persons were asked about this operation, every
    # accepted answer, yes or no, and the yes that its admission, then its claim, relied on.
    approval_requests: list[dict] = field(default_factory=list)
    approval_answers: list[dict] = field(default_factory=list)
    approvals: list[dict] = field(default_factory=list)
    # 5.8 development line (commit proof). admission_expires_at: when the
    # admission stops allowing a dispatch; empty when the policy bounds none.
    # provider_reference: the last reference the provider gave, whatever the
    # outcome. effect_evidence: what established CONFIRMED, written with it.
    admission_expires_at: str = ""
    provider_reference: str = ""
    effect_evidence: dict | None = None
    # Every signed decision receipt of this operation, oldest first (receipts.py).
    receipts: list[dict] = field(default_factory=list)

    @property
    def stated_operation_id(self) -> tuple[str, str] | None:
        """The business operation the caller named, or None when it named none.

        Profile S fills ``operation_id`` with the idempotency key by default;
        that names the attempt, not the business operation.
        """
        if not self.operation_id or self.operation_id == self.idempotency_key:
            return None
        return (self.institutional_scope, self.operation_id)

    @property
    def non_execution_established(self) -> bool:
        """True when this attempt is closed without effect: it blocks no other."""
        if self.state == OperationState.FAILED:
            return True
        return (self.state == OperationState.UNKNOWN and self.hold_record is not None
                and self.hold_record.execution_record == "CONFIRMED_NONEXECUTION")

    def to_dict(self) -> dict:
        d = asdict(self)
        d["state"] = self.state.value
        d["hold_record"] = self.hold_record.to_dict() if self.hold_record else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "OperationRecord":
        d = dict(d)
        d["state"] = OperationState(d.get("state", "created"))
        hr = d.pop("hold_record", None)
        hold_record = HoldRecord.from_dict(hr) if hr else None
        # Remove hold_record from d since we'll pass it separately
        d.pop("hold_record", None)
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__},
                   hold_record=hold_record)


def admission_expired(record: OperationRecord, now: str) -> bool:
    """True from the end of the admission's validity on; an unreadable end is an expired one."""
    if not record.admission_expires_at:
        return False
    try:
        return datetime.fromisoformat(now) >= datetime.fromisoformat(record.admission_expires_at)
    except (TypeError, ValueError):
        return True


class DurableOperationRegistry:
    """Durable registry of operation records with atomic state transitions.

    For the prototype, durability is provided via a file-backed JSON store
    with atomic rename + fsync. Cross-process atomicity is provided via
    operating-system file-level locking. In production, this would be:
        - A transactional database with SELECT ... FOR UPDATE
        - A write-ahead log with crash recovery
        - A distributed consensus system (Raft, Paxos)

    DURABILITY MODEL:
        - Process crash (kill -9): The last successfully persisted state
          survives. Atomic rename ensures the store file is never partially
          written. The OS file lock is released automatically when the process
          dies, so a crashed process does not deadlock the registry.
        - Power loss: Survives IF the directory fsync in _persist() completes.
          The temp file is fsync'd before rename, and the parent directory is
          fsync'd after rename, so the rename is durable. Without the directory
          fsync, power loss could revert to the old file.

    LIMITATIONS:
        - Single-host only: fcntl.flock does not coordinate across hosts.
          For cross-host coordination, replace with a database-backed store.
        - No WAL: if a crash occurs during _persist(), the in-memory state
          since the last successful _persist() is lost. A WAL would preserve
          uncommitted operations. In practice, the state machine's resume
          path handles this: a lost transition is detected as a stale state
          and recovered via resume_existing().
        - Budget coordinator is in-process only: the InProcessBudgetCoordinator
          uses threading.Lock, which does not coordinate across processes.
          The file-backed registry provides cross-process atomicity for the
          dispatch state machine, but budget reservations remain in-process.

    The critical property: transition_to(DISPATCHING) is the atomic claim.
    If two workers try to transition the same operation to DISPATCHING,
    exactly one succeeds. The other gets (False, current_state).
    """

    def __init__(self, store_path: str | None = None, *, quarantine_release_verifier=None,
                 clock=None):
        self._lock = threading.Lock()
        self._records: dict[str, OperationRecord] = {}
        self._store_path = store_path
        # 5.8 development line (X7): the runtime clock that stamps
        # created_at, updated_at and state_history (None: system time, UTC).
        self._clock = clock
        # In-memory registries need only process-local serialization. Durable
        # backend settlement explicitly requires the file-backed lock below.
        self._local_settlement_locks: dict[str, threading.Lock] = {}
        self._local_settlement_locks_guard = threading.Lock()
        self._corrupted = False
        self._quarantine_memory = {"active": False}
        self._quarantine_release_verifier = quarantine_release_verifier
        self._quarantine_gate_local = threading.RLock()
        self._quarantine_gate_depth = threading.local()
        if store_path and os.path.exists(store_path):
            self._load()

    def _load(self):
        """Load records from the durable store.

        Distinguishes absent file (normal — first start) from corrupt file
        (fail-closed — refuse to proceed with stale data). A corrupt store
        sets the _corrupted flag so register() and transition_to() can refuse
        new operations, preventing silent duplicate adjudication.

        The durable store is authoritative. In particular, do not carry over a
        HoldRecord from memory: another registry instance may have committed a
        newer state and matching metadata since this instance last loaded it.
        """
        if not self._store_path or not os.path.exists(self._store_path):
            return
        try:
            with open(self._store_path, "r") as f:
                data = json.load(f)
            self._records = {}
            for key, rec in data.items():
                record = OperationRecord.from_dict(rec)
                self._records[key] = record
            self._corrupted = False
        except (json.JSONDecodeError, KeyError, ValueError, TypeError):
            # Corrupted store — fail-closed. Do NOT start fresh silently.
            # The _corrupted flag prevents new adjudication, which would
            # risk duplicate operations if previously-claimed keys are
            # invisible due to corruption.
            self._corrupted = True

    def _persist(self):
        """Persist records to the durable store.

        Uses atomic-rename: write to temp file, fsync the temp file, rename
        over the target, then fsync the parent directory. This ensures:

        - Process crash (kill -9): the last successfully persisted state
          survives. A crash during _persist leaves either the old file
          (rename not yet done) or the new file (rename done). The temp
          file may be orphaned but is harmless.
        - Power loss: on POSIX systems, survives IF fsync of the parent
          directory completes. Python's standard library does not provide
          portable directory fsync on Windows, so this implementation does
          not claim power-loss durability there.

        In production, replace this with a database transaction (which
        handles all of this internally).
        """
        # Declared limit (5.7.7 candidate, author's decision of 2026-11-23,
        # 11:22 UTC): the file store is rewritten in full at every transition,
        # so the cost of a transition grows with the number of records
        # (measured 2026-11-23: 0.95 s per HOLD at 1000 records, 1.38 MB).
        # Declared in 5.7.7, to be corrected in 5.8.0 (incremental or
        # append-only store); no change here.
        if self._store_path:
            data = {k: v.to_dict() for k, v in self._records.items()}
            directory = os.path.dirname(os.path.abspath(self._store_path))
            prefix = os.path.basename(self._store_path) + "."
            fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(data, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp, self._store_path)
                # Windows does not support opening directories for fsync.
                if os.name != "nt":
                    dir_fd = os.open(directory, os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)

    @property
    def clock(self):
        """The runtime clock that stamps records (None: system time, UTC)."""
        return self._clock

    def all_records(self) -> list[OperationRecord]:
        """Every record, in registration order, as copies (5.8 development line).

        Read under the registry lock after one reload from the durable store,
        so the list is one state of the registry. The records are copies:
        changing them changes nothing in the registry.
        """
        with self._lock:
            if self._store_path and os.path.exists(self._store_path):
                self._load()
            return [OperationRecord.from_dict(r.to_dict()) for r in self._records.values()]

    def _lock_file(self):
        """Acquire a cross-process exclusive lock on the store file.

        The caller must close the returned file handle to release the lock.
        Returns None for an in-memory registry.
        """
        if not self._store_path:
            return None
        lock_path = self._store_path + ".lock"
        return acquire_file_lock(lock_path)

    @property
    def is_corrupted(self) -> bool:
        """True if the persistent store was corrupted on load."""
        return self._corrupted

    @property
    def is_persistent(self) -> bool:
        """True when registry records are backed by a durable file store."""
        return bool(self._store_path)

    @contextmanager
    def quarantine_guard(self):
        """Shared single-host admission/dispatch/quarantine linearization gate.

        A separate lock file is used: registry transition APIs also acquire
        their own lock and must not re-enter the same OS flock descriptor.
        Nested use from the same registry/thread is supported explicitly.
        """
        with self._quarantine_gate_local:
            depth = getattr(self._quarantine_gate_depth, "depth", 0)
            lease = None
            if depth == 0 and self._store_path:
                lease = acquire_file_lock(self._store_path + ".quarantine.gate.lock")
            self._quarantine_gate_depth.depth = depth + 1
            try:
                yield
            finally:
                self._quarantine_gate_depth.depth -= 1
                if lease is not None:
                    lease.close()

    def _quarantine_path(self) -> str | None:
        return self._store_path + ".quarantine.json" if self._store_path else None

    def _quarantine_initialized_path(self) -> str | None:
        return self._store_path + ".quarantine.initialized" if self._store_path else None

    def _quarantine_release_pending_path(self) -> str | None:
        return self._store_path + ".quarantine.release-pending" if self._store_path else None

    def _quarantine_sync_parent_locked(self, path: str) -> None:
        if os.name != "nt":
            directory = os.path.dirname(os.path.abspath(path))
            directory_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

    def _quarantine_begin_release_locked(self, lock_id: str) -> None:
        """Durable fail-closed guard before writing any inactive mark."""
        path = self._quarantine_release_pending_path()
        if path is None:
            return
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(lock_id + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            # os.fdopen has closed the descriptor when its context exits.
            pass
        self._quarantine_sync_parent_locked(path)

    def _quarantine_finish_release_locked(self) -> None:
        """Remove the recovery guard only after the inactive mark is fsynced.

        Removing this guard is the release visibility/commit point.
        A crash after it but before the caller receives the receipt remains
        an unavoidable lost-acknowledgement window on a local filesystem.
        """
        path = self._quarantine_release_pending_path()
        if path is None:
            return
        os.unlink(path)
        self._quarantine_sync_parent_locked(path)

    def _quarantine_ensure_initialized_locked(self) -> None:
        """Durably remember that a quarantine mark has existed.

        Write the sentinel BEFORE the first active mark. If a crash occurs
        between those writes, the next worker sees a missing mark as corrupt
        rather than silently treating it as no quarantine.
        """
        path = self._quarantine_initialized_path()
        if path is None or os.path.exists(path):
            return
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if os.name != "nt":
            directory = os.path.dirname(os.path.abspath(path))
            directory_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

    def _quarantine_read_locked(self) -> dict:
        """Call only while the shared quarantine_guard is held."""
        path = self._quarantine_path()
        if path is None:
            return dict(self._quarantine_memory)
        # If a release crashed after replacing the active mark, the pending
        # sidecar prevents the inactive JSON from reopening admission. This
        # sidecar must be resolved explicitly, never auto-deleted on restart.
        pending = self._quarantine_release_pending_path()
        if pending and os.path.exists(pending):
            return {"active": True, "corrupted": True}
        if not os.path.exists(path):
            # An untouched store may have no quarantine mark. Once any mark
            # was written, its disappearance is corruption, not an unlock.
            initialized_path = self._quarantine_initialized_path()
            if initialized_path and os.path.exists(initialized_path):
                return {"active": True, "corrupted": True}
            return {"active": False}
        # Migrate existing marks written before the sentinel was introduced.
        # A failed migration must not turn a known mark into a permissive read.
        try:
            self._quarantine_ensure_initialized_locked()
        except OSError:
            return {"active": True, "corrupted": True}
        try:
            with open(path, "r", encoding="utf-8") as stream:
                item = json.load(stream)
        except (OSError, ValueError, TypeError):
            return {"active": True, "corrupted": True}
        if not isinstance(item, dict) or type(item.get("active")) is not bool:
            return {"active": True, "corrupted": True}
        if not isinstance(item.get("lock_id"), str) or not item["lock_id"].strip():
            return {"active": True, "corrupted": True}
        if not item["active"]:
            # A durable inactive mark can exist ONLY after an authorized
            # release. A partial JSON object like {"active": false} must not
            # silently grant admission after data corruption.
            receipt = item.get("release_receipt")
            if (
                not isinstance(receipt, dict)
                or receipt.get("lock_id") != item["lock_id"]
                or not isinstance(receipt.get("authorization_id"), str)
                or not receipt["authorization_id"].strip()
                or not isinstance(receipt.get("authorized_by"), str)
                or not receipt["authorized_by"].strip()
                or not isinstance(receipt.get("scope"), str)
                or not receipt["scope"].strip()
            ):
                return {"active": True, "corrupted": True}
        return item

    def _quarantine_write_locked(self, mark: dict) -> None:
        """Atomic durable replace under quarantine_guard; never writes unlocked."""
        path = self._quarantine_path()
        if path is None:
            self._quarantine_memory = dict(mark)
            return
        # Persist this marker first so a crash/delete never looks like a
        # fresh, never-locked store to independent workers.
        self._quarantine_ensure_initialized_locked()
        directory = os.path.dirname(os.path.abspath(path))
        fd, tmp = tempfile.mkstemp(prefix="quarantine.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(mark, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
            if os.name != "nt":
                directory_fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        self._quarantine_memory = dict(mark)

    def set_quarantine(
        self, active: bool, *, locked_by: str = "",
        incident_id: str | None = None,
    ) -> None:
        """Activate or reassert a lock; never allow unauthenticated release.

        A nonempty incident_id distinguishes a genuinely new incident from
        an idempotent retry of the existing one. A *different* incident ID
        renews the lock identity even when quarantine is already active,
        invalidating release proofs obtained for an earlier incident.
        Without an incident ID, legacy repeated activation stays idempotent.
        """
        if active is not True:
            raise PermissionError(
                "QUARANTINE_LOCK cannot be cleared through set_quarantine; "
                "a trusted, lock-bound authorization verifier is mandatory."
            )
        if incident_id is not None and (
            not isinstance(incident_id, str) or not incident_id.strip()
        ):
            raise ValueError("incident_id must be a nonempty string when provided.")
        with self.quarantine_guard():
            with self._lock:
                old = self._quarantine_read_locked()
                if old.get("corrupted"):
                    raise RuntimeError("QUARANTINE_LOCK mark is corrupt; recovery required.")
                if old["active"] and (
                    incident_id is None or old.get("incident_id") == incident_id
                ):
                    return  # Exact retry or legacy idempotent reassertion.
                mark = {
                    "active": True,
                    "lock_id": uuid4().hex,
                    "locked_by": locked_by,
                }
                if incident_id is not None:
                    mark["incident_id"] = incident_id
                self._quarantine_write_locked(mark)

    def quarantine_is_active(self) -> bool:
        """Fail closed on malformed durable state; reflects all local workers."""
        with self.quarantine_guard():
            with self._lock:
                return bool(self._quarantine_read_locked()["active"])

    def authorized_release_quarantine(
        self, *, authorized_by: str, scope: str,
        authorization: str, reason: str = "",
    ) -> dict[str, Any]:
        """Verify outside the shared gate, then atomically check-and-release.

        Trusted verification may involve slow external I/O. Never hold the
        quarantine gate or registry mutex while calling it: other workers
        must retain access to emergency locking and guarded dispatch checks.
        A lock-id comparison at commit rejects stale or replayed proofs.
        """
        with self.quarantine_guard():
            with self._lock:
                initial = self._quarantine_read_locked()
                if initial.get("corrupted"):
                    return {
                        "released": False,
                        "reason": "QUARANTINE_LOCK mark corrupt; manual recovery required.",
                        "receipt": None,
                    }
                if not initial["active"]:
                    return {
                        "released": False,
                        "reason": "No quarantine lock active.",
                        "receipt": None,
                    }
                expected_lock_id = initial["lock_id"]

        # Never call user-supplied integration code under either critical lock.
        proof = _verify_quarantine_release(
            self._quarantine_release_verifier,
            authorized_by=authorized_by, scope=scope,
            authorization=authorization, reason=reason,
            lock_id=expected_lock_id,
        )
        if proof is None:
            return {
                "released": False,
                "reason": "QUARANTINE_LOCK release denied: authorization not verified.",
                "receipt": None,
            }

        with self.quarantine_guard():
            with self._lock:
                mark = self._quarantine_read_locked()
                if mark.get("corrupted"):
                    return {
                        "released": False,
                        "reason": "QUARANTINE_LOCK mark corrupt; manual recovery required.",
                        "receipt": None,
                    }
                if not mark["active"] or mark.get("lock_id") != expected_lock_id:
                    return {
                        "released": False,
                        "reason": "QUARANTINE_LOCK changed during authorization; fresh verification required.",
                        "receipt": None,
                    }
                receipt = {
                    "authorized_by": proof["principal"],
                    "scope": proof["scope"],
                    # Never put the original credential/bearer token in a
                    # durable receipt. The verifier supplies a safe reference.
                    "authorization": "[redacted]",
                    "authorization_id": proof["authorization_id"],
                    "lock_id": proof["lock_id"],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "reason": reason,
                    "locked_by": mark.get("locked_by", ""),
                    "incident_id": mark.get("incident_id"),
                }
                # First persist an independent fail-closed release guard.
                # If mark replace/fsync subsequently fails, another worker
                # still sees quarantine as active even if JSON is inactive.
                self._quarantine_begin_release_locked(mark["lock_id"])
                self._quarantine_write_locked({
                    "active": False,
                    "lock_id": mark["lock_id"],
                    "release_receipt": receipt,
                })
                # This is the visibility/commit point of a successful unlock.
                self._quarantine_finish_release_locked()
                return {
                    "released": True,
                    "reason": "QUARANTINE_LOCK release verified and persisted.",
                    "receipt": receipt,
                }

    def register(self, record: OperationRecord) -> bool:
        """Register a new operation. Returns False if key already exists.

        Fail-closed: if the persistent store is corrupted, refuses to register
        new operations. A corrupted store may have lost previously-claimed
        keys; allowing new operations would risk duplicate adjudication.

        Cross-process safe: acquires a file lock, reloads from disk to check
        for concurrent registrations, then persists atomically.
        """
        with self._lock:
            if self._corrupted:
                raise RuntimeError(
                    "Registry store is corrupted — refuse to register new "
                    "operations. Preserve the corrupt file for investigation "
                    "and recover explicitly before proceeding."
                )
            flock = self._lock_file()
            try:
                # Reload from disk to see if another process registered first
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                if self._corrupted:
                    raise RuntimeError(
                        "Registry store became corrupted on reload — refuse "
                        "to register new operations."
                    )
                if record.idempotency_key in self._records:
                    return False
                # X7 (5.8 development line): the registry stamps the record.
                now = utc_isoformat(self._clock)
                record.created_at = now
                record.updated_at = now
                record.state_history = [{"state": record.state.value, "at": now}]
                self._records[record.idempotency_key] = record
                self._persist()
                return True
            finally:
                if flock:
                    flock.close()

    @contextmanager
    def settlement_lock(
        self, idempotency_key: str, *, require_persistent: bool = True,
    ):
        """Serialize settlement; require cross-process durability when requested.

        File-backed registries use a per-operation OS lock spanning the full
        read/mutate/persist/transition sequence. An in-memory registry may use
        a per-key process-local lock only for legacy in-memory budget mode;
        callers settling a durable backend must set require_persistent=True.
        """
        if not self._store_path:
            if require_persistent:
                raise RuntimeError(
                    "Durable budget settlement requires a persistent operation registry."
                )
            with self._local_settlement_locks_guard:
                lock = self._local_settlement_locks.setdefault(
                    idempotency_key, threading.Lock(),
                )
            with lock:
                yield
            return
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
        lock_path = f"{self._store_path}.{digest}.settlement.lock"
        lock_file = acquire_file_lock(lock_path)
        try:
            yield
        finally:
            lock_file.close()

    def get(self, idempotency_key: str) -> OperationRecord | None:
        with self._lock:
            # Reload from disk to see the latest state from other processes
            if self._store_path and os.path.exists(self._store_path):
                self._load()
            return self._records.get(idempotency_key)

    def transition_to(
        self,
        idempotency_key: str,
        new_state: OperationState,
        claimed_by: str = "",
        *,
        hold_record: HoldRecord | None = None,
        hold_record_changes: Mapping[str, Any] | None = None,
        commit_gate_verified: bool = False,
        admission_terms: Mapping[str, Any] | None = None,
        approvals: list[dict] | None = None,
        effect_evidence: Mapping[str, Any] | None = None,
    ) -> tuple[bool, OperationState | None]:
        """Enforce shared quarantine even for direct registry admission calls.

        Every path to RESERVED or DISPATCHING, including a HoldManager exit
        or a direct registry caller, must linearize against quarantine
        activation. Other transitions remain available for fail-closed
        settlement and recovery. A previously DISPATCHING claim may finish.
        """
        if new_state in (OperationState.RESERVED, OperationState.DISPATCHING):
            with self.quarantine_guard():
                if self.quarantine_is_active():
                    current = self.get(idempotency_key)
                    return False, current.state if current is not None else None
                return self._transition_to_unchecked_quarantine(
                    idempotency_key,
                    new_state,
                    claimed_by=claimed_by,
                    hold_record=hold_record,
                    hold_record_changes=hold_record_changes,
                    commit_gate_verified=commit_gate_verified,
                    admission_terms=admission_terms,
                    approvals=approvals,
                    effect_evidence=effect_evidence,
                )
        return self._transition_to_unchecked_quarantine(
            idempotency_key,
            new_state,
            claimed_by=claimed_by,
            hold_record=hold_record,
            hold_record_changes=hold_record_changes,
            commit_gate_verified=commit_gate_verified,
            admission_terms=admission_terms,
            approvals=approvals,
            effect_evidence=effect_evidence,
        )

    def _transition_to_unchecked_quarantine(
        self,
        idempotency_key: str,
        new_state: OperationState,
        claimed_by: str = "",
        *,
        hold_record: HoldRecord | None = None,
        hold_record_changes: Mapping[str, Any] | None = None,
        commit_gate_verified: bool = False,
        admission_terms: Mapping[str, Any] | None = None,
        approvals: list[dict] | None = None,
        effect_evidence: Mapping[str, Any] | None = None,
    ) -> tuple[bool, OperationState | None]:
        """Atomically transition an operation to a new state.

        This is the critical atomic operation. It checks:
        1. The operation exists.
        2. The transition is legal.
        3. For DISPATCHING: the operation is not already dispatched.

        Returns (True, previous_state) if the transition succeeded,
        (False, current_state_or_None) otherwise.

        The previous state is returned so callers can make post-transition
        decisions (e.g., refund vs release) based on the state that was
        atomically observed under the lock, not from a separate get() call
        that could race.

        Per review 3 §1: the transition from RESERVED → DISPATCHING is the
        atomic claim. If two workers try to dispatch the same operation,
        exactly one succeeds.

        Cross-process safe: acquires a file lock, reloads from disk to see
        the latest state from other processes, then atomically checks and
        persists.

        HOLD lifecycle metadata associated with the transition can be passed
        as a new ``hold_record`` or as ``hold_record_changes``. The metadata
        is applied only after the transition is legal and persisted in the
        same registry write as the state change.

        ``admission_terms`` (5.7.6) records, in the same write as a RESERVED
        transition, the terms under which the operation was admitted: the
        ``composed_decision`` (PASS or FLAG) and the ``flag_conditions`` the
        policy declared for a FLAG. They are what dispatch later enforces, so
        they are never persisted apart from the admission itself.

        ``approvals`` (PA-12) records, in the same write as the transition, the
        persons' yes that the admission or the claim relied on.

        ``effect_evidence`` records, in the same write as a CONFIRMED
        transition, what established the external effect.

        A DISPATCHING transition is also refused, under the same lock, once the
        admission has expired or while another attempt at the same business
        operation may have had an effect (``conflicting_attempt``).
        """
        if effect_evidence is not None and new_state != OperationState.CONFIRMED:
            raise ValueError("effect_evidence applies only to a CONFIRMED transition")
        evidence = None if effect_evidence is None else json.loads(json.dumps(dict(effect_evidence)))
        terms: dict[str, Any] = {}
        if admission_terms is not None:
            if new_state != OperationState.RESERVED:
                raise ValueError("admission_terms apply only to a RESERVED transition")
            unknown_terms = set(admission_terms) - {"composed_decision", "flag_conditions", "expires_at"}
            if unknown_terms:
                raise ValueError(f"unsupported admission term(s): {sorted(unknown_terms)}")
            decision = admission_terms.get("composed_decision", "")
            if not isinstance(decision, str) or decision not in ("PASS", "FLAG"):
                raise ValueError("admission_terms.composed_decision must be PASS or FLAG")
            conditions = admission_terms.get("flag_conditions", ())
            if isinstance(conditions, str) or not all(
                isinstance(c, str) and c.strip() for c in conditions
            ):
                raise ValueError("admission_terms.flag_conditions must be non-empty strings")
            conditions = list(conditions)
            if decision == "FLAG" and not conditions:
                raise ValueError("a FLAG admission must record at least one condition")
            terms = {"composed_decision": decision,
                     "flag_conditions": conditions if decision == "FLAG" else [],
                     "expires_at": str(admission_terms.get("expires_at") or "")}
        if hold_record is not None and hold_record_changes:
            raise ValueError("provide hold_record or hold_record_changes, not both")
        if hold_record is not None and not isinstance(hold_record, HoldRecord):
            raise TypeError("hold_record must be a HoldRecord")
        changes = dict(hold_record_changes or {})
        allowed_hold_fields = {
            "escalated_at", "escalated_by", "exit_reason", "exit_receipt", "resolved_at",
            "exhaustion_disposition", "exhausted_at", "execution_record",
        }
        unknown_hold_fields = set(changes) - allowed_hold_fields
        if unknown_hold_fields:
            raise ValueError(f"unsupported hold record field(s): {sorted(unknown_hold_fields)}")
        for name in ("escalated_at", "escalated_by", "exit_reason", "resolved_at",
                     "exhaustion_disposition", "exhausted_at", "execution_record"):
            if name in changes and not isinstance(changes[name], str):
                raise TypeError(f"{name} must be a string")
        if "exit_receipt" in changes and changes["exit_receipt"] is not None and not isinstance(changes["exit_receipt"], ExitReceipt):
            raise TypeError("exit_receipt must be an ExitReceipt or None")

        with self._lock:
            if self._corrupted:
                raise RuntimeError(
                    "Registry store is corrupted — refuse to transition "
                    "operations. Preserve the corrupt file and recover."
                )
            flock = self._lock_file()
            try:
                # Reload from disk to see the latest state from other processes
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                if self._corrupted:
                    raise RuntimeError(
                        "Registry store became corrupted on reload — refuse "
                        "to transition operations."
                    )

                record = self._records.get(idempotency_key)
                if record is None:
                    return False, None

                prev_state = record.state

                # Check legal transition
                if new_state not in _LEGAL_TRANSITIONS.get(record.state, set()):
                    return False, prev_state

                # For DISPATCHING: check not already dispatched
                if new_state == OperationState.DISPATCHING:
                    if record.state == OperationState.DISPATCHING:
                        return False, prev_state  # already dispatching
                    if record.state.is_dispatched:
                        return False, prev_state  # already dispatched
                    if self._conflicting_attempt(record, at_dispatch=True) is not None:
                        return False, prev_state
                    if admission_expired(record, utc_isoformat(self._clock)):
                        return False, prev_state
                    if record.commit_gate_required:
                        consumption = record.commit_consumption_receipt
                        body = consumption.get("body", {}) if isinstance(consumption, dict) else {}
                        if (
                            body.get("decision") != "CONSUMED"
                            or not record.commit_dispatch_claim_id
                            or body.get("dispatch_claim_id") != record.commit_dispatch_claim_id
                            or not commit_gate_verified
                        ):
                            return False, prev_state

                if hold_record is not None and record.hold_record is not None:
                    return False, prev_state
                if changes and record.hold_record is None:
                    return False, prev_state

                # X7: read the clock before any change, so a clock that
                # refuses to stamp leaves the record untouched.
                now = utc_isoformat(self._clock)
                previous_hold_record = record.hold_record
                previous_claimed_by = record.dispatch_claimed_by
                previous_terms = (record.composed_decision, list(record.flag_conditions),
                                  record.flag_conditions_met, list(record.approvals),
                                  record.admission_expires_at, record.effect_evidence)
                previous_updated_at = record.updated_at
                previous_history = list(record.state_history)
                record.state = new_state
                record.updated_at = now
                record.state_history = previous_history + [{"state": new_state.value, "at": now}]
                if hold_record is not None:
                    record.hold_record = hold_record
                elif changes:
                    record.hold_record = replace(record.hold_record, **changes)
                if claimed_by:
                    record.dispatch_claimed_by = claimed_by
                if terms:
                    record.composed_decision = terms["composed_decision"]
                    record.flag_conditions = list(terms["flag_conditions"])
                    # A fresh admission (first or after HOLD) starts with no
                    # acknowledgement: dispatch must obtain it again.
                    record.flag_conditions_met = None
                    record.admission_expires_at = terms["expires_at"]
                if evidence is not None:
                    record.effect_evidence = evidence
                if approvals is not None:
                    record.approvals = [dict(a) for a in approvals]
                try:
                    self._persist()
                except BaseException:
                    # The rename may or may not have completed before a
                    # persistence error (for example, a directory fsync
                    # failure). Reload the durable record so state and metadata
                    # stay paired with whichever side of the atomic replace won.
                    if self._store_path and os.path.exists(self._store_path):
                        self._load()
                    else:
                        record.state = prev_state
                        record.updated_at = previous_updated_at
                        record.state_history = previous_history
                        record.hold_record = previous_hold_record
                        record.dispatch_claimed_by = previous_claimed_by
                        (record.composed_decision, record.flag_conditions,
                         record.flag_conditions_met, record.approvals,
                         record.admission_expires_at, record.effect_evidence) = previous_terms
                    raise
                return True, prev_state
            finally:
                if flock:
                    flock.close()

    def set_budget_flags(self, idempotency_key: str, **flags) -> bool:
        """Atomically persist budget flags and the durable backend reservation identity."""
        allowed = {"budget_reserved", "budget_committed", "reservation_id"}
        unknown = set(flags) - allowed
        if unknown:
            raise ValueError(f"unknown budget flag(s): {sorted(unknown)}")
        if "reservation_id" in flags and not isinstance(flags["reservation_id"], str):
            raise ValueError("reservation_id must be a string")
        for name in ("budget_reserved", "budget_committed"):
            if name in flags and not isinstance(flags[name], bool):
                raise ValueError(f"{name} must be a bool")

        with self._lock:
            if self._corrupted:
                raise RuntimeError(
                    "Registry store is corrupted — refuse to update budget flags."
                )
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                if self._corrupted:
                    raise RuntimeError(
                        "Registry store became corrupted on reload — refuse to update budget flags."
                    )
                record = self._records.get(idempotency_key)
                if record is None:
                    return False

                previous = {name: getattr(record, name) for name in flags}
                for name, value in flags.items():
                    setattr(record, name, bool(value) if name in ("budget_reserved", "budget_committed") else value)
                desired = {name: getattr(record, name) for name in flags}
                try:
                    self._persist()
                except Exception:
                    # Atomic rename may already have installed the new file
                    # before a later directory-fsync error. Determine which
                    # version is visible on disk before telling the caller to
                    # compensate an external budget mutation.
                    if self._store_path and os.path.exists(self._store_path):
                        try:
                            self._load()
                        except Exception:
                            pass
                        durable = self._records.get(idempotency_key)
                        if durable is not None and all(
                            getattr(durable, name) == value
                            for name, value in desired.items()
                        ):
                            # New ownership flags are visible. Treat the update
                            # as committed so callers do not release capacity
                            # while durable state claims to own it.
                            return True
                    current = self._records.get(idempotency_key)
                    if current is not None:
                        for name, value in previous.items():
                            setattr(current, name, value)
                    raise
                return True
            finally:
                if flock:
                    flock.close()

    def _set_immutable_commit_value(
        self,
        idempotency_key: str,
        field_name: str,
        value,
        *,
        require_authorization: bool = False,
        status_field: str | None = None,
        status: str = "",
    ) -> bool:
        """Persist one immutable commit-gate value under the registry lock."""
        with self._lock:
            if self._corrupted:
                raise RuntimeError(
                    "Registry store is corrupted — refuse to update commit authorization."
                )
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                record = self._records.get(idempotency_key)
                if record is None or not record.commit_gate_required:
                    return False
                existing = getattr(record, field_name)
                if existing not in (None, ""):
                    if existing != value:
                        return False
                    if status_field and getattr(record, status_field) != status:
                        setattr(record, status_field, status)
                        self._persist()
                    return True
                if record.state != OperationState.RESERVED:
                    return False
                if require_authorization and record.commit_authorization_receipt is None:
                    return False
                setattr(record, field_name, value)
                if status_field:
                    setattr(record, status_field, status)
                self._persist()
                return True
            finally:
                if flock:
                    flock.close()

    def record_non_execution_attested(
        self, idempotency_key: str, attestation: "NonExecutionAttestation",
    ) -> bool:
        """Persist the proof of non-execution of a dispatched attempt, once.

        Accepted only on DISPATCHING or UNKNOWN (the paths eligible for T7 /
        reconcile-FAILED) and only for this attempt. Once recorded it is never
        replaced; a later call (replay after a crash) is accepted and the first
        attestation stands.

        Only an attestation the runtime has verified is persisted (5.7.6): a
        caller-asserted one raises ``ValueError`` and nothing is recorded.
        """
        attestation.validate()
        if not attestation.verified_by_runtime:
            raise ValueError(
                "non_execution_attested must be verified by the runtime before it is "
                "recorded; a caller-asserted attestation is not proof"
            )
        if attestation.idempotency_key != idempotency_key:
            return False
        value = json.loads(json.dumps(attestation.to_dict(), sort_keys=True))
        with self._lock:
            if self._corrupted:
                raise RuntimeError(
                    "Registry store is corrupted — refuse to record a non-execution attestation."
                )
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                record = self._records.get(idempotency_key)
                if record is None:
                    return False
                if record.non_execution_attested not in (None, {}):
                    # Established once and never replaced: a replay (crash
                    # recovery, a second worker) relies on the first proof.
                    return record.non_execution_attested.get("idempotency_key") == idempotency_key
                if record.state not in (OperationState.DISPATCHING, OperationState.UNKNOWN):
                    return False
                record.non_execution_attested = value
                self._persist()
                return True
            finally:
                if flock:
                    flock.close()

    def record_approval_dialogue(self, idempotency_key: str, *, asked: Iterable[dict] = (),
                                 answered: Iterable[dict] = (),
                                 refuse: Callable[["OperationRecord", dict], str] = lambda _record, _answer: "") -> str:
        """Add what persons were asked about a waiting operation, and what they answered (PA-12).

        Nothing is replaced or removed, and nothing is written twice. Returns why nothing was added, "" otherwise:
        the operation no longer waits, or ``refuse(record, answer)`` says why an answer no longer applies to the
        record as every process has left it.
        """
        with self._lock:
            if self._corrupted:
                raise RuntimeError("Registry store is corrupted — refuse to record an answer.")
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                record = self._records.get(idempotency_key)
                if record is None or not (record.state.is_holding or record.state == OperationState.RESERVED):
                    return "OPERATION_NOT_WAITING"
                answered = list(answered)
                refusal = next(filter(None, (refuse(record, answer) for answer in answered)), "")
                if refusal:
                    return refusal
                before = record.approval_requests, record.approval_answers
                known = {r["hold"] for r in before[0]}, {r["record_sha256"] for r in before[1]}
                new = ([dict(r) for r in asked if r["hold"] not in known[0]],
                       [dict(r) for r in answered if r["record_sha256"] not in known[1]])
                if any(new):
                    record.approval_requests, record.approval_answers = before[0] + new[0], before[1] + new[1]
                    try:
                        self._persist()
                    except BaseException:
                        record.approval_requests, record.approval_answers = before
                        raise
                return ""
            finally:
                if flock:
                    flock.close()

    def _conflicting_attempt(self, record: OperationRecord, *, at_dispatch: bool) -> OperationRecord | None:
        """Another attempt at the same business operation that forbids this one.

        Same ``operation_id``: at admission, any attempt registered before this
        one and not closed without effect; at dispatch, any attempt already
        sent. Attempts wait in registration order, so two never wait for each
        other.

        Without an ``operation_id`` on both sides, the runtime can only notice
        that the action, resource, amount and (non-empty) payload are the same.
        Repeating an identical operation is legitimate, so it stops the second
        one only while the first one's outcome is unknown, or, at dispatch,
        while the first one is being sent.

        Caller holds the registry lock on a fresh view.
        """
        sent = (OperationState.DISPATCHING, OperationState.UNKNOWN)
        named, earlier = record.stated_operation_id, True
        for other in self._records.values():
            if other.idempotency_key == record.idempotency_key:
                earlier = False
                continue
            if other.non_execution_established:
                continue
            if named is not None and other.stated_operation_id is not None:
                if named != other.stated_operation_id:
                    continue
                if other.state in sent or other.state == OperationState.CONFIRMED or (earlier and not at_dispatch):
                    return other
            elif (record.payload_hash != EMPTY_PAYLOAD_HASH
                    and other.state in (sent if at_dispatch else (OperationState.UNKNOWN,))
                    and (other.payload_hash, other.action_type, other.resource_id, other.amount)
                    == (record.payload_hash, record.action_type, record.resource_id, record.amount)):
                return other
        return None

    def conflicting_attempt(self, idempotency_key: str, *, at_dispatch: bool = False) -> OperationRecord | None:
        """See ``_conflicting_attempt``. None when nothing forbids this attempt."""
        with self._lock:
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                if self._corrupted:
                    raise RuntimeError("Registry store is corrupted — cannot look for another attempt.")
                record = self._records.get(idempotency_key)
                return None if record is None else self._conflicting_attempt(record, at_dispatch=at_dispatch)
            finally:
                if flock:
                    flock.close()

    def record_provider_reference(self, idempotency_key: str, reference: str) -> bool:
        """Keep the reference the provider gave for an attempt whose outcome is still open."""
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError("provider_reference must be a non-empty string")
        with self._lock:
            if self._corrupted:
                raise RuntimeError("Registry store is corrupted — refuse to record a provider reference.")
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                record = self._records.get(idempotency_key)
                if record is None or record.state not in (OperationState.DISPATCHING, OperationState.UNKNOWN):
                    return False
                before, record.provider_reference = record.provider_reference, reference
                try:
                    self._persist()
                except BaseException:
                    record.provider_reference = before
                    raise
                return True
            finally:
                if flock:
                    flock.close()

    def append_receipt(self, idempotency_key: str, receipt: Mapping[str, Any]) -> bool:
        """Keep a signed decision receipt with its operation. Receipts are never replaced."""
        value = json.loads(json.dumps(dict(receipt)))
        with self._lock:
            if self._corrupted:
                raise RuntimeError("Registry store is corrupted — refuse to keep a receipt.")
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                record = self._records.get(idempotency_key)
                if record is None:
                    return False
                record.receipts.append(value)
                try:
                    self._persist()
                except BaseException:
                    record.receipts.pop()
                    raise
                return True
            finally:
                if flock:
                    flock.close()

    def record_hold_causes(self, idempotency_key: str, causes: list[dict]) -> bool:
        """Replace the causes of an operation still in HOLD, after a re-adjudication.

        The start of the HOLD and its τ_K do not move: a new cause does not
        give more time. Returns False when the operation is not in HOLD.
        """
        value = json.loads(json.dumps(list(causes)))
        with self._lock:
            if self._corrupted:
                raise RuntimeError("Registry store is corrupted — refuse to record HOLD causes.")
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                record = self._records.get(idempotency_key)
                if record is None or record.state != OperationState.HOLD or record.hold_record is None:
                    return False
                before = record.hold_record.causes
                if before == value:
                    return True
                record.hold_record.causes = value
                try:
                    self._persist()
                except BaseException:
                    record.hold_record.causes = before
                    raise
                return True
            finally:
                if flock:
                    flock.close()

    def record_flag_conditions_met(self, idempotency_key: str, met: Mapping[str, str]) -> bool:
        """Persist how each declared FLAG condition was acknowledged at dispatch.

        ``met`` maps every condition recorded at admission to a non-empty
        statement of who or what established it. Accepted once, on a RESERVED
        operation, and only when it covers every declared condition exactly.
        """
        if not isinstance(met, Mapping) or not met:
            raise ValueError("flag_conditions_met must map each declared condition to a statement")
        for condition, statement in met.items():
            if not isinstance(condition, str) or not condition.strip():
                raise ValueError("flag_conditions_met keys must be the declared conditions")
            if not isinstance(statement, str) or not statement.strip():
                raise ValueError(f"flag_conditions_met[{condition!r}] must say how the condition was met")
        value = json.loads(json.dumps(dict(met), sort_keys=True))
        with self._lock:
            if self._corrupted:
                raise RuntimeError(
                    "Registry store is corrupted — refuse to record FLAG condition acknowledgement."
                )
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                record = self._records.get(idempotency_key)
                if record is None:
                    return False
                if record.flag_conditions_met not in (None, {}):
                    # Recorded once: a replay of the same statement is accepted
                    # in any state, another statement never replaces it.
                    return record.flag_conditions_met == value
                if record.state != OperationState.RESERVED:
                    return False
                if set(record.flag_conditions) != set(value):
                    return False
                record.flag_conditions_met = value
                self._persist()
                return True
            finally:
                if flock:
                    flock.close()

    def record_commit_authorization_request(
        self, idempotency_key: str, request: dict,
    ) -> bool:
        """Persist the immutable request before contacting the authority."""
        canonical = json.loads(json.dumps(request, sort_keys=True))
        return self._set_immutable_commit_value(
            idempotency_key, "commit_authorization_request", canonical,
            status_field="commit_authorization_status",
            status="TRUST_COMMITTING",
        )

    def record_commit_authorization_receipt(
        self, idempotency_key: str, receipt: dict,
    ) -> bool:
        """Persist the authority's signed decision without allowing replacement."""
        canonical = json.loads(json.dumps(receipt, sort_keys=True))
        body = canonical.get("body", {}) if isinstance(canonical, dict) else {}
        decision = body.get("decision")
        return self._set_immutable_commit_value(
            idempotency_key, "commit_authorization_receipt", canonical,
            status_field="commit_authorization_status",
            status="TRUST_COMMITTED" if decision == "AUTHORIZED" else "HOLD",
        )

    def ensure_commit_dispatch_claim(
        self, idempotency_key: str, claim_id: str,
    ) -> tuple[bool, str]:
        """Claim one stable dispatch identity before consuming authorization."""
        if not isinstance(claim_id, str) or not claim_id:
            raise ValueError("dispatch claim identity must be non-empty")
        with self._lock:
            if self._corrupted:
                raise RuntimeError(
                    "Registry store is corrupted — refuse to claim commit authorization."
                )
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                record = self._records.get(idempotency_key)
                if (
                    record is None
                    or not record.commit_gate_required
                    or record.state != OperationState.RESERVED
                    or record.commit_authorization_receipt is None
                ):
                    return False, ""
                if record.commit_dispatch_claim_id:
                    return True, record.commit_dispatch_claim_id
                record.commit_dispatch_claim_id = claim_id
                self._persist()
                return True, claim_id
            finally:
                if flock:
                    flock.close()

    def record_commit_consumption_receipt(
        self, idempotency_key: str, receipt: dict,
    ) -> bool:
        """Persist the signed single-consumption result before dispatch claim."""
        canonical = json.loads(json.dumps(receipt, sort_keys=True))
        body = canonical.get("body", {}) if isinstance(canonical, dict) else {}
        record = self.get(idempotency_key)
        if (
            record is None
            or not record.commit_dispatch_claim_id
            or body.get("dispatch_claim_id") != record.commit_dispatch_claim_id
        ):
            return False
        return self._set_immutable_commit_value(
            idempotency_key,
            "commit_consumption_receipt",
            canonical,
            require_authorization=True,
            status_field="commit_consumption_status",
            status="TRUST_CONSUMED" if body.get("decision") == "CONSUMED" else "HOLD",
        )

    def record_commit_gate_status(
        self,
        idempotency_key: str,
        *,
        phase: str,
        status: str,
        reason: str,
        security_event: bool = False,
    ) -> bool:
        """Persist a bounded trust-gate non-success state and audit event."""
        if phase not in {"authorization", "consumption"}:
            raise ValueError("invalid commit-gate phase")
        if (
            not isinstance(status, str)
            or not status
            or len(status) > 64
            or not status.replace("_", "").isalnum()
        ):
            raise ValueError("invalid commit-gate status")
        if not isinstance(reason, str):
            reason = str(reason)
        reason = reason[:512]
        status_field = (
            "commit_authorization_status"
            if phase == "authorization"
            else "commit_consumption_status"
        )
        with self._lock:
            if self._corrupted:
                raise RuntimeError(
                    "Registry store is corrupted — refuse to update commit-gate status."
                )
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                record = self._records.get(idempotency_key)
                if record is None or not record.commit_gate_required:
                    return False
                setattr(record, status_field, status)
                record.commit_gate_last_reason = reason
                next_sequence = (
                    record.commit_gate_events[-1].get("sequence", 0) + 1
                    if record.commit_gate_events
                    else 1
                )
                event = {
                    "sequence": next_sequence,
                    "phase": phase,
                    "status": status,
                    "reason": reason,
                    "security_event": bool(security_event),
                }
                if not record.commit_gate_events or record.commit_gate_events[-1] != event:
                    record.commit_gate_events.append(event)
                    if len(record.commit_gate_events) > 128:
                        record.commit_gate_events = record.commit_gate_events[-128:]
                self._persist()
                return True
            finally:
                if flock:
                    flock.close()

    def find_by_state(self, state: OperationState) -> list[OperationRecord]:
        """Find all operations in a given state. Used for recovery.

        Cross-process safe: reloads from disk under the file lock so that
        operations registered by other processes are visible.
        """
        with self._lock:
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                return [r for r in self._records.values() if r.state == state]
            finally:
                if flock:
                    flock.close()

    def find_unresolved(self) -> list[OperationRecord]:
        """Find all operations that may have been dispatched but are not confirmed.

        Per review 3 §1: recovery must find DISPATCHING and UNKNOWN operations
        and reconcile them, not blindly resend.

        Cross-process safe: reloads from disk under the file lock so that
        operations left DISPATCHING by a crashed process are visible.
        """
        with self._lock:
            flock = self._lock_file()
            try:
                if self._store_path and os.path.exists(self._store_path):
                    self._load()
                return [r for r in self._records.values()
                        if r.state in (OperationState.DISPATCHING, OperationState.UNKNOWN)]
            finally:
                if flock:
                    flock.close()

    @property
    def record_count(self) -> int:
        with self._lock:
            if self._store_path and os.path.exists(self._store_path):
                self._load()
            return len(self._records)

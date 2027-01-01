# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
# This module is an extension on top of KB3 and TENIR 2.0 schema 1.2.
# It is NOT canonical, NOT doctrinal. It carries implementation-level
# governance enforcement authority only.
"""HOLD lifecycle manager — governed state for suspended operations.

Per doctrine v7.1 §6 and Blueprint v4.4:

    HOLD is a first-class protocol state — a designed suspension of agency
    under pressure, not a system failure. The operation is not denied; it
    is pending evidence or review.

HOLD vs QUARANTINE_LOCK (v7.1 §6):
    HOLD withholds admission for the specific decision at issue while the
    evidence or governance question remains unresolved. It is a disposition,
    not automatically a persistent LEI-level quarantine.

    QUARANTINE_LOCK blocks ALL new attempt admission and execution dispatch
    for the LEI until an authorized release or resolution transition succeeds.

HOLD exit paths (from the doctrine):
    1. Evidence becomes sufficient → re-adjudicate → RESERVED (PASS/FLAG)
    2. τ_K expires (unresolved HOLD) → FAIL-CLOSED → FAILED
    3. Escalation → ESCALATED (absorbing until authorized exit)
    4. Authorized exit from ESCALATED → HOLD (with ExitReceipt); fresh
       re-adjudication is required before RESERVED admission
    5. Authorized exit from ESCALATED → FAILED (with ExitReceipt, if denied)

    Time-based exit from ESCALATED is REJECTED: τ_K expiry produces UNKNOWN,
    not resolution (v7.1 §19).

ESCALATED is absorbing:
    It remains until an authorization model defines who signs, under what
    scope, and with which receipt (v7.1 §19). No automatic time-based exit.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

from ..runtime_clock import utc_isoformat
from .registry import (
    DurableOperationRegistry,
    OperationRecord,
    OperationState,
    HoldRecord,
    ExitReceipt,
)


def _utc_now() -> str:
    """Return current UTC time as ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _utc_now_seconds() -> float:
    """Return current UTC time as epoch seconds (for τ_K calculations)."""
    return datetime.now(timezone.utc).timestamp()


def missing_exit_fields(authorized_by: str, scope: str, authorization: str, reason: str) -> str:
    """PA-12: a yes and a no both carry a name, a scope, a mandate reference and a motive. "" when complete."""
    missing = [name for name, value in (("authorized_by", authorized_by), ("scope", scope),
                                        ("authorization", authorization), ("reason", reason))
               if not str(value or "").strip()]
    return f"authorize_exit requires {', '.join(missing)}." if missing else ""


class HoldManager:
    """Manages the HOLD lifecycle for operations in the durable registry.

    This is NOT a replacement for the governor's adjudicate() — it manages
    the persistent HOLD state that follows a HOLD decision. The governor
    produces the decision; the HoldManager manages the governed lifecycle.

    Per KB3: implementation states must not be rendered as doctrine. This
    class holds implementation-level governance enforcement authority only.
    """

    def __init__(self, registry: DurableOperationRegistry):
        self._registry = registry

    # X7 (5.8 development line): HOLD times (hold_start, escalated_at,
    # receipts) and the τ_K check read the deployment's runtime clock, the
    # one the registry stamps with (None: system time, UTC, as in 5.7.7).
    # One deployment, one time source.
    def _clock(self):
        return getattr(self._registry, "clock", None)

    def _now(self) -> str:
        clock = self._clock()
        return _utc_now() if clock is None else utc_isoformat(clock)

    def _now_seconds(self) -> float:
        clock = self._clock()
        return _utc_now_seconds() if clock is None else datetime.fromisoformat(utc_isoformat(clock)).timestamp()

    def enter_hold(
        self,
        idempotency_key: str,
        tau_k_seconds: float = 0.0,
        tau_k_source: str = "",
        causes: list[dict] | None = None,
    ) -> dict[str, Any]:
        """Transition an operation from CREATED to HOLD.

        Creates a HoldRecord with the temporal validity bound τ_K.

        No generic τ_K default is imposed. Scenario callers may explicitly
        pass 3600 seconds (1 hour) for a meaningful demonstration horizon.
        Production callers should pass an organization-owned SLA explicitly.

        ``causes`` (why the operation waits, see composition.hold_detail) is
        kept in the same registry write as the transition.

        Returns a dict with:
            - entered: bool (whether the transition succeeded)
            - operation_state: str (current state)
            - hold_record: dict | None (hold metadata if entered)
            - reason: str (explanation if not entered)
        """
        record = self._registry.get(idempotency_key)
        if record is None:
            return {
                "entered": False,
                "operation_state": None,
                "hold_record": None,
                "reason": f"Operation '{idempotency_key}' not found.",
            }

        if record.state != OperationState.CREATED:
            return {
                "entered": False,
                "operation_state": record.state.value,
                "hold_record": record.hold_record.to_dict() if record.hold_record else None,
                "reason": f"Operation is in state {record.state.value}, not CREATED.",
            }

        hold_record = HoldRecord(
            hold_start=self._now(),
            tau_k_seconds=tau_k_seconds,
            tau_k_source=tau_k_source,
            causes=json.loads(json.dumps(list(causes or ()))),
        )
        success, _prev = self._registry.transition_to(
            idempotency_key, OperationState.HOLD, hold_record=hold_record,
        )
        if not success:
            current = self._registry.get(idempotency_key)
            return {
                "entered": False,
                "operation_state": current.state.value if current else None,
                "hold_record": None,
                "reason": "Transition CREATED → HOLD failed.",
            }

        return {
            "entered": True,
            "operation_state": OperationState.HOLD.value,
            "hold_record": hold_record.to_dict(),
            "reason": "Operation entered HOLD state.",
        }

    def resolve_hold(self, idempotency_key: str) -> dict[str, Any]:
        """Reject direct HOLD resolution outside the governor's re-adjudication path.

        A HoldManager-only call cannot prove that fresh scoring and membrane
        adjudication produced PASS or FLAG. Call Governor.resolve_hold() with
        the passage and updated evidence instead.
        """
        record = self._registry.get(idempotency_key)
        if record is None:
            return {
                "resolved": False,
                "operation_state": None,
                "reason": f"Operation '{idempotency_key}' not found.",
            }

        state = record.state.value
        if record.state != OperationState.HOLD:
            return {
                "resolved": False,
                "operation_state": state,
                "reason": f"Operation is in state {state}, not HOLD.",
            }

        return {
            "resolved": False,
            "operation_state": state,
            "reason": (
                "Direct HoldManager resolution is disabled. Use "
                "Governor.resolve_hold() with a passage and updated evidence "
                "so fresh adjudication is enforced."
            ),
        }

    def escalate_hold(
        self,
        idempotency_key: str,
        escalated_by: str = "",
    ) -> dict[str, Any]:
        """Transition HOLD → ESCALATED.

        Per v7.1 §19: ESCALATED has no time-based resolution. It remains
        pending authorization; once τ_K is exhausted, expire_escalated()
        transitions it to UNKNOWN, not to a resolved or executable state. An
        early end is cancel_escalation(), by an authority.

        Per Blueprint v4.4: Escalate strategy = HOLD global + escalation
        to Risk Officer.

        Returns a dict with:
            - escalated: bool
            - operation_state: str
            - reason: str
        """
        record = self._registry.get(idempotency_key)
        if record is None:
            return {"escalated": False, "operation_state": None,
                    "reason": f"Operation '{idempotency_key}' not found."}

        if record.state != OperationState.HOLD:
            return {"escalated": False, "operation_state": record.state.value,
                    "reason": f"Operation is in state {record.state.value}, not HOLD."}

        success, _prev = self._registry.transition_to(
            idempotency_key,
            OperationState.ESCALATED,
            hold_record_changes={
                "escalated_at": self._now(),
                "escalated_by": escalated_by,
                "exit_reason": "escalated",
            },
        )
        current = self._registry.get(idempotency_key)
        return {
            "escalated": success,
            "operation_state": current.state.value if current else None,
            "reason": "Hold escalated to Risk Officer — ESCALATED is absorbing." if success
                      else "Transition HOLD → ESCALATED failed.",
        }

    def authorize_exit(
        self,
        idempotency_key: str,
        authorized_by: str,
        scope: str,
        authorization: str,
        reason: str = "",
        approve: bool = True,
    ) -> dict[str, Any]:
        """Exit from ESCALATED state, with the authorization recorded as supplied.

        Per v7.1 §19: ESCALATED remains absorbing until an authorization model
        defines who signs, under what scope, and with which receipt. This
        method does not implement that model: the three strings below are
        written into the ExitReceipt as given (``verification`` DECLARED), and
        none of them is verified (declared limit, CHANGELOG 5.7.7). An exit
        without one of them, or without ``reason``, is refused, whether it
        approves or denies (PA-12). The operator-authentication
        ceremony of Blueprint v4.4 §5 (G-R5-001) is not performed here.

        Args:
            authorized_by: who claims to authorize the exit (recorded, not verified)
            scope: scope of the claimed authorization (recorded, not verified)
            authorization: reference of the claimed mechanism (recorded, not verified)
            reason: why the exit is requested
            approve: True → transition to HOLD (authorization recorded,
                     fresh re-adjudication required before admission);
                     False → transition to FAILED (deny)

        Returns a dict with:
            - exited: bool
            - operation_state: str
            - execution_record: "CONFIRMED_NONEXECUTION" after a denial, else None
            - exit_receipt: dict | None
            - reason: str
        """
        record = self._registry.get(idempotency_key)
        if record is None:
            return {"exited": False, "operation_state": None,
                    "exit_receipt": None,
                    "reason": f"Operation '{idempotency_key}' not found."}

        if record.state != OperationState.ESCALATED:
            return {"exited": False, "operation_state": record.state.value,
                    "exit_receipt": None,
                    "reason": f"Operation is in state {record.state.value}, not ESCALATED."}

        missing = missing_exit_fields(authorized_by, scope, authorization, reason)
        if missing:
            return {"exited": False, "operation_state": record.state.value, "exit_receipt": None,
                    "reason": missing}

        if approve and self._registry.quarantine_is_active():
            return {
                "exited": False,
                "operation_state": record.state.value,
                "exit_receipt": None,
                "reason": "QUARANTINE_LOCK is active; authorized exit remains pending.",
            }

        receipt = ExitReceipt(
            authorized_by=authorized_by,
            scope=scope,
            timestamp=self._now(),
            authorization=authorization,
            reason=reason,
        )

        target_state = OperationState.HOLD if approve else OperationState.FAILED
        changes = {"exit_receipt": receipt, "exit_reason": "authorized_exit"}
        if not approve:
            # Decision B3: an escalated attempt was never dispatched, so a
            # denial establishes its non-execution, as τ_K and
            # cancel_escalation already record. FAILED is the runtime label.
            changes["execution_record"] = "CONFIRMED_NONEXECUTION"
        success, _prev = self._registry.transition_to(
            idempotency_key,
            target_state,
            hold_record_changes=changes,
        )
        current = self._registry.get(idempotency_key)

        return {
            "exited": success,
            "operation_state": current.state.value if current else None,
            "execution_record": ("CONFIRMED_NONEXECUTION" if success and not approve else None),
            "exit_receipt": receipt.to_dict() if success else None,
            "reason": f"Authorized exit ({'approved' if approve else 'denied'}) by {authorized_by}." if success
                      else f"Transition ESCALATED → {target_state.value} failed.",
        }

    def expire_hold(self, idempotency_key: str) -> dict[str, Any]:
        """Transition HOLD → FAILED when τ_K is exhausted.

        Per doctrine: when τ_K expires on an unresolved HOLD, the default
        behavior is FAIL-CLOSED: the action is rejected. This is NOT a
        resolution — it is a fail-closed rejection.

        Per Blueprint v4.4: τ_K de composition expiré → Fail-Closed Collectif.

        Returns a dict with:
            - expired: bool
            - operation_state: str
            - reason: str
        """
        record = self._registry.get(idempotency_key)
        if record is None:
            return {"expired": False, "operation_state": None,
                    "reason": f"Operation '{idempotency_key}' not found."}

        if record.state != OperationState.HOLD:
            return {"expired": False, "operation_state": record.state.value,
                    "reason": f"Operation is in state {record.state.value}, not HOLD."}

        expiry = self.check_tau_k_expiry(idempotency_key)
        if not expiry["expired"]:
            return {
                "expired": False,
                "operation_state": record.state.value,
                "reason": expiry["reason"],
            }

        # Decision B3: a HOLD was never dispatched, so its expiry establishes
        # non-execution, recorded with the disposition, as the advance points
        # and expire_escalated record theirs (RFC-4 v0.3 §2.2/§2.3).
        success, _prev = self._registry.transition_to(
            idempotency_key,
            OperationState.FAILED,
            hold_record_changes={
                "exit_reason": "expired",
                "exhaustion_disposition": "fail-closed",
                "exhausted_at": "expire_hold",
                "execution_record": "CONFIRMED_NONEXECUTION",
            },
        )
        current = self._registry.get(idempotency_key)
        return {
            "expired": success,
            "operation_state": current.state.value if current else None,
            "hold_outcome": "EXPIRED" if success else None,
            "execution_record": "CONFIRMED_NONEXECUTION" if success else None,
            "reason": "τ_K exhausted — FAIL-CLOSED rejection (not a resolution)." if success
                      else "Transition HOLD → FAILED failed.",
        }

    def expire_escalated(self, idempotency_key: str) -> dict[str, Any]:
        """Transition ESCALATED → UNKNOWN when τ_K is exhausted on an escalated hold.

        Time-driven, like ``expire_hold``: it refuses before the bound (and when
        no bound is set). Ending an escalation early is an authority's act and
        goes through ``cancel_escalation`` (actor, reason, decision), never
        through this verb, so that no expiry is recorded that did not happen.

        Per v7.1 §19 the runtime label stays UNKNOWN. An ESCALATED operation
        has not reached dispatch, so the record also says
        ``execution_record="CONFIRMED_NONEXECUTION"``.

        Returns a dict with:
            - expired: bool
            - operation_state: str
            - execution_record: str | None
            - reason: str
        """
        record = self._registry.get(idempotency_key)
        if record is None:
            return {"expired": False, "operation_state": None, "execution_record": None,
                    "reason": f"Operation '{idempotency_key}' not found."}

        if record.state != OperationState.ESCALATED:
            return {"expired": False, "operation_state": record.state.value,
                    "execution_record": None,
                    "reason": f"Operation is in state {record.state.value}, not ESCALATED."}

        expiry = self.check_tau_k_expiry(idempotency_key)
        if not expiry["expired"]:
            return {"expired": False, "operation_state": record.state.value,
                    "execution_record": None, "reason": expiry["reason"]}

        success, _prev = self._registry.transition_to(
            idempotency_key,
            OperationState.UNKNOWN,
            hold_record_changes={
                "exit_reason": "expired_escalated",
                "execution_record": "CONFIRMED_NONEXECUTION",
            },
        )
        current = self._registry.get(idempotency_key)
        return {
            "expired": success,
            "operation_state": current.state.value if current else None,
            "execution_record": "CONFIRMED_NONEXECUTION" if success else None,
            "reason": "τ_K exhausted on ESCALATED — UNKNOWN (runtime label), never dispatched "
                      "(CONFIRMED_NONEXECUTION)." if success
                      else "Transition ESCALATED → UNKNOWN failed.",
        }

    def cancel_escalation(
        self,
        idempotency_key: str,
        cancelled_by: str,
        reason: str,
        decision: str,
    ) -> dict[str, Any]:
        """End an escalation before its bound, by an authority: ESCALATED → FAILED.

        Requires an actor, a reason and a decision reference; all three are kept
        in an ExitReceipt on the HoldRecord. Terminal for this attempt identity;
        never dispatched, so ``execution_record="CONFIRMED_NONEXECUTION"``.
        """
        record = self._registry.get(idempotency_key)
        if record is None:
            return {"cancelled": False, "operation_state": None, "execution_record": None,
                    "reason": f"Operation '{idempotency_key}' not found."}
        if record.state != OperationState.ESCALATED:
            return {"cancelled": False, "operation_state": record.state.value,
                    "execution_record": None,
                    "reason": f"Operation is in state {record.state.value}, not ESCALATED."}
        missing = [name for name, value in (("cancelled_by", cancelled_by), ("reason", reason),
                                            ("decision", decision)) if not str(value or "").strip()]
        if missing:
            return {"cancelled": False, "operation_state": record.state.value,
                    "execution_record": None,
                    "reason": f"cancel_escalation requires {', '.join(missing)}."}

        receipt = ExitReceipt(
            authorized_by=cancelled_by,
            scope="cancel_escalation",
            timestamp=self._now(),
            authorization=decision,
            reason=reason,
        )
        success, _prev = self._registry.transition_to(
            idempotency_key,
            OperationState.FAILED,
            hold_record_changes={
                "exit_receipt": receipt,
                "exit_reason": "cancelled",
                "execution_record": "CONFIRMED_NONEXECUTION",
            },
        )
        current = self._registry.get(idempotency_key)
        return {
            "cancelled": success,
            "operation_state": current.state.value if current else None,
            "execution_record": "CONFIRMED_NONEXECUTION" if success else None,
            "exit_receipt": receipt.to_dict() if success else None,
            "reason": f"Escalation cancelled by {cancelled_by}: {reason}" if success
                      else "Transition ESCALATED → FAILED failed.",
        }

    def check_tau_k_expiry(self, idempotency_key: str, current_epoch: float | None = None) -> dict[str, Any]:
        """Check whether τ_K has expired for a HOLD or ESCALATED operation.

        Returns a dict with:
            - expired: bool (whether τ_K has expired)
            - operation_state: str
            - tau_k_remaining: float (seconds remaining, or 0)
            - reason: str
        """
        record = self._registry.get(idempotency_key)
        if record is None:
            return {"expired": False, "operation_state": None,
                    "tau_k_remaining": 0.0,
                    "reason": f"Operation '{idempotency_key}' not found."}

        if record.state not in (OperationState.HOLD, OperationState.ESCALATED):
            return {"expired": False, "operation_state": record.state.value,
                    "tau_k_remaining": 0.0,
                    "reason": f"Operation is in state {record.state.value}, not in HOLD lifecycle."}

        if not record.hold_record or record.hold_record.tau_k_seconds <= 0:
            return {"expired": False, "operation_state": record.state.value,
                    "tau_k_remaining": 0.0,
                    "reason": "No τ_K bound set — cannot check expiry."}

        now = current_epoch or self._now_seconds()
        hold_start_epoch = datetime.fromisoformat(
            record.hold_record.hold_start
        ).timestamp()
        elapsed = now - hold_start_epoch
        remaining = record.hold_record.tau_k_seconds - elapsed

        return {
            "expired": remaining <= 0,
            "operation_state": record.state.value,
            "tau_k_remaining": max(0.0, remaining),
            "reason": f"τ_K remaining: {max(0.0, remaining):.1f}s" if remaining > 0
                      else f"τ_K exhausted (elapsed {elapsed:.1f}s, bound {record.hold_record.tau_k_seconds}s)",
        }

    def get_hold_record(self, idempotency_key: str) -> HoldRecord | None:
        """Retrieve the HoldRecord for an operation, if any."""
        record = self._registry.get(idempotency_key)
        if record is None:
            return None
        return record.hold_record

    def find_holds(self) -> list[OperationRecord]:
        """Find all operations currently in HOLD state."""
        return self._registry.find_by_state(OperationState.HOLD)

    def find_escalated(self) -> list[OperationRecord]:
        """Find all operations currently in ESCALATED state."""
        return self._registry.find_by_state(OperationState.ESCALATED)

    def find_unresolved_holds(self) -> list[OperationRecord]:
        """Find all operations in HOLD or ESCALATED state.

        Per review 3: recovery must find unresolved operations and report them.
        HOLD operations need evidence or τ_K check; ESCALATED operations need
        authorized exit.
        """
        holds = self._registry.find_by_state(OperationState.HOLD)
        escalated = self._registry.find_by_state(OperationState.ESCALATED)
        return holds + escalated

"""Governance policy — explicit, versioned, configurable.

Per review 2 §3: the 85% budget escalation threshold is a configurable, versioned
policy parameter, not a universal safety boundary. It must be explicit and
testable at boundary conditions.
"""
# Profile: agentic-governance-profile-v1.0.0
# Compliance class: profile-bound
# This module is an extension on top of KB3 and TENIR 2.0 schema 1.2.
# It is NOT canonical, NOT doctrinal. It carries implementation-level
# governance enforcement authority only.
#
# Execution verdict and posture are distinct fields. They are computed
# and returned separately; this module does not map one onto the other.
#   Verdict (what is): PASS / FLAG / HOLD / HARD_VETO
#   Posture (what we do): NORMAL / CAUTION / HOLDING-FIRST
# schema_adapter.py returns posture in its own field.
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class CompositionPolicy:
    """Versioned policy contract for the composition layer.

    Attributes:
        version: Policy version string for ledger binding and audit.
        budget_escalation_threshold: Budget utilization fraction (0.0–1.0) above
            which a FLAG from either kernel escalates to HOLD. Default 0.85.
        fail_closed_on_error: If True (default), any kernel exception or
            indeterminate result produces HOLD, never PASS.
        retain_all_reasons: If True (default), the composed rationale retains
            both the HARD_VETO reason and the HOLD reason when they coexist.
        revalidate_budget_at_dispatch: If True (default), budget is rechecked
            at the execution boundary, not just at adjudication time.
        hold_tau_k_seconds: Fail-safe bound, in seconds, on how long a HOLD
            created by this governor may wait for its human resolution (τ_K).
            None (default) declares no bound: the governor then invents none,
            and behaviour is unchanged from 5.7.0. When set, its exhaustion
            refuses alone wherever the held operation could advance
            (re-adjudication, authorized exit, dispatch): the operation fails
            closed and its reservation is released. No timer is required.
        hold_tau_k_source: Where the organization derived τ_K from (SLA,
            regulation, ...). Recorded on each HOLD. Required with
            hold_tau_k_seconds, so that a bound is never anonymous.
        flag_conditions: The explicit conditions or supervision under which a
            FLAG authorizes (RFC-0 §4), declared by the deployment. Copied onto
            every FLAG result (``flag_conditions``) and into its ledgered
            rationale. Since 5.7.6 they are enforced: a FLAG admits only when
            the policy declares at least one condition (with the empty default
            a FLAG is held, not admitted), and the dispatch of a FLAG-admitted
            operation requires every declared condition to be acknowledged
            (``flag_conditions_met``), which is persisted and ledgered. The
            runtime still invents no condition.
        revalidate_mandate_at_dispatch: If True (default), the default dispatch
            path re-validates, before the DISPATCHING claim, the mandate that
            admitted the operation: the acting agent is still registered, the
            delegation in scope is still trusted, the budget still covers the
            amount (a lowered limit refuses), and the composition policy
            version is the one that admitted. A change refuses fail-closed:
            the reservation is released and the attempt ends FAILED with
            CONFIRMED_NONEXECUTION. False restores the 5.7.5 behaviour, where
            a mandate withdrawn after admission could still dispatch.
        admission_validity_seconds: How long an admission allows a dispatch,
            from the moment it is granted. None (default) declares no bound:
            the runtime invents none. When set, an admission that has expired
            refuses fail-closed at dispatch, like a withdrawn mandate, whatever
            ``revalidate_mandate_at_dispatch`` says. τ_K bounds the wait before
            an admission; this bounds the admission itself.
    """
    version: str = "composition-v1.0.0"
    budget_escalation_threshold: float = 0.85
    fail_closed_on_error: bool = True
    retain_all_reasons: bool = True
    revalidate_budget_at_dispatch: bool = True
    hold_tau_k_seconds: float | None = None
    hold_tau_k_source: str = ""
    flag_conditions: tuple[str, ...] = ()
    revalidate_mandate_at_dispatch: bool = True
    admission_validity_seconds: float | None = None
    # Full verification of the decision ledger (every entry, every link, from
    # GENESIS) before every dispatch. The per-decision `ledger_valid` is
    # incremental since the 5.7.7 candidate; this one closes its declared
    # limit at the only step with an external effect (author's decision of
    # 2026-11-23). Linear in the ledger, once per dispatch. False leaves the
    # full verification to the caller (verify_ledger()).
    ledger_full_verification_at_dispatch: bool = True

    def validate(self) -> None:
        if not isinstance(self.revalidate_mandate_at_dispatch, bool):
            raise ValueError("revalidate_mandate_at_dispatch must be a bool")
        if not isinstance(self.ledger_full_verification_at_dispatch, bool):
            raise ValueError("ledger_full_verification_at_dispatch must be a bool")
        assert 0.0 <= self.budget_escalation_threshold <= 1.0, (
            "budget_escalation_threshold must be in [0.0, 1.0]"
        )
        if self.admission_validity_seconds is not None:
            validity = self.admission_validity_seconds
            if (isinstance(validity, bool) or not isinstance(validity, (int, float))
                    or not math.isfinite(validity) or validity <= 0):
                raise ValueError("admission_validity_seconds must be a finite number of seconds > 0, or None")
        if self.hold_tau_k_seconds is not None:
            tau = self.hold_tau_k_seconds
            if isinstance(tau, bool) or not isinstance(tau, (int, float)):
                raise ValueError("hold_tau_k_seconds must be a number of seconds or None")
            if not math.isfinite(tau) or tau <= 0:
                raise ValueError("hold_tau_k_seconds must be finite and > 0, or None")
            if not str(self.hold_tau_k_source).strip():
                raise ValueError("hold_tau_k_source is required when hold_tau_k_seconds is set")
        if not isinstance(self.flag_conditions, tuple) or not all(
            isinstance(c, str) and c.strip() for c in self.flag_conditions
        ):
            raise ValueError("flag_conditions must be a tuple of non-empty strings")
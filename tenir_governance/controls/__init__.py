"""Controls produced by the REG Translation Studio, read by the runtime (5.8 development line).

``journal``: the journal of a deployment, written from the runtime's own
records (candidate requirement X7), and its seal.

``gate``: the control gate. A Studio control file and its gate contract
(``reg-translation-studio/contrat-porte/0.5-projet``, or ``0.4-projet``, ``0.3-projet``, ``0.2-projet``) are verified at load
and evaluated before admission (PRE_ADMISSION) or before dispatch
(PRE_DISPATCH), in SHADOW or ENFORCE mode; the outcome can only take
permission away.

``approval``: a mandated person's signed yes or no to one operation the gate
holds, verified by the deployment, refused by default.

``refusal_report``: what the gate's holds have cost so far, per control.

``observation``: the same verified controls run on the whole journal, with the
business events the deployment passes. It observes and decides nothing.

Nothing in this package is released: it belongs to a local 5.8 development
line, and every control it reads is a candidate, not admitted.
"""
from .journal import export_journal, journal_bytes, runtime_events, seal_journal
from .approval import ApprovalRequest, ApprovalVerdict, ApprovalVerifier
from .refusal_report import refusal_report
from .observation import BusinessEventError, observe
from .gate import (
    ContractError, ControlGate, GateContract, GateEvaluation, GateReport,
    ENFORCE, ESCALATE, HOLD, NO_OBJECTION, PRE_ADMISSION, PRE_DISPATCH, SHADOW,
)

__all__ = [
    "export_journal", "journal_bytes", "runtime_events", "seal_journal",
    "ApprovalRequest", "ApprovalVerdict", "ApprovalVerifier", "refusal_report",
    "BusinessEventError", "observe",
    "ContractError", "ControlGate", "GateContract", "GateEvaluation", "GateReport",
    "ENFORCE", "ESCALATE", "HOLD", "NO_OBJECTION", "PRE_ADMISSION", "PRE_DISPATCH", "SHADOW",
]

"""Controls produced by the REG Translation Studio, read by the runtime (5.8 development line).

``journal``: the journal of a deployment, written from the runtime's own
records (candidate requirement X7).

``gate``: the control gate. A Studio control file and its gate contract
(``reg-translation-studio/contrat-porte/0.4-projet``, or ``0.3-projet``, ``0.2-projet``) are verified at load
and evaluated before admission (PRE_ADMISSION) or before dispatch
(PRE_DISPATCH), in SHADOW or ENFORCE mode; the outcome can only take
permission away.

Nothing in this package is released: it belongs to a local 5.8 development
line, and every control it reads is a candidate, not admitted.
"""
from .journal import export_journal, runtime_events
from .gate import (
    ContractError, ControlGate, GateContract, GateEvaluation, GateReport,
    ENFORCE, ESCALATE, HOLD, NO_OBJECTION, PRE_ADMISSION, PRE_DISPATCH, SHADOW,
)

__all__ = [
    "export_journal", "runtime_events",
    "ContractError", "ControlGate", "GateContract", "GateEvaluation", "GateReport",
    "ENFORCE", "ESCALATE", "HOLD", "NO_OBJECTION", "PRE_ADMISSION", "PRE_DISPATCH", "SHADOW",
]

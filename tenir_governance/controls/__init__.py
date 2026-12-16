"""Controls produced by the REG Translation Studio, read by the runtime (5.8 development line).

``journal``: the journal of a deployment, written from the runtime's own
records (candidate requirement X7).

Nothing in this package is released: it belongs to a local 5.8 development
line, and every control it reads is a candidate, not admitted.
"""
from .journal import export_journal, runtime_events

__all__ = ["export_journal", "runtime_events"]

"""Runtime clock (5.8 development line, candidate requirement X7).

One clock per deployment stamps what the runtime records: the lifecycle of
each operation in the operation registry (``created_at``, ``updated_at``,
``state_history``) and each entry of the decision ledger. The default is the
system clock in UTC. A deployment may inject its own clock (a replay, a test,
a simulated timeline): a callable without arguments that returns a
timezone-aware ``datetime``. A naive datetime, or anything else, is refused:
the runtime does not guess a time zone.

Declared limits: a wall clock, not a monotonic one. A clock stepped back by
the operating system shows as a decreasing time in the records; nothing hides
or corrects it. The time is the instant the runtime records an event, not the
instant an external effect happened at a provider. Times outside the registry
and the ledger (HOLD lifecycle, attestations, tau_K) still read the system
clock in this development line.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

Clock = Callable[[], datetime]


def system_clock() -> datetime:
    """The default clock: the system time, in UTC."""
    return datetime.now(timezone.utc)


def utc_isoformat(clock: Clock | None = None) -> str:
    """Read ``clock`` (the system clock when None) as ISO 8601 in UTC.

    Raises ValueError when the clock does not return a timezone-aware
    datetime, so a misconfigured clock refuses to stamp instead of stamping
    a guess.
    """
    now = (clock or system_clock)()
    if not isinstance(now, datetime):
        raise ValueError(
            "The runtime clock must return a timezone-aware datetime, "
            f"not {type(now).__name__}."
        )
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("The runtime clock returned a datetime without a time zone.")
    return now.astimezone(timezone.utc).isoformat()


def whole_second_utc(text: str) -> str:
    """``YYYY-MM-DDTHH:MM:SSZ`` for an ISO 8601 time that carries an offset.

    Fractions of a second are dropped (truncated, not rounded). Raises
    ValueError for a text that is not such a time.
    """
    when = datetime.fromisoformat(text)
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("time without a time zone")
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

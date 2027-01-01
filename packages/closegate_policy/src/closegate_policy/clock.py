"""The single source of UTC time for closegate.

Every comparison of "is this older than N business days" must use a single
gate_now_utc() snapshot per logical operation, never datetime.now() mid-flow.
Production code reads system time only via this module; tests override via
fake_now().

This is enforced by `tests/test_source_rules.py`, which forbids
`datetime.now`, `datetime.utcnow`, or `time.time` outside this module
(except explicitly allow-listed wall-clock uses) in any code under
`packages/*/src/`.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import UTC, datetime
from threading import local

# Per-thread overridable clock. Defaults to None (real time).
_state = local()


def gate_now_utc() -> datetime:
    """Return the current UTC time, or the fake_now() override if active.

    Always tz-aware. Suitable for use as a transaction-scoped snapshot:

        now = gate_now_utc()
        if (now - record.created_at).days > 5:
            ...
    """
    override = getattr(_state, "now", None)
    if override is not None:
        return override
    return datetime.now(UTC)


@contextlib.contextmanager
def fake_now(when: datetime) -> Iterator[None]:
    """Override gate_now_utc() within the context for testing.

    Raises if `when` is naive (no tzinfo) — closegate forbids naive datetimes.

        with fake_now(datetime(2026, 5, 14, tzinfo=UTC)):
            assert gate_now_utc().day == 14
    """
    if when.tzinfo is None:
        raise ValueError(
            "fake_now requires a tz-aware datetime; naive datetimes are forbidden in closegate"
        )
    previous = getattr(_state, "now", None)
    _state.now = when
    try:
        yield
    finally:
        _state.now = previous

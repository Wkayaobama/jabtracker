"""Time helpers.

Every timestamp the app creates, stores or returns is timezone-aware UTC.
MongoDB stores instants; the client is created with ``tz_aware=True`` (see
``app.database``) so they come back aware too, and ``isoformat()`` carries an
explicit offset. A naive ISO string is read by browsers as *local* time,
which skews every "in 5 minutes" / "2 hours ago" label by the viewer's UTC
offset.
"""
from __future__ import annotations

from datetime import datetime, timezone


def utcnow() -> datetime:
    """The current instant as an aware UTC datetime.

    Truncated to milliseconds — the precision MongoDB stores — so a value
    compares equal to itself after a round trip through the database.
    """
    now = datetime.now(timezone.utc)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def as_utc(value: datetime) -> datetime:
    """Normalise a datetime to aware UTC (naive values are taken as UTC, the
    way MongoDB stores them)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def iso(value: datetime | None) -> str | None:
    """ISO-8601 with an explicit UTC offset, or None."""
    return as_utc(value).isoformat() if value else None

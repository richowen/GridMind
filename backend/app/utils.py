"""Shared utility helpers for the GridMind backend."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

# User-facing schedules (immersion time windows, temperature targets) are in UK
# local time regardless of what timezone the container happens to run in.
LOCAL_TZ = ZoneInfo("Europe/London")


def utcnow() -> datetime:
    """Return the current UTC time as a naive datetime (timezone-stripped).

    Replaces the deprecated ``datetime.utcnow()`` (removed in Python 3.14).
    MariaDB DateTime columns do not store timezone info, so we strip tzinfo
    after constructing an aware datetime — the value is still correct UTC.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def local_now() -> datetime:
    """Return the current Europe/London wall-clock time as a naive datetime.

    Use for user-facing schedules ("hot water by 07:00"). Independent of the
    container's TZ setting, and follows GMT/BST changes automatically.
    """
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)

"""Centralized New York Eastern Time (America/New_York) conversion & formatting helpers."""

from datetime import date, datetime, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.utils import timezone

EASTERN_TZ = ZoneInfo("America/New_York")


def to_eastern(dt: datetime | date | None) -> datetime | date | None:
    """
    Convert a datetime to America/New_York (Eastern Time).

    - Returns None if dt is None.
    - Returns plain date instances (not datetime) unchanged.
    - If dt is an aware datetime, converts via timezone.localtime(dt, EASTERN_TZ).
    - If dt is a naive datetime, assumes it represents a UTC-stored timestamp, makes it
      aware in UTC first (timezone.make_aware(dt, dt_timezone.utc)), and then converts
      to EASTERN_TZ. Callers handling legacy pos_mirror local-date TIMESTAMP columns
      should format those as business dates directly without UTC-to-Eastern shifting.
    """
    if dt is None:
        return None
    if isinstance(dt, date) and not isinstance(dt, datetime):
        return dt
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, dt_timezone.utc)
    return timezone.localtime(dt, EASTERN_TZ)


def format_est_datetime(
    dt: datetime | date | None,
    *,
    include_tz: bool = True,
    include_seconds: bool = False,
) -> str:
    """
    Format a datetime in America/New_York Eastern Time (EST/EDT via %Z).

    - include_seconds=False (default): "Dec 13, 2026 3:25 PM EST"
    - include_seconds=True:            "12/13/2026 03:25:10 PM EST"
    Returns "" if dt is None.
    """
    if dt is None:
        return ""
    converted = to_eastern(dt)
    if converted is None:
        return ""
    if isinstance(converted, date) and not isinstance(converted, datetime):
        return f"{converted.strftime('%b')} {converted.day}, {converted.year}"

    tz_suffix = f" {converted.strftime('%Z')}" if include_tz else ""
    if include_seconds:
        return f"{converted.strftime('%m/%d/%Y %I:%M:%S %p')}{tz_suffix}"

    hour_12 = converted.hour % 12 or 12
    return (
        f"{converted.strftime('%b')} {converted.day}, {converted.year} "
        f"{hour_12}:{converted.strftime('%M %p')}{tz_suffix}"
    )


def format_est_csv_datetime(dt: datetime | date | None) -> str:
    """
    Standardized CSV timestamp format in Eastern Time: "YYYY-MM-DD HH:MM:SS EST" (or EDT).
    Returns "" if dt is None.
    """
    if dt is None:
        return ""
    converted = to_eastern(dt)
    if converted is None:
        return ""
    if isinstance(converted, date) and not isinstance(converted, datetime):
        return converted.isoformat()
    return converted.strftime("%Y-%m-%d %H:%M:%S %Z")


def eastern_today(now: datetime | None = None) -> date:
    """
    Return the current calendar date in America/New_York so operational cutoffs
    align with New York midnight even after 7:00 PM EST / 8:00 PM EDT.
    """
    return timezone.localdate(now, timezone=EASTERN_TZ)

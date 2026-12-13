from django import template

from apps.core.time_utils import format_est_csv_datetime, format_est_datetime

register = template.Library()


@register.filter(name="est_datetime")
def est_datetime_filter(value, arg: str = "") -> str:
    """Render a datetime in America/New_York Eastern Time (pass 'seconds' for MM/DD/YYYY HH:MM:SS AM/PM TZ)."""
    include_seconds = (arg or "").strip().lower() == "seconds"
    return format_est_datetime(value, include_tz=True, include_seconds=include_seconds)


@register.filter(name="est_csv_datetime")
def est_csv_datetime_filter(value) -> str:
    """Render a datetime in standardized Eastern CSV format (YYYY-MM-DD HH:MM:SS EST/EDT)."""
    return format_est_csv_datetime(value)

from django.db import OperationalError, ProgrammingError
from django.utils import timezone

from apps.pos_mirror.models import PosSyncHeartbeat

SYNC_FRESHNESS_THRESHOLD_MINUTES = 15


def pos_sync_status(request):
    """Provide live POS sync freshness metadata to all templates."""
    default_context = {
        "pos_sync": {
            "is_fresh": False,
            "status": "stale",
            "age_minutes": None,
            "label": "Bekman's Sync Offline",
            "last_success_at": None,
        }
    }

    try:
        heartbeat = PosSyncHeartbeat.objects.order_by("-last_success_at").first()
    except (OperationalError, ProgrammingError):
        return default_context

    if not heartbeat or not heartbeat.last_success_at:
        return default_context

    age_seconds = max(0, (timezone.now() - heartbeat.last_success_at).total_seconds())
    age_minutes = int(age_seconds // 60)
    is_fresh = (
        heartbeat.status.upper() == "OK"
        and age_seconds <= SYNC_FRESHNESS_THRESHOLD_MINUTES * 60
    )

    if is_fresh:
        label = f"Bekman's Synced: {age_minutes}m ago"
        status = "fresh"
    else:
        label = f"Bekman's Sync Stale: {age_minutes}m ago"
        status = "stale"

    return {
        "pos_sync": {
            "is_fresh": is_fresh,
            "status": status,
            "age_minutes": age_minutes,
            "label": label,
            "last_success_at": heartbeat.last_success_at,
        }
    }

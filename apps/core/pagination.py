"""Reusable list pagination helper preserving active query parameters + Show All toggle."""

from __future__ import annotations

from urllib.parse import urlencode

from django.core.paginator import Paginator


def paginate_items(
    items: list,
    request,
    *,
    per_page: int | None = None,
    allow_show_all: bool = True,
) -> dict:
    if per_page is None:
        from apps.core.models import OpsModuleSettings

        per_page = OpsModuleSettings.get_cached_values().get("default_page_size", 50)
    per_page = max(1, int(per_page))
    total_count = len(items)
    show_all = allow_show_all and (request.GET.get("show_all") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    effective_per_page = max(1, total_count) if (show_all and total_count > 0) else per_page
    paginator = Paginator(items, effective_per_page)
    page_obj = paginator.get_page(request.GET.get("page") or 1)

    base_params: list[tuple[str, str]] = []
    for k, vals in request.GET.lists():
        if k in ("page", "show_all"):
            continue
        for v in vals:
            base_params.append((k, v))
    base_qs = urlencode(base_params)
    page_prefix = f"?{base_qs}&" if base_qs else "?"

    return {
        "page_obj": page_obj,
        "items": list(page_obj.object_list),
        "total_count": total_count,
        "start_index": page_obj.start_index() if total_count > 0 else 0,
        "end_index": page_obj.end_index() if total_count > 0 else 0,
        "per_page": per_page,
        "show_all": show_all,
        "allow_show_all": allow_show_all,
        "has_other_pages": page_obj.has_other_pages(),
        "page_prefix": page_prefix,
    }

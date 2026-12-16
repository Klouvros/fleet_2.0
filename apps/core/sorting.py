"""Reusable server-side table sorting helpers for QuerySets and in-memory row lists."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from django.db.models import F, OrderBy, QuerySet


def _is_null_sort_val(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str) and not val.strip():
        return True
    return False


def _normalize_sort_scalar(val: Any) -> Any:
    if isinstance(val, bool):
        return (0, 1 if val else 0)
    if isinstance(val, (int, float, Decimal)):
        return (0, Decimal(str(val)))
    if isinstance(val, datetime):
        return (0, val.timestamp())
    if isinstance(val, date):
        return (0, val.toordinal())
    return (1, str(val).strip().lower())


def _extract_attr_or_key(item: Any, spec: Any) -> Any:
    if callable(spec):
        return spec(item)
    if isinstance(spec, (tuple, list)):
        return tuple(_extract_attr_or_key(item, part) for part in spec)
    if not isinstance(spec, str):
        return None
    cur = item
    for part in spec.split("."):
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            cur = getattr(cur, part, None)
        if callable(cur):
            try:
                cur = cur()
            except TypeError:
                return None
    return cur


def _sort_list_items(items: list, spec: Any, *, descending: bool) -> list:
    non_null: list[tuple[Any, int, Any]] = []
    null_items: list[Any] = []

    for idx, row in enumerate(items):
        raw = _extract_attr_or_key(row, spec)
        if isinstance(raw, tuple):
            if all(_is_null_sort_val(v) for v in raw):
                null_items.append(row)
            else:
                norm_tuple = tuple(
                    (2, "") if _is_null_sort_val(v) else _normalize_sort_scalar(v)
                    for v in raw
                )
                non_null.append((norm_tuple, idx, row))
        else:
            if _is_null_sort_val(raw):
                null_items.append(row)
            else:
                non_null.append((_normalize_sort_scalar(raw), idx, row))

    if descending:
        non_null.sort(key=lambda entry: entry[0], reverse=True)
    else:
        non_null.sort(key=lambda entry: (entry[0], entry[1]))

    return [entry[2] for entry in non_null] + null_items


def _sort_queryset(qs: QuerySet, spec: Any, *, descending: bool) -> QuerySet:
    if callable(spec):
        return spec(qs, descending)
    fields = list(spec) if isinstance(spec, (tuple, list)) else [spec]
    order_exprs: list[Any] = []
    for fld in fields:
        if isinstance(fld, str):
            clean_fld = fld.lstrip("-")
            fld_desc = (not descending) if fld.startswith("-") else descending
            order_exprs.append(OrderBy(F(clean_fld), descending=fld_desc, nulls_last=True))
        else:
            order_exprs.append(fld)
    if not any(
        isinstance(fld, str) and fld.lstrip("-") in ("id", "pk") for fld in fields
    ):
        order_exprs.append("-pk" if descending else "pk")
    return qs.order_by(*order_exprs)


def apply_table_sort(
    items: Any,
    request,
    allowed_sorts: dict[str, Any],
    *,
    default_sort: str = "",
    default_dir: str = "asc",
    sort_param: str = "sort",
    dir_param: str = "dir",
) -> tuple[Any, dict[str, str]]:
    """
    Sort either a Django QuerySet or a Python list/sequence according to
    `request.GET[sort_param]` and `request.GET[dir_param]` constrained to
    `allowed_sorts`.

    If no recognized sort parameter is present and `default_sort` is empty,
    `items` is returned untouched so module default ordering stays identical.
    """
    req_get = getattr(request, "GET", {}) or {}
    requested_sort = (req_get.get(sort_param) or "").strip()

    if requested_sort in allowed_sorts:
        active_sort = requested_sort
        raw_dir = (req_get.get(dir_param) or default_dir or "asc").strip().lower()
        active_dir = "desc" if raw_dir == "desc" else "asc"
    elif default_sort and default_sort in allowed_sorts:
        active_sort = default_sort
        active_dir = "desc" if (default_dir or "").strip().lower() == "desc" else "asc"
    else:
        return items, {
            "sort": "",
            "dir": "asc",
            "sort_param": sort_param,
            "dir_param": dir_param,
        }

    spec = allowed_sorts[active_sort]
    is_desc = active_dir == "desc"
    if isinstance(items, QuerySet):
        sorted_items = _sort_queryset(items, spec, descending=is_desc)
    else:
        sorted_items = _sort_list_items(list(items), spec, descending=is_desc)

    return sorted_items, {
        "sort": active_sort,
        "dir": active_dir,
        "sort_param": sort_param,
        "dir_param": dir_param,
    }

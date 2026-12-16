from django import template
from django.utils.html import format_html

register = template.Library()


@register.simple_tag(takes_context=True)
def sort_th(
    context,
    label: str,
    field_key: str,
    align: str = "left",
    sort_param: str = "sort",
    dir_param: str = "dir",
    th_class: str = "px-4 py-2.5",
):
    """
    Render a clickable sortable <th> link preserving all current GET parameters
    (except `page`, which resets to 1) and toggling asc/desc cleanly.
    """
    request = context.get("request")
    sort_state = context.get("sort_state") or {}
    if request is not None:
        params = request.GET.copy()
    else:
        params = None

    current_sort = ""
    current_dir = "asc"
    if params is not None:
        current_sort = (params.get(sort_param) or "").strip()
        if current_sort:
            current_dir = (params.get(dir_param) or "asc").strip().lower()
    if not current_sort and sort_state.get("sort_param", "sort") == sort_param:
        current_sort = (sort_state.get("sort") or "").strip()
        current_dir = (sort_state.get("dir") or "asc").strip().lower()

    is_active = current_sort == field_key
    is_desc = is_active and current_dir == "desc"
    next_dir = "desc" if (is_active and not is_desc) else "asc"

    if params is not None:
        params.pop("page", None)
        params[sort_param] = field_key
        params[dir_param] = next_dir
        href = f"?{params.urlencode()}"
    else:
        href = f"?{sort_param}={field_key}&{dir_param}={next_dir}"

    if align == "right":
        justify_cls = "justify-end text-right"
    elif align == "center":
        justify_cls = "justify-center text-center"
    else:
        justify_cls = "justify-start text-left"

    if is_active:
        indicator = "↓" if is_desc else "↑"
        indicator_cls = "text-slate-900 font-bold"
        link_cls = "text-slate-900"
    else:
        indicator = "↕"
        indicator_cls = "text-slate-300 group-hover:text-slate-500"
        link_cls = "text-slate-500 hover:text-slate-900"

    return format_html(
        '<th class="{}">'
        '<a href="{}" class="group inline-flex w-full items-center gap-1 {} {} transition-colors select-none">'
        '<span>{}</span>'
        '<span class="text-[11px] leading-none {}">{}</span>'
        '</a>'
        '</th>',
        th_class,
        href,
        justify_cls,
        link_cls,
        label,
        indicator_cls,
        indicator,
    )

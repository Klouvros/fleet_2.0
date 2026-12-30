"""Centralized security helpers: proxy-aware IP extraction, MFA checks, and sensitive-access audit logging."""

from __future__ import annotations

import base64
import io
import ipaddress
import logging
from typing import Any

import segno
from django.conf import settings
from django.db import transaction
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.core.models import AuditLog, User
from apps.core.modules import is_admin_user

security_logger = logging.getLogger("fleet2.security")

_SIGNALS_REGISTERED = False


def _parse_valid_ip(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    # Strip optional IPv6 brackets or port on IPv4 (e.g. 203.0.113.5:54321)
    if text.startswith("[") and "]" in text:
        text = text[1 : text.index("]")]
    elif text.count(":") == 1 and "." in text:
        text = text.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def get_client_ip(request) -> str:
    """
    Resolve the real client IP behind Caddy (1 reverse proxy hop by default).

    Honors AXES_IPWARE_META_PRECEDENCE_ORDER and AXES_IPWARE_PROXY_COUNT:
    - Behind 1 proxy (Caddy): Caddy does NOT add its own 127.0.0.1 to X-Forwarded-For,
      so the real client IP is the RIGHT-MOST valid IP in X-Forwarded-For:
        * "198.51.100.10" -> "198.51.100.10"
        * "1.1.1.1, 198.51.100.10" (spoofed leftmost header) -> "198.51.100.10"
    - Behind N >= 2 proxies: skips the rightmost (N - 1) proxy hops in X-Forwarded-For.
    - Falls back cleanly to REMOTE_ADDR when X-Forwarded-For is absent or invalid.
    """
    if request is None:
        return "unknown"

    meta = getattr(request, "META", None) or {}
    precedence = getattr(
        settings,
        "AXES_IPWARE_META_PRECEDENCE_ORDER",
        ("HTTP_X_FORWARDED_FOR", "REMOTE_ADDR"),
    )
    proxy_count = max(1, int(getattr(settings, "AXES_IPWARE_PROXY_COUNT", 1) or 1))

    for header in precedence:
        raw_val = (meta.get(header) or "").strip()
        if not raw_val:
            continue
        if header == "HTTP_X_FORWARDED_FOR":
            valid_ips = [
                ip for part in raw_val.split(",") if (ip := _parse_valid_ip(part))
            ]
            if not valid_ips:
                continue
            if proxy_count <= 1:
                return valid_ips[-1]
            if len(valid_ips) >= proxy_count:
                return valid_ips[-proxy_count]
            return valid_ips[0]
        parsed = _parse_valid_ip(raw_val)
        if parsed:
            return parsed

    fallback = (meta.get("REMOTE_ADDR") or "").strip()
    return _parse_valid_ip(fallback) or fallback or "unknown"


def user_requires_mfa(user) -> bool:
    """
    Return True when `user` holds a privileged Fleet 2.0 role requiring mandatory TOTP MFA:
    - Active STAFF Superuser
    - Active STAFF member of the Admin group
    - Active STAFF with Finance Gate access (csuite, insurance_finance, tif, tolls)
    - Active STAFF with Django /admin/ access (is_staff)
    """
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False):
        return False
    if getattr(user, "user_type", None) != User.UserType.STAFF:
        return False
    return bool(
        user.is_superuser
        or user.is_staff
        or getattr(user, "has_finance_access", False)
        or is_admin_user(user)
    )


def get_confirmed_totp_device(user) -> TOTPDevice | None:
    if not user or not getattr(user, "is_authenticated", False):
        return None
    return (
        TOTPDevice.objects.filter(user=user, confirmed=True)
        .order_by("id")
        .first()
    )


def user_has_confirmed_totp(user) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    return TOTPDevice.objects.filter(user=user, confirmed=True).exists()


def format_totp_secret_raw(device: TOTPDevice) -> str:
    """Return unspaced Base32 secret key suitable for direct clipboard paste into authenticator apps."""
    return base64.b32encode(device.bin_key).decode("ascii").rstrip("=")


def format_totp_secret_b32(device: TOTPDevice) -> str:
    """Return human-readable grouped Base32 secret key for manual authenticator entry."""
    raw_b32 = format_totp_secret_raw(device)
    return " ".join(raw_b32[i : i + 4] for i in range(0, len(raw_b32), 4))


def generate_totp_qr_svg(config_url: str) -> str:
    """Render an inline SVG QR code in pure Python via segno with viewBox and 4-module quiet zone."""
    qr = segno.make(config_url, error="m")
    buf = io.BytesIO()
    qr.save(
        buf,
        kind="svg",
        omitsize=True,
        border=4,
        xmldecl=False,
        svgclass="w-52 h-52 mx-auto",
    )
    return buf.getvalue().decode("utf-8")


def normalize_recovery_code(raw: str) -> str:
    return (raw or "").strip().lower().replace("-", "").replace(" ", "")


def format_recovery_code(token: str) -> str:
    clean = normalize_recovery_code(token).upper()
    if len(clean) == 8:
        return f"{clean[:4]}-{clean[4:]}"
    return clean


def generate_recovery_codes_for_user(user, *, count: int = 8) -> list[str]:
    """Replace any existing recovery codes with `count` fresh single-use StaticTokens."""
    with transaction.atomic():
        StaticDevice.objects.filter(user=user).delete()
        static_device = StaticDevice.objects.create(
            user=user,
            name="recovery",
            confirmed=True,
        )
        raw_tokens: list[str] = []
        seen: set[str] = set()
        while len(raw_tokens) < count:
            tok = StaticToken.random_token()
            if tok not in seen:
                seen.add(tok)
                raw_tokens.append(tok)
        StaticToken.objects.bulk_create(
            [StaticToken(device=static_device, token=tok) for tok in raw_tokens]
        )
    return [format_recovery_code(tok) for tok in raw_tokens]


def reset_user_mfa_devices(user) -> dict[str, int]:
    """Delete all TOTP and recovery StaticDevice records for `user`."""
    with transaction.atomic():
        totp_deleted, _ = TOTPDevice.objects.filter(user=user).delete()
        static_deleted, _ = StaticDevice.objects.filter(user=user).delete()
    return {
        "totp_deleted": totp_deleted,
        "static_deleted": static_deleted,
    }


def log_sensitive_access(
    request,
    *,
    module: str,
    action: str,
    record_id: str,
    extra: dict[str, Any] | None = None,
) -> AuditLog:
    """
    Record sensitive PDF/export/security access into `ops` core.AuditLog
    and emit a structured `fleet2.security` log line.
    """
    user = getattr(request, "user", None)
    actor = user if (user is not None and getattr(user, "is_authenticated", False)) else None
    client_ip = get_client_ip(request)
    endpoint = getattr(request, "path", "") or ""
    method = getattr(request, "method", "") or ""

    payload: dict[str, Any] = {
        "ip": client_ip,
        "endpoint": endpoint,
        "method": method,
    }
    if extra:
        payload.update(extra)

    entry = AuditLog.objects.create(
        actor=actor,
        module=str(module)[:100],
        record_id=str(record_id)[:100],
        action=str(action)[:50],
        diff_json=payload,
    )
    security_logger.info(
        "SENSITIVE_ACCESS module=%s action=%s record_id=%s user=%s ip=%s endpoint=%s",
        entry.module,
        entry.action,
        entry.record_id,
        actor.username if actor else "anonymous",
        client_ip,
        endpoint,
    )
    return entry


def _handle_axes_user_locked_out(sender, request=None, username=None, ip_address=None, **kwargs):
    resolved_ip = ip_address or (get_client_ip(request) if request is not None else "unknown")
    path = getattr(request, "path", "") if request is not None else ""
    security_logger.warning(
        "LOGIN_LOCKOUT username=%s ip=%s path=%s limit=%s cooloff_hours=%s",
        username or "<unknown>",
        resolved_ip,
        path,
        getattr(settings, "AXES_FAILURE_LIMIT", 8),
        getattr(settings, "AXES_COOLOFF_TIME", 0.5),
    )


def register_security_signals() -> None:
    """Wire django-axes lockout signal to fleet2.security logger (idempotent)."""
    global _SIGNALS_REGISTERED
    if _SIGNALS_REGISTERED:
        return
    from axes.signals import user_locked_out

    user_locked_out.connect(
        _handle_axes_user_locked_out,
        dispatch_uid="fleet2_axes_lockout_logger",
    )
    _SIGNALS_REGISTERED = True

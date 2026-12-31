"""TOTP Multi-Factor Authentication (django-otp) setup, verification, status, and Admin reset views."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django_otp import login as otp_login
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.core.models import AuditLog, TenantConfig, User
from apps.core.permissions import admin_required, staff_required
from apps.core.security import (
    format_totp_secret_b32,
    format_totp_secret_raw,
    generate_recovery_codes_for_user,
    generate_totp_qr_svg,
    get_client_ip,
    get_confirmed_totp_device,
    normalize_recovery_code,
    reset_user_mfa_devices,
    security_logger,
    user_has_confirmed_totp,
    user_requires_mfa,
)

SIX_DIGIT_RE = re.compile(r"^\d{6}$")


def _safe_next_url(request, default: str = "/ops/") -> str:
    candidate = (
        request.POST.get("next") or request.GET.get("next") or ""
    ).strip()
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        # Never loop back into MFA endpoints or logout
        if not (
            candidate.startswith("/ops/account/mfa/")
            or candidate.startswith("/logout")
            or candidate.startswith("/admin/logout")
        ):
            return candidate
    return default


def _format_throttle_message(throttle_details: dict | None) -> str:
    failure_count = (throttle_details or {}).get("failure_count")
    if failure_count:
        return (
            f"Too many failed verification attempts ({failure_count}). "
            "Please wait briefly before trying again."
        )
    return "Too many failed verification attempts. Please wait briefly before trying again."


@staff_required
def account_mfa_setup(request):
    """
    Enroll a TOTP authenticator app via pure-Python SVG QR code (segno).
    Blocks users who ALREADY have a confirmed TOTP device so an active session
    cannot silently overwrite an existing authenticator.
    """
    user = request.user
    next_url = _safe_next_url(request)

    if user_has_confirmed_totp(user):
        messages.info(
            request,
            "Two-factor authentication is already active on your account. "
            "Contact an Admin if you need to reset your authenticator.",
        )
        return redirect("account_mfa_status")

    device = (
        TOTPDevice.objects.filter(user=user, confirmed=False)
        .order_by("id")
        .first()
    )
    if device is None:
        device = TOTPDevice.objects.create(
            user=user,
            name="Fleet 2.0 Authenticator",
            confirmed=False,
        )

    error_message = ""
    if request.method == "POST":
        raw_code = (request.POST.get("otp_token") or "").strip().replace(" ", "")
        allowed, details = device.verify_is_allowed()
        if not allowed:
            error_message = _format_throttle_message(details)
        elif not SIX_DIGIT_RE.match(raw_code):
            error_message = "Enter the 6-digit code from your authenticator app."
        elif device.verify_token(raw_code):
            device.confirmed = True
            device.save(update_fields=["confirmed"])
            # Clean up any stray unconfirmed devices
            TOTPDevice.objects.filter(user=user, confirmed=False).exclude(
                pk=device.pk
            ).delete()
            recovery_codes = generate_recovery_codes_for_user(user, count=8)
            otp_login(request, device)

            client_ip = get_client_ip(request)
            AuditLog.objects.create(
                actor=user,
                module="core",
                record_id=str(user.pk),
                action="MFA_ENROLLED",
                diff_json={
                    "username": user.username,
                    "ip": client_ip,
                    "required_role": user_requires_mfa(user),
                },
            )
            security_logger.info(
                "MFA_ENROLLED user=%s ip=%s required=%s",
                user.username,
                client_ip,
                user_requires_mfa(user),
            )
            return render(
                request,
                "core/mfa_setup.html",
                {
                    "enrolled_now": True,
                    "recovery_codes": recovery_codes,
                    "next_url": next_url,
                    "mfa_required": user_requires_mfa(user),
                },
            )
        else:
            error_message = "Invalid 6-digit code. Check your authenticator clock and try again."

    tenant_vals = TenantConfig.get_cached_values()
    issuer = (
        tenant_vals.get("otp_totp_issuer")
        or getattr(settings, "OTP_TOTP_ISSUER", "Fleet 2.0 (QML)")
    ).strip()

    # Override otpauth:// issuer query param + label with TenantConfig.otp_totp_issuer
    parsed_uri = urlsplit(device.config_url)
    q_pairs = [
        (k, issuer if k == "issuer" else v)
        for k, v in parse_qsl(parsed_uri.query, keep_blank_values=True)
    ]
    if not any(k == "issuer" for k, _ in q_pairs):
        q_pairs.append(("issuer", issuer))
    account_label = user.username
    otpauth_path = f"/{quote(f'{issuer}:{account_label}', safe=':')}"
    effective_config_url = urlunsplit(
        (parsed_uri.scheme, parsed_uri.netloc, otpauth_path, urlencode(q_pairs), "")
    )

    response = render(
        request,
        "core/mfa_setup.html",
        {
            "enrolled_now": False,
            "qr_svg": generate_totp_qr_svg(effective_config_url),
            "secret_key_display": format_totp_secret_b32(device),
            "secret_key_raw": format_totp_secret_raw(device),
            "issuer": issuer,
            "next_url": next_url,
            "error_message": error_message,
            "mfa_required": user_requires_mfa(user),
        },
    )
    response["Cache-Control"] = "no-store"
    return response


@staff_required
def account_mfa_verify(request):
    """
    Verify an enrolled TOTP 6-digit code OR a single-use StaticDevice recovery code.
    Applies verify_is_allowed() / exponential throttling to BOTH TOTPDevice and StaticDevice.
    """
    user = request.user
    next_url = _safe_next_url(request)

    if getattr(user, "is_verified", lambda: False)():
        return redirect(next_url)

    totp_device = get_confirmed_totp_device(user)
    if totp_device is None:
        if user_requires_mfa(user):
            return redirect(f"{reverse('account_mfa_setup')}?next={next_url}")
        return redirect(next_url)

    static_device = (
        StaticDevice.objects.filter(user=user, confirmed=True)
        .order_by("id")
        .first()
    )
    has_recovery_codes = bool(
        static_device and static_device.token_set.exists()
    )
    use_recovery = (request.POST.get("mode") or request.GET.get("mode") or "").strip() == "recovery"
    error_message = ""

    if request.method == "POST":
        raw_input = (request.POST.get("otp_token") or "").strip()
        cleaned_digits = raw_input.replace(" ", "")
        client_ip = get_client_ip(request)

        if not use_recovery and SIX_DIGIT_RE.match(cleaned_digits):
            allowed, details = totp_device.verify_is_allowed()
            if not allowed:
                error_message = _format_throttle_message(details)
                security_logger.warning(
                    "MFA_TOTP_THROTTLED user=%s ip=%s",
                    user.username,
                    client_ip,
                )
            elif totp_device.verify_token(cleaned_digits):
                otp_login(request, totp_device)
                AuditLog.objects.create(
                    actor=user,
                    module="core",
                    record_id=str(user.pk),
                    action="MFA_VERIFIED",
                    diff_json={"username": user.username, "ip": client_ip, "method": "totp"},
                )
                return redirect(next_url)
            else:
                error_message = "Invalid 6-digit authenticator code. Please try again."
        else:
            # Recovery-code verification path (or non-6-digit entry)
            if not use_recovery and not static_device:
                error_message = "Enter a valid 6-digit code from your authenticator app."
            elif static_device is None:
                error_message = (
                    "No recovery codes are configured for your account. "
                    "Contact an Admin to reset 2FA."
                )
            else:
                allowed, details = static_device.verify_is_allowed()
                norm_code = normalize_recovery_code(raw_input)
                if not allowed:
                    error_message = _format_throttle_message(details)
                    security_logger.warning(
                        "MFA_RECOVERY_THROTTLED user=%s ip=%s",
                        user.username,
                        client_ip,
                    )
                elif not norm_code:
                    error_message = "Enter a valid recovery code."
                elif static_device.verify_token(norm_code):
                    otp_login(request, static_device)
                    remaining = static_device.token_set.count()
                    AuditLog.objects.create(
                        actor=user,
                        module="core",
                        record_id=str(user.pk),
                        action="MFA_RECOVERY_CODE_USED",
                        diff_json={
                            "username": user.username,
                            "ip": client_ip,
                            "remaining_codes": remaining,
                        },
                    )
                    security_logger.warning(
                        "MFA_RECOVERY_CODE_USED user=%s ip=%s remaining=%s",
                        user.username,
                        client_ip,
                        remaining,
                    )
                    messages.warning(
                        request,
                        f"Signed in using a single-use recovery code ({remaining} remaining). "
                        "Regenerate recovery codes or ask an Admin to reset your authenticator if your phone is lost.",
                    )
                    return redirect(next_url)
                else:
                    error_message = (
                        "Invalid recovery code. Each code can only be used once."
                        if use_recovery
                        else "Invalid code. Enter a 6-digit authenticator code or switch to Recovery Code mode."
                    )

    response = render(
        request,
        "core/mfa_verify.html",
        {
            "next_url": next_url,
            "error_message": error_message,
            "use_recovery": use_recovery,
            "has_recovery_codes": has_recovery_codes,
            "mfa_required": user_requires_mfa(user),
        },
    )
    response["Cache-Control"] = "no-store"
    return response


@staff_required
def account_mfa_status(request):
    """View own 2FA status, regenerate recovery codes (with TOTP check), or disable optional 2FA."""
    user = request.user
    totp_device = get_confirmed_totp_device(user)
    static_device = (
        StaticDevice.objects.filter(user=user, confirmed=True)
        .order_by("id")
        .first()
    )
    mfa_required = user_requires_mfa(user)
    new_recovery_codes: list[str] | None = None
    error_message = ""

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        raw_code = (request.POST.get("otp_token") or "").strip().replace(" ", "")
        client_ip = get_client_ip(request)

        if totp_device is None:
            return redirect("account_mfa_setup")

        allowed, details = totp_device.verify_is_allowed()
        if not allowed:
            error_message = _format_throttle_message(details)
        elif not SIX_DIGIT_RE.match(raw_code) or not totp_device.verify_token(raw_code):
            error_message = "Enter a valid current 6-digit authenticator code to confirm this action."
        elif action == "regenerate_codes":
            new_recovery_codes = generate_recovery_codes_for_user(user, count=8)
            AuditLog.objects.create(
                actor=user,
                module="core",
                record_id=str(user.pk),
                action="MFA_RECOVERY_CODES_REGENERATED",
                diff_json={"username": user.username, "ip": client_ip},
            )
            messages.success(
                request,
                "Generated 8 new single-use recovery codes. Previous unused codes have been invalidated.",
            )
        elif action == "disable_mfa":
            if mfa_required:
                error_message = (
                    "Two-factor authentication is mandatory for Admin and Finance accounts "
                    "and cannot be disabled here."
                )
            else:
                reset_user_mfa_devices(user)
                AuditLog.objects.create(
                    actor=user,
                    module="core",
                    record_id=str(user.pk),
                    action="MFA_DISABLED_SELF",
                    diff_json={"username": user.username, "ip": client_ip},
                )
                messages.success(request, "Two-factor authentication has been turned off for your account.")
                return redirect("account_mfa_status")

    remaining_codes = static_device.token_set.count() if static_device else 0
    if new_recovery_codes is not None:
        remaining_codes = len(new_recovery_codes)

    response = render(
        request,
        "core/mfa_status.html",
        {
            "totp_device": totp_device,
            "mfa_required": mfa_required,
            "remaining_codes": remaining_codes,
            "new_recovery_codes": new_recovery_codes,
            "error_message": error_message,
        },
    )
    response["Cache-Control"] = "no-store"
    return response


@admin_required
@require_POST
def staff_reset_mfa(request, user_id: int):
    """Admin-only reset of a staff member's TOTP and recovery devices (/ops/staff/<id>/reset-mfa/)."""
    target_user = get_object_or_404(
        User,
        pk=user_id,
        user_type=User.UserType.STAFF,
    )
    if target_user.is_superuser and not request.user.is_superuser:
        return render(
            request,
            "403.html",
            {"denied_reason": "Only Superusers can reset a Superuser's 2FA device."},
            status=403,
        )

    counts = reset_user_mfa_devices(target_user)
    client_ip = get_client_ip(request)
    AuditLog.objects.create(
        actor=request.user,
        module="core",
        record_id=str(target_user.pk),
        action="STAFF_MFA_RESET",
        diff_json={
            "username": target_user.username,
            "ip": client_ip,
            **counts,
        },
    )
    security_logger.warning(
        "STAFF_MFA_RESET actor=%s target=%s ip=%s totp_deleted=%s static_deleted=%s",
        request.user.username,
        target_user.username,
        client_ip,
        counts["totp_deleted"],
        counts["static_deleted"],
    )
    messages.success(
        request,
        f"Reset 2FA devices for '{target_user.username}'. "
        + (
            "They will be prompted to scan a new QR code on their next request."
            if user_requires_mfa(target_user)
            else "They can re-enroll voluntarily under Two-Factor Auth."
        ),
    )

    next_url = (request.POST.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect("staff_directory")

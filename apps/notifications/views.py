import html

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from apps.core.models import AuditLog
from apps.core.permissions import admin_required
from apps.notifications.forms import (
    NotificationRuleRecipientsForm,
    SmtpSettingsForm,
    TestEmailForm,
)
from apps.notifications.models import (
    MedallionRosterSnapshot,
    NotificationDeliveryLog,
    NotificationRule,
    SmtpSettings,
)
from apps.notifications.services import (
    run_medallion_roster_check,
    send_configured_email,
)


@admin_required
@require_GET
def settings_index(request):
    return redirect("notifications:email_settings")


@admin_required
def email_settings(request):
    smtp = SmtpSettings.get_solo()
    default_test_recipient = (
        (request.user.email or "").strip()
        or (smtp.from_email or "").strip()
        or (smtp.username or "").strip()
        or "kosta@qmltaxi.com"
    )

    if request.method == "POST":
        form = SmtpSettingsForm(request.POST, request.FILES)
        if form.is_valid():
            data = form.cleaned_data
            raw_password = data.get("password") or ""
            password_updated = bool(raw_password)
            raw_sa_json = data.get("service_account_json") or ""
            sa_updated = bool(raw_sa_json)

            diff: dict = {}
            for field_name in (
                "master_enabled",
                "transport_mode",
                "host",
                "port",
                "use_tls",
                "use_ssl",
                "username",
                "from_email",
                "from_name",
            ):
                old_val = getattr(smtp, field_name)
                new_val = data[field_name]
                if old_val != new_val:
                    diff[field_name] = {"old": old_val, "new": new_val}
            if password_updated:
                diff["password_updated"] = True

            with transaction.atomic():
                smtp.master_enabled = bool(data["master_enabled"])
                smtp.transport_mode = data["transport_mode"]
                smtp.host = data["host"]
                smtp.port = data["port"]
                smtp.use_tls = bool(data["use_tls"])
                smtp.use_ssl = bool(data["use_ssl"])
                smtp.username = data["username"]
                smtp.from_email = data["from_email"]
                smtp.from_name = data["from_name"]
                if password_updated:
                    smtp.set_password(raw_password)
                if sa_updated:
                    smtp.set_service_account_json(raw_sa_json)
                    diff["service_account_updated"] = True
                    diff["service_account_client_email"] = smtp.service_account_client_email
                smtp.updated_by = request.user
                smtp.save()

                AuditLog.objects.create(
                    actor=request.user,
                    module="notifications",
                    record_id="smtp_settings",
                    action="SMTP_SETTINGS_UPDATED",
                    diff_json=diff,
                )

            extras: list[str] = []
            if sa_updated:
                extras.append("Service Account JSON updated and encrypted.")
            if password_updated:
                extras.append("SMTP password updated and encrypted.")
            messages.success(
                request,
                " ".join(["Saved email delivery settings.", *extras]).strip(),
            )
            return redirect("notifications:email_settings")
    else:
        form = SmtpSettingsForm(
            initial={
                "master_enabled": smtp.master_enabled,
                "transport_mode": smtp.transport_mode,
                "host": smtp.host,
                "port": smtp.port,
                "use_tls": smtp.use_tls,
                "use_ssl": smtp.use_ssl,
                "username": smtp.username,
                "from_email": smtp.from_email,
                "from_name": smtp.from_name,
            }
        )

    test_form = TestEmailForm(initial={"recipient": default_test_recipient})

    return render(
        request,
        "notifications/email_settings.html",
        {
            "smtp": smtp,
            "form": form,
            "test_form": test_form,
        },
    )


@admin_required
@require_POST
def send_test_email(request):
    smtp = SmtpSettings.get_solo()
    form = TestEmailForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Please enter a valid recipient email address for the test email.")
        return redirect("notifications:email_settings")

    recipient = form.cleaned_data["recipient"]
    is_gmail_api = smtp.transport_mode == SmtpSettings.TransportMode.GMAIL_API
    transport_summary = (
        f"Gmail API (HTTPS 443 · {smtp.service_account_client_email or 'Service Account'})"
        if is_gmail_api
        else f"SMTP ({smtp.host}:{smtp.port})"
    )
    subject = "[Fleet 2.0] Test Email — Email Delivery Verified"
    text_body = (
        "This is a test email from Fleet 2.0 Operations confirming your outbound "
        "email configuration is working.\n\n"
        f"Transport: {transport_summary}\n"
        f"Sender: {smtp.from_email or smtp.username}\n"
        f"Triggered by: {request.user.username}\n"
    )
    html_body = (
        "<!DOCTYPE html><html><body style='font-family:Segoe UI,Arial,sans-serif;color:#0f172a;padding:16px;'>"
        "<h2 style='margin:0 0 8px;font-size:18px;'>Fleet 2.0 &middot; Test Email</h2>"
        "<p style='font-size:13px;color:#334155;'>Your outbound email configuration is working cleanly.</p>"
        f"<p style='font-size:12px;color:#64748b;'>Transport: <strong>{html.escape(transport_summary)}</strong> &middot; "
        f"Triggered by: <strong>{html.escape(request.user.username)}</strong></p>"
        "</body></html>"
    )

    try:
        send_configured_email(
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            recipients=[recipient],
            smtp_config=smtp,
        )
    except Exception as exc:  # noqa: BLE001
        err_text = str(exc)[:1000]
        NotificationDeliveryLog.objects.create(
            rule=None,
            rule_key="smtp_test_email",
            status=NotificationDeliveryLog.Status.FAILED,
            recipients=recipient,
            subject=subject,
            summary=f"Manual test email failed ({smtp.transport_mode}).",
            error_message=err_text,
        )
        AuditLog.objects.create(
            actor=request.user,
            module="notifications",
            record_id="smtp_test_email",
            action="SMTP_TEST_EMAIL_FAILED",
            diff_json={
                "recipient": recipient,
                "transport_mode": smtp.transport_mode,
                "error": err_text,
            },
        )
        messages.error(request, f"Test email failed: {err_text}")
        return redirect("notifications:email_settings")

    NotificationDeliveryLog.objects.create(
        rule=None,
        rule_key="smtp_test_email",
        status=NotificationDeliveryLog.Status.SENT,
        recipients=recipient,
        subject=subject,
        summary=f"Manual test email sent to {recipient} via {smtp.transport_mode}.",
    )
    audit_meta = {
        "recipient": recipient,
        "transport_mode": smtp.transport_mode,
    }
    if is_gmail_api:
        audit_meta["service_account_client_email"] = smtp.service_account_client_email
    else:
        audit_meta["host"] = smtp.host
        audit_meta["port"] = smtp.port
    AuditLog.objects.create(
        actor=request.user,
        module="notifications",
        record_id="smtp_test_email",
        action="SMTP_TEST_EMAIL_SENT",
        diff_json=audit_meta,
    )
    messages.success(request, f"Test email sent successfully to {recipient}.")
    return redirect("notifications:email_settings")


@admin_required
@require_GET
def notifications_settings(request):
    smtp = SmtpSettings.get_solo()
    rules = list(NotificationRule.objects.all())
    baseline_count = MedallionRosterSnapshot.objects.count()
    recent_logs = list(
        NotificationDeliveryLog.objects.select_related("rule").all()[:25]
    )

    return render(
        request,
        "notifications/notifications_settings.html",
        {
            "smtp": smtp,
            "rules": rules,
            "baseline_count": baseline_count,
            "recent_logs": recent_logs,
        },
    )


@admin_required
@require_POST
def toggle_notification_rule(request, rule_key: str):
    with transaction.atomic():
        rule = get_object_or_404(
            NotificationRule.objects.select_for_update(),
            rule_key=rule_key,
        )
        old_val = rule.is_enabled
        rule.is_enabled = not old_val
        rule.save(update_fields=["is_enabled", "updated_at"])

        AuditLog.objects.create(
            actor=request.user,
            module="notifications",
            record_id=rule.rule_key,
            action="NOTIFICATION_RULE_TOGGLED",
            diff_json={
                "rule_key": rule.rule_key,
                "is_enabled": {"old": old_val, "new": rule.is_enabled},
            },
        )

    state_label = "enabled" if rule.is_enabled else "disabled"
    messages.success(request, f"Notification rule '{rule.name}' {state_label}.")
    return redirect("notifications:notifications_settings")


@admin_required
@require_POST
def update_notification_rule(request, rule_key: str):
    rule = get_object_or_404(NotificationRule, rule_key=rule_key)
    form = NotificationRuleRecipientsForm(request.POST)
    if not form.is_valid():
        err_text = " ".join(form.errors.get("recipients", ["Invalid recipients."]))
        messages.error(request, f"Could not update '{rule.name}': {err_text}")
        return redirect("notifications:notifications_settings")

    new_recipients = form.cleaned_data["recipients"]
    with transaction.atomic():
        locked = NotificationRule.objects.select_for_update().get(pk=rule.pk)
        old_recipients = locked.recipients
        locked.recipients = new_recipients
        locked.save(update_fields=["recipients", "updated_at"])

        AuditLog.objects.create(
            actor=request.user,
            module="notifications",
            record_id=locked.rule_key,
            action="NOTIFICATION_RULE_UPDATED",
            diff_json={
                "rule_key": locked.rule_key,
                "recipients": {"old": old_recipients, "new": new_recipients},
            },
        )

    messages.success(request, f"Updated recipients for '{rule.name}'.")
    return redirect("notifications:notifications_settings")


@admin_required
@require_POST
def run_notifications_now(request):
    result = run_medallion_roster_check(dry_run=False)
    AuditLog.objects.create(
        actor=request.user,
        module="notifications",
        record_id="medallion_roster_change",
        action="NOTIFICATION_MANUAL_CHECK",
        diff_json={
            "status": result["status"],
            "added_count": len(result.get("added") or []),
            "removed_count": len(result.get("removed") or []),
        },
    )

    if result["status"] in ("FAILED", "ABORTED_EMPTY_MIRROR", "SKIPPED_STALE_SYNC"):
        messages.error(request, result["message"])
    else:
        messages.success(request, result["message"])
    return redirect("notifications:notifications_settings")

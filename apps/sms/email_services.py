"""Driver Emailing service: inline image optimization, MIME CID builder, Gmail API (HTTPS 443) delivery, daily cap, and scheduling."""

from email.mime.image import MIMEImage
import html
from io import BytesIO
import os
import re
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils import timezone
from PIL import Image, ImageOps, UnidentifiedImageError

from apps.core.models import AuditLog
from apps.notifications.services import (
    create_gmail_api_session,
    send_mime_message_via_gmail_api,
)
from apps.sms.models import (
    DriverEmailSettings,
    EmailCampaign,
    EmailRecipientLog,
    InlineImagePosition,
)

MAX_INLINE_EMAIL_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_ANIMATED_GIF_BYTES = int(1.5 * 1024 * 1024)  # 1.5 MB
MAX_INLINE_IMAGE_WIDTH = 900
ALLOWED_INLINE_PIL_FORMATS = frozenset({"JPEG", "PNG", "GIF", "WEBP"})
IMAGE_PLACEHOLDER_PATTERN = re.compile(r"\{image\}", re.IGNORECASE)


def process_inline_email_image(uploaded_file) -> ContentFile:
    """
    Validate and optimize an uploaded email picture (JPG, PNG, GIF, WEBP <= 5 MB):
    - Rejects SVG, PDF, or corrupted non-image payloads via Pillow verify().
    - Preserves animated GIFs <= 1.5 MB; otherwise normalizes EXIF orientation and
      scales widths > 900px cleanly with LANCZOS.
    - Encodes transparent images as optimized PNG and photos as RGB JPEG (q=85).
    - Generates a fresh UUID filename.
    """
    if uploaded_file is None:
        raise ValueError("No image file provided.")

    reported_size = getattr(uploaded_file, "size", None)
    if reported_size is not None and int(reported_size) > MAX_INLINE_EMAIL_IMAGE_BYTES:
        raise ValueError("Embedded email picture must be 5 MB or smaller.")

    if hasattr(uploaded_file, "seek"):
        try:
            uploaded_file.seek(0)
        except Exception:
            pass
    raw_bytes = uploaded_file.read()
    if not raw_bytes:
        raise ValueError("Uploaded image file is empty.")
    if len(raw_bytes) > MAX_INLINE_EMAIL_IMAGE_BYTES:
        raise ValueError("Embedded email picture must be 5 MB or smaller.")

    try:
        probe = Image.open(BytesIO(raw_bytes))
        fmt = (probe.format or "").upper()
        if fmt not in ALLOWED_INLINE_PIL_FORMATS:
            raise ValueError(
                f"Unsupported image format '{fmt or 'unknown'}'. Upload JPG, PNG, GIF, or WEBP."
            )
        probe.verify()
    except ValueError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise ValueError(
            "Invalid or corrupted image file. Upload JPG, PNG, GIF, or WEBP up to 5 MB."
        ) from exc

    with Image.open(BytesIO(raw_bytes)) as img:
        is_animated_gif = (
            fmt == "GIF"
            and bool(getattr(img, "is_animated", False))
            and int(getattr(img, "n_frames", 1) or 1) > 1
        )
        if is_animated_gif and len(raw_bytes) <= MAX_ANIMATED_GIF_BYTES:
            return ContentFile(raw_bytes, name=f"{uuid.uuid4().hex}.gif")

        if fmt == "GIF" and int(getattr(img, "n_frames", 1) or 1) > 1:
            img.seek(0)

        img = ImageOps.exif_transpose(img)
        if img.width > MAX_INLINE_IMAGE_WIDTH:
            new_height = max(1, int(round(img.height * (MAX_INLINE_IMAGE_WIDTH / img.width))))
            img = img.resize((MAX_INLINE_IMAGE_WIDTH, new_height), Image.Resampling.LANCZOS)

        has_alpha = img.mode in ("RGBA", "LA", "PA") or (
            img.mode == "P" and "transparency" in img.info
        )
        out = BytesIO()
        if fmt in ("PNG", "WEBP", "GIF") and has_alpha:
            rgba = img.convert("RGBA")
            rgba.save(out, format="PNG", optimize=True)
            return ContentFile(out.getvalue(), name=f"{uuid.uuid4().hex}.png")

        if img.mode in ("RGBA", "LA", "PA", "P"):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            rgb = bg
        else:
            rgb = img.convert("RGB")

        rgb.save(out, format="JPEG", quality=85, optimize=True)
        return ContentFile(out.getvalue(), name=f"{uuid.uuid4().hex}.jpg")


def clone_inline_image_file(field_file) -> ContentFile | None:
    """Copy a stored inline image to a new ContentFile with a fresh UUID filename."""
    if not field_file or not getattr(field_file, "name", ""):
        return None
    try:
        with field_file.open("rb") as fh:
            data = fh.read()
    except (FileNotFoundError, OSError):
        return None
    if not data:
        return None
    ext = os.path.splitext(field_file.name)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".gif"):
        ext = ".jpg"
    return ContentFile(data, name=f"{uuid.uuid4().hex}{ext}")


def _detect_image_subtype(raw_bytes: bytes, filename: str = "") -> str:
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".png":
        return "png"
    if ext == ".gif":
        return "gif"
    return "jpeg"


def load_inline_image_payload(field_file, *, cid_seed: str = "") -> dict | None:
    """Load stored inline image bytes + MIME metadata once for batch or preview sending."""
    if not field_file or not getattr(field_file, "name", ""):
        return None
    try:
        with field_file.open("rb") as fh:
            raw_bytes = fh.read()
    except (FileNotFoundError, OSError):
        return None
    if not raw_bytes:
        return None
    subtype = _detect_image_subtype(raw_bytes, field_file.name)
    ext = "jpg" if subtype == "jpeg" else subtype
    safe_seed = re.sub(r"[^a-zA-Z0-9_-]", "", cid_seed or "") or uuid.uuid4().hex[:12]
    return {
        "bytes": raw_bytes,
        "subtype": subtype,
        "content_type": f"image/{subtype}",
        "cid": f"{safe_seed}@qmlfleet2",
        "filename": f"inline-{safe_seed}.{ext}",
    }


def _text_to_escaped_html_paragraphs(text: str) -> str:
    blocks = []
    for block in (text or "").replace("\r\n", "\n").split("\n\n"):
        escaped_lines = "<br>".join(html.escape(line) for line in block.split("\n"))
        if escaped_lines.strip():
            blocks.append(f'<p style="margin:0 0 14px 0;">{escaped_lines}</p>')
    return "".join(blocks)


def _strip_image_placeholder_plain(text: str) -> str:
    cleaned = IMAGE_PLACEHOLDER_PATTERN.sub("", text or "")
    cleaned = re.sub(r"\r\n", "\n", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def build_email_message_parts(
    subject: str,
    body_text: str,
    context_vars: dict | None = None,
    inline_image_spec: dict | None = None,
    *,
    from_display_name: str = "Queens Medallion Leasing",
) -> tuple[str, str, str]:
    """
    Build (rendered_subject, plain_text, html_body) cleanly:
    - Applies merge placeholders when context_vars is supplied.
    - Strips {image} from plain_text fallback and collapses excess blank lines.
    - Wraps HTML in a clean mobile-friendly container (max-width: 600px) and places
      <img src="cid:..."> at {image}, TOP, or BOTTOM per placement rules.
    """
    if context_vars:
        from apps.sms.services import render_comms_template

        rendered_subject = render_comms_template(subject or "", context_vars)[:255]
        rendered_body = render_comms_template(body_text or "", context_vars)
    else:
        rendered_subject = (subject or "").strip()[:255]
        rendered_body = body_text or ""

    plain_text = _strip_image_placeholder_plain(rendered_body)

    img_html = ""
    position = InlineImagePosition.BOTTOM
    if inline_image_spec and inline_image_spec.get("cid"):
        escaped_cid = html.escape(str(inline_image_spec["cid"]), quote=True)
        escaped_alt = html.escape(str(inline_image_spec.get("alt") or ""), quote=True)
        position = (inline_image_spec.get("position") or InlineImagePosition.BOTTOM).upper()
        img_html = (
            '<div style="margin: 16px 0;">'
            f'<img src="cid:{escaped_cid}" alt="{escaped_alt}" '
            'style="display:block; max-width:100%; height:auto; border-radius:8px; border:0;" />'
            "</div>"
        )

    has_placeholder = bool(IMAGE_PLACEHOLDER_PATTERN.search(rendered_body))
    if img_html and has_placeholder:
        parts = IMAGE_PLACEHOLDER_PATTERN.split(rendered_body)
        rendered_segments = []
        for idx, segment in enumerate(parts):
            seg_html = _text_to_escaped_html_paragraphs(segment)
            if seg_html:
                rendered_segments.append(seg_html)
            if idx < len(parts) - 1:
                rendered_segments.append(img_html)
        content_html = "".join(rendered_segments) or img_html
    else:
        text_only = _strip_image_placeholder_plain(rendered_body)
        body_html = _text_to_escaped_html_paragraphs(text_only) or "<p></p>"
        if img_html and position == InlineImagePosition.TOP:
            content_html = f"{img_html}{body_html}"
        elif img_html:
            content_html = f"{body_html}{img_html}"
        else:
            content_html = body_html

    footer = html.escape(from_display_name or "Queens Medallion Leasing")
    escaped_title = html.escape(rendered_subject or "Fleet Notice")
    full_html = (
        "<!DOCTYPE html><html><body style=\"margin:0;padding:16px;background:#f8fafc;\">"
        "<div style=\"max-width:600px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;"
        "border-radius:10px;overflow:hidden;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif;"
        "font-size:15px;line-height:1.55;color:#0f172a;\">"
        f"<div style=\"background:#0f172a;color:#ffffff;padding:16px 20px;font-size:15px;font-weight:600;\">{escaped_title}</div>"
        f"<div style=\"padding:20px;\">{content_html}"
        "<hr style=\"border:none;border-top:1px solid #e2e8f0;margin:20px 0 12px 0;\">"
        f"<p style=\"margin:0;font-size:12px;color:#64748b;\">{footer}</p>"
        "</div></div></body></html>"
    )
    return rendered_subject, plain_text, full_html


def build_driver_email_html(
    plain_body: str,
    subject: str = "",
    from_display_name: str = "Queens Medallion Leasing",
) -> str:
    """Backward-compatible wrapper returning HTML string without inline image."""
    _, _, html_body = build_email_message_parts(
        subject,
        plain_body,
        from_display_name=from_display_name,
    )
    return html_body


def resolve_driver_email_gmail_credentials(
    cfg: DriverEmailSettings | None = None,
) -> tuple[dict, str, str]:
    """
    Resolve effective Google Workspace Gmail API credentials for Driver Email.
    Prefers DriverEmailSettings' own override Service Account JSON if configured,
    falling back to SmtpSettings (Email Settings) cleanly.
    """
    settings_obj = cfg if cfg is not None else DriverEmailSettings.get_solo()
    sender_email = settings_obj.effective_from_email
    info, source, _client_email = settings_obj.resolve_service_account_info()
    if not info or not isinstance(info, dict):
        raise ValueError(
            "Google Service Account JSON is not configured in Driver Email Settings or Email Settings."
        )
    if not info.get("client_email") or not info.get("private_key"):
        raise ValueError("Google Service Account JSON is missing required credentials.")
    return info, sender_email, source


def send_single_driver_email(
    *,
    to_email: str,
    subject: str,
    body_text: str,
    context_vars: dict | None = None,
    inline_image_payload: dict | None = None,
    inline_image_position: str = InlineImagePosition.BOTTOM,
    inline_image_alt: str = "",
    cfg: DriverEmailSettings | None = None,
    gmail_session=None,
    sleep_fn=None,
) -> EmailMultiAlternatives:
    """Construct and send one MIME-compliant driver email via Google Workspace Gmail API (HTTPS 443)."""
    settings_obj = cfg if cfg is not None else DriverEmailSettings.get_solo()

    inline_spec = None
    if inline_image_payload:
        inline_spec = {
            "cid": inline_image_payload["cid"],
            "alt": inline_image_alt or "",
            "position": inline_image_position or InlineImagePosition.BOTTOM,
        }

    rendered_subject, plain_text, html_body = build_email_message_parts(
        subject,
        body_text,
        context_vars=context_vars,
        inline_image_spec=inline_spec,
        from_display_name=settings_obj.from_display_name,
    )

    msg = EmailMultiAlternatives(
        subject=rendered_subject,
        body=plain_text,
        from_email=settings_obj.from_header,
        to=[to_email],
        reply_to=[settings_obj.reply_to] if settings_obj.reply_to else None,
    )
    msg.attach_alternative(html_body, "text/html")

    if inline_image_payload:
        msg.mixed_subtype = "related"
        mime_img = MIMEImage(
            inline_image_payload["bytes"],
            _subtype=inline_image_payload["subtype"],
        )
        mime_img.add_header("Content-ID", f"<{inline_image_payload['cid']}>")
        mime_img.add_header(
            "Content-Disposition",
            "inline",
            filename=inline_image_payload["filename"],
        )
        msg.attach(mime_img)

    if gmail_session is not None:
        send_mime_message_via_gmail_api(
            msg,
            session=gmail_session,
            timeout=15,
            sleep_fn=sleep_fn,
        )
    else:
        info, sender_email, _source = resolve_driver_email_gmail_credentials(settings_obj)
        send_mime_message_via_gmail_api(
            msg,
            service_account_info=info,
            delegated_user=sender_email,
            timeout=15,
            sleep_fn=sleep_fn,
        )
    return msg


def get_emails_sent_last_24h() -> int:
    """Count driver emails successfully sent in the rolling 24-hour window."""
    cutoff = timezone.now() - timedelta(hours=24)
    return EmailRecipientLog.objects.filter(
        status=EmailRecipientLog.Status.SENT,
        sent_at__gte=cutoff,
    ).count()


def send_test_driver_email(
    to_email: str,
    *,
    actor=None,
    subject: str | None = None,
    body_text: str | None = None,
    context_vars: dict | None = None,
    uploaded_image=None,
    inline_image_payload: dict | None = None,
    inline_image_position: str = InlineImagePosition.BOTTOM,
    inline_image_alt: str = "",
) -> dict:
    """Send a single verification or campaign-preview email with optional inline embedded picture."""
    from apps.sms.services import clean_email

    cleaned = clean_email(to_email)
    if not cleaned:
        return {"success": False, "error": "Enter a valid destination email address."}

    cfg = DriverEmailSettings.get_solo()
    payload = inline_image_payload
    if payload is None and uploaded_image is not None:
        try:
            processed = process_inline_email_image(uploaded_image)
            raw_bytes = processed.read()
            subtype = _detect_image_subtype(raw_bytes, processed.name)
            ext = "jpg" if subtype == "jpeg" else subtype
            seed = uuid.uuid4().hex[:12]
            payload = {
                "bytes": raw_bytes,
                "subtype": subtype,
                "content_type": f"image/{subtype}",
                "cid": f"{seed}@qmlfleet2",
                "filename": f"inline-{seed}.{ext}",
            }
        except ValueError as exc:
            return {"success": False, "error": str(exc)}

    subj = subject or "Fleet 2.0 Driver Email Verification Test"
    body = body_text or (
        "Hello,\n\n"
        "This is a test email from Fleet 2.0 Driver Communications confirming your "
        f"Google Workspace Gmail API (HTTPS 443) configuration ({cfg.from_header}).\n\n"
        f"Configured Daily Send Cap: {cfg.daily_send_cap}/24h · Batch Size: {cfg.batch_size}\n"
    )

    try:
        send_single_driver_email(
            to_email=cleaned,
            subject=subj,
            body_text=body,
            context_vars=context_vars,
            inline_image_payload=payload,
            inline_image_position=inline_image_position,
            inline_image_alt=inline_image_alt,
            cfg=cfg,
        )
    except Exception as exc:
        return {"success": False, "error": f"{exc.__class__.__name__}: {str(exc)[:250]}"}

    if actor is not None:
        AuditLog.objects.create(
            actor=actor,
            module="sms",
            record_id="driver_email_settings",
            action="DRIVER_EMAIL_TEST_SENT",
            diff_json={
                "to_email": cleaned,
                "from_header": cfg.from_header,
                "has_inline_image": bool(payload),
            },
        )
    return {"success": True, "error": ""}


def _build_email_recipient_logs(
    campaign: EmailCampaign,
    recipients: list[dict],
    missing_contact: list[dict] | None = None,
) -> tuple[list[EmailRecipientLog], int]:
    """Create unsaved EmailRecipientLog instances for sendable + skipped missing-email drivers."""
    from apps.sms.services import clean_email, render_comms_template

    logs: list[EmailRecipientLog] = []
    seen_emails: set[str] = set()
    skipped_count = 0

    for item in recipients or []:
        if not isinstance(item, dict):
            continue
        addr = clean_email(item.get("email"))
        med = (item.get("medallion") or item.get("medallion_no") or "").strip().upper()[:20]
        hack = (item.get("hack_license") or item.get("hack") or "").strip().upper()[:40]
        name = (item.get("full_name") or item.get("driver_name") or item.get("name") or "").strip()[:150]
        if not addr:
            logs.append(
                EmailRecipientLog(
                    campaign=campaign,
                    driver_hack=hack,
                    driver_name=name,
                    medallion_no=med,
                    email_address="",
                    status=EmailRecipientLog.Status.SKIPPED,
                    error_message="Missing or invalid email address",
                )
            )
            skipped_count += 1
            continue
        if addr in seen_emails:
            continue
        seen_emails.add(addr)
        logs.append(
            EmailRecipientLog(
                campaign=campaign,
                driver_hack=hack,
                driver_name=name,
                medallion_no=med,
                email_address=addr,
                rendered_subject=render_comms_template(campaign.subject, item)[:255],
                rendered_body=render_comms_template(campaign.body, item),
                status=EmailRecipientLog.Status.PENDING,
            )
        )

    for item in missing_contact or []:
        if not isinstance(item, dict):
            continue
        med = (item.get("medallion") or item.get("medallion_no") or "").strip().upper()[:20]
        hack = (item.get("hack_license") or item.get("hack") or "").strip().upper()[:40]
        name = (item.get("full_name") or item.get("driver_name") or item.get("name") or "").strip()[:150]
        logs.append(
            EmailRecipientLog(
                campaign=campaign,
                driver_hack=hack,
                driver_name=name,
                medallion_no=med,
                email_address="",
                status=EmailRecipientLog.Status.SKIPPED,
                error_message="Missing or invalid email address",
            )
        )
        skipped_count += 1

    return logs, skipped_count


def create_email_campaign(
    *,
    subject: str,
    body: str,
    label: str = "Driver Email Campaign",
    recipients: list[dict] | None = None,
    missing_contact: list[dict] | None = None,
    audience_spec: dict | None = None,
    scheduled_for=None,
    refresh_recipients_at_send: bool = True,
    inline_image_file=None,
    source_template=None,
    keep_template_image: bool = True,
    inline_image_position: str = InlineImagePosition.BOTTOM,
    inline_image_alt: str = "",
    created_by=None,
) -> EmailCampaign:
    """Persist a new queued or scheduled EmailCampaign + EmailRecipientLog rows."""
    now = timezone.now()
    is_scheduled = bool(scheduled_for and scheduled_for > now)
    spec = audience_spec if isinstance(audience_spec, dict) else {}

    initial_recipients = list(recipients or [])
    initial_missing = list(missing_contact or [])
    if is_scheduled and refresh_recipients_at_send and spec and not initial_recipients:
        from apps.sms.services import resolve_audience_recipients

        resolved = resolve_audience_recipients(spec, channel="email")
        initial_recipients = resolved["recipients"]
        initial_missing = resolved["missing_contact"]

    pos = (inline_image_position or InlineImagePosition.BOTTOM).strip().upper()
    if pos not in InlineImagePosition.values:
        pos = InlineImagePosition.BOTTOM
    alt_clean = (inline_image_alt or "").strip()[:160]

    processed_content = None
    if inline_image_file is not None:
        if isinstance(inline_image_file, ContentFile):
            processed_content = inline_image_file
        else:
            processed_content = process_inline_email_image(inline_image_file)
    elif source_template is not None and keep_template_image and source_template.has_inline_image:
        processed_content = clone_inline_image_file(source_template.inline_image)

    with transaction.atomic():
        campaign = EmailCampaign.objects.create(
            label=(label or "").strip()[:150] or "Driver Email Campaign",
            subject=(subject or "").strip()[:255],
            body=(body or "").strip(),
            inline_image_position=pos,
            inline_image_alt=alt_clean,
            status=EmailCampaign.Status.SCHEDULED if is_scheduled else EmailCampaign.Status.QUEUED,
            scheduled_for=scheduled_for if is_scheduled else None,
            refresh_recipients_at_send=bool(refresh_recipients_at_send),
            audience_spec=spec,
            created_by=created_by,
        )
        if processed_content is not None:
            campaign.inline_image.save(processed_content.name, processed_content, save=True)

        log_objs, skipped_count = _build_email_recipient_logs(
            campaign,
            initial_recipients,
            missing_contact=initial_missing,
        )
        if log_objs:
            EmailRecipientLog.objects.bulk_create(log_objs)
        campaign.total_recipients = len(log_objs)
        campaign.skipped_count = skipped_count
        campaign.save(update_fields=["total_recipients", "skipped_count"])

        if created_by is not None:
            AuditLog.objects.create(
                actor=created_by,
                module="sms",
                record_id=str(campaign.pk),
                action=(
                    "EMAIL_CAMPAIGN_SCHEDULED"
                    if is_scheduled
                    else "EMAIL_CAMPAIGN_QUEUED"
                ),
                diff_json={
                    "label": campaign.label,
                    "subject": campaign.subject,
                    "total_recipients": campaign.total_recipients,
                    "skipped_count": campaign.skipped_count,
                    "has_inline_image": campaign.has_inline_image,
                    "inline_image_position": campaign.inline_image_position,
                    "scheduled_for": campaign.scheduled_for.isoformat()
                    if campaign.scheduled_for
                    else None,
                    "refresh_recipients_at_send": campaign.refresh_recipients_at_send,
                },
            )
    return campaign


def promote_due_scheduled_email_campaigns(campaign_id: int | None = None) -> int:
    """
    Promote SCHEDULED EmailCampaign rows whose scheduled_for <= now().
    When refresh_recipients_at_send=True and audience_spec is populated,
    rebuild PENDING/SKIPPED recipients dynamically from live pos_mirror + CrmContact.
    """
    now = timezone.now()
    due_qs = EmailCampaign.objects.filter(
        status=EmailCampaign.Status.SCHEDULED,
        scheduled_for__lte=now,
    ).order_by("scheduled_for", "id")
    if campaign_id is not None:
        due_qs = due_qs.filter(pk=campaign_id)

    due_ids = list(due_qs.values_list("pk", flat=True))
    promoted = 0
    for cid in due_ids:
        with transaction.atomic():
            campaign = EmailCampaign.objects.filter(pk=cid).first()
            if (
                campaign is None
                or campaign.status != EmailCampaign.Status.SCHEDULED
                or not campaign.scheduled_for
                or campaign.scheduled_for > timezone.now()
            ):
                continue

            if campaign.refresh_recipients_at_send and campaign.audience_spec:
                from apps.sms.services import resolve_audience_recipients

                res = resolve_audience_recipients(campaign.audience_spec, channel="email")
                campaign.recipients.filter(
                    status__in=[
                        EmailRecipientLog.Status.PENDING,
                        EmailRecipientLog.Status.SKIPPED,
                    ]
                ).delete()
                log_objs, skipped_count = _build_email_recipient_logs(
                    campaign,
                    res["recipients"],
                    missing_contact=res["missing_contact"],
                )
                if log_objs:
                    EmailRecipientLog.objects.bulk_create(log_objs)
                campaign.recipients_refreshed_at = timezone.now()
                campaign.total_recipients = len(log_objs)
                campaign.skipped_count = skipped_count
                has_pending = any(
                    log.status == EmailRecipientLog.Status.PENDING for log in log_objs
                )
                if not has_pending:
                    campaign.status = EmailCampaign.Status.COMPLETED
                    campaign.completed_at = timezone.now()
                    campaign.save(
                        update_fields=[
                            "status",
                            "recipients_refreshed_at",
                            "total_recipients",
                            "skipped_count",
                            "completed_at",
                        ]
                    )
                else:
                    campaign.status = EmailCampaign.Status.QUEUED
                    campaign.save(
                        update_fields=[
                            "status",
                            "recipients_refreshed_at",
                            "total_recipients",
                            "skipped_count",
                        ]
                    )
            else:
                has_pending = campaign.recipients.filter(
                    status=EmailRecipientLog.Status.PENDING
                ).exists()
                if not has_pending:
                    campaign.status = EmailCampaign.Status.COMPLETED
                    campaign.completed_at = timezone.now()
                    campaign.save(update_fields=["status", "completed_at"])
                else:
                    campaign.status = EmailCampaign.Status.QUEUED
                    campaign.save(update_fields=["status"])
            promoted += 1
    return promoted


def process_email_queue(
    campaign_id: int | None = None,
    sleep_fn=None,
    min_pacing_seconds: float | None = None,
) -> dict:
    """
    Promote due scheduled EmailCampaign rows and dispatch pending recipients in batches
    over a reused mail backend connection while respecting Daily Send Cap and cancel requests.
    """
    sleep_impl = time.sleep if sleep_fn is None else sleep_fn
    promoted = promote_due_scheduled_email_campaigns(campaign_id=campaign_id)
    if campaign_id is None:
        from apps.sms.monthly_services import enqueue_due_monthly_email_rules

        enqueue_due_monthly_email_rules()
    cfg = DriverEmailSettings.get_solo()

    if not cfg.is_enabled:
        return {
            "skipped": True,
            "reason": "Driver Email dispatch is disabled in Admin Settings.",
            "promoted": promoted,
            "campaigns_processed": 0,
            "sent": 0,
            "failed": 0,
            "skipped_count": 0,
            "cancelled": 0,
            "cap_reached": False,
        }

    remaining_cap = max(0, int(cfg.daily_send_cap) - get_emails_sent_last_24h())
    if remaining_cap <= 0:
        return {
            "skipped": False,
            "reason": f"Daily send cap ({cfg.daily_send_cap}) reached for rolling 24h window.",
            "promoted": promoted,
            "campaigns_processed": 0,
            "sent": 0,
            "failed": 0,
            "skipped_count": 0,
            "cancelled": 0,
            "cap_reached": True,
        }

    qs = EmailCampaign.objects.filter(
        status__in=[EmailCampaign.Status.QUEUED, EmailCampaign.Status.SENDING]
    ).order_by("created_at", "id")
    if campaign_id is not None:
        qs = qs.filter(pk=campaign_id)

    campaigns = list(qs)
    campaigns_processed = 0
    total_sent = 0
    total_failed = 0
    total_skipped = 0
    total_cancelled = 0
    cap_reached = False
    batch_size = max(1, int(cfg.batch_size or 25))
    pacing_seconds = cfg.pacing_seconds
    if min_pacing_seconds is not None and min_pacing_seconds > 0:
        pacing_seconds = max(pacing_seconds, float(min_pacing_seconds))

    for campaign in campaigns:
        if remaining_cap <= 0:
            cap_reached = True
            break

        campaigns_processed += 1
        now = timezone.now()
        if campaign.status == EmailCampaign.Status.QUEUED:
            campaign.status = EmailCampaign.Status.SENDING
            campaign.started_at = campaign.started_at or now
            campaign.save(update_fields=["status", "started_at"])

        # Load inline image payload ONCE per campaign batch
        inline_payload = (
            load_inline_image_payload(campaign.inline_image, cid_seed=f"camp-{campaign.pk}")
            if campaign.has_inline_image
            else None
        )

        pending = list(
            campaign.recipients.filter(status=EmailRecipientLog.Status.PENDING).order_by("id")
        )
        cancelled_mid = False

        to_process = pending[:remaining_cap]
        if len(pending) > remaining_cap:
            cap_reached = True

        for chunk_start in range(0, len(to_process), batch_size):
            chunk = to_process[chunk_start : chunk_start + batch_size]
            gmail_session = None
            session_error: Exception | None = None
            try:
                info, sender_email, _source = resolve_driver_email_gmail_credentials(cfg)
                gmail_session = create_gmail_api_session(info, sender_email)
            except Exception as exc:
                session_error = exc

            try:
                for idx, rec in enumerate(chunk):
                    cancel_flag = (
                        EmailCampaign.objects.filter(pk=campaign.pk)
                        .values_list("cancel_requested", flat=True)
                        .first()
                    )
                    if cancel_flag:
                        rem_ids = [
                            r.pk
                            for r in campaign.recipients.filter(
                                status=EmailRecipientLog.Status.PENDING
                            )
                        ]
                        if rem_ids:
                            EmailRecipientLog.objects.filter(pk__in=rem_ids).update(
                                status=EmailRecipientLog.Status.CANCELLED
                            )
                            total_cancelled += len(rem_ids)
                        campaign.status = EmailCampaign.Status.CANCELLED
                        campaign.completed_at = timezone.now()
                        campaign.save(update_fields=["status", "completed_at"])
                        cancelled_mid = True
                        break

                    if not rec.email_address:
                        rec.status = EmailRecipientLog.Status.SKIPPED
                        rec.error_message = "Missing or invalid email address"
                        rec.save(update_fields=["status", "error_message"])
                        campaign.skipped_count += 1
                        total_skipped += 1
                        campaign.save(update_fields=["skipped_count"])
                        continue

                    try:
                        if gmail_session is None and session_error is not None:
                            raise session_error
                        send_single_driver_email(
                            to_email=rec.email_address,
                            subject=rec.rendered_subject or campaign.subject,
                            body_text=rec.rendered_body or campaign.body,
                            inline_image_payload=inline_payload,
                            inline_image_position=campaign.inline_image_position,
                            inline_image_alt=campaign.inline_image_alt,
                            cfg=cfg,
                            gmail_session=gmail_session,
                            sleep_fn=sleep_impl,
                        )

                        rec.status = EmailRecipientLog.Status.SENT
                        rec.sent_at = timezone.now()
                        rec.error_message = ""
                        rec.save(update_fields=["status", "sent_at", "error_message"])
                        campaign.sent_count += 1
                        total_sent += 1
                        remaining_cap -= 1
                        campaign.save(update_fields=["sent_count"])
                    except Exception as exc:
                        rec.status = EmailRecipientLog.Status.FAILED
                        rec.error_message = f"{exc.__class__.__name__}: {str(exc)}"[:350]
                        rec.save(update_fields=["status", "error_message"])
                        campaign.failed_count += 1
                        total_failed += 1
                        campaign.save(update_fields=["failed_count"])

                    if idx < len(chunk) - 1 and pacing_seconds > 0:
                        sleep_impl(pacing_seconds)
            finally:
                if gmail_session is not None:
                    close_fn = getattr(gmail_session, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass

            if cancelled_mid:
                break

        if not cancelled_mid:
            still_pending = campaign.recipients.filter(
                status=EmailRecipientLog.Status.PENDING
            ).exists()
            if not still_pending:
                campaign.status = EmailCampaign.Status.COMPLETED
                campaign.completed_at = timezone.now()
                campaign.save(update_fields=["status", "completed_at"])

    return {
        "skipped": False,
        "reason": (
            f"Daily send cap ({cfg.daily_send_cap}) reached; remaining emails paused cleanly."
            if cap_reached
            else ""
        ),
        "promoted": promoted,
        "campaigns_processed": campaigns_processed,
        "sent": total_sent,
        "failed": total_failed,
        "skipped_count": total_skipped,
        "cancelled": total_cancelled,
        "cap_reached": cap_reached,
    }

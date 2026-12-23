from django.core.management.base import BaseCommand

from apps.sms.email_services import process_email_queue
from apps.sms.models import MonthlyOutreachRule
from apps.sms.monthly_services import (
    enqueue_due_monthly_email_rules,
    enqueue_due_monthly_sms_rules,
    preview_monthly_outreach_rule,
)
from apps.sms.services import process_sms_queue


class Command(BaseCommand):
    help = "Evaluate and enqueue due MonthlyOutreachRule automations for SMS and Driver Email."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview matching fleet + extra/boss recipients without queueing or sending.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Enqueue immediately regardless of day-of-month, trigger time, or active status.",
        )
        parser.add_argument(
            "--rule-id",
            type=int,
            default=None,
            help="Optional specific MonthlyOutreachRule ID to evaluate.",
        )
        parser.add_argument(
            "--drain",
            action="store_true",
            help="Immediately drain newly enqueued SMS/Email queue jobs in this process.",
        )

    def handle(self, *args, **options):
        rule_id = options.get("rule_id")
        force = bool(options.get("force"))
        dry_run = bool(options.get("dry_run"))
        drain = bool(options.get("drain"))

        if dry_run:
            qs = MonthlyOutreachRule.objects.all()
            if not force:
                qs = qs.filter(is_active=True)
            if rule_id is not None:
                qs = qs.filter(pk=rule_id)
            rules = list(qs.order_by("id"))
            if not rules:
                self.stdout.write("[DRY-RUN] No matching MonthlyOutreachRule rows found.")
                return
            for rule in rules:
                prev = preview_monthly_outreach_rule(rule)
                parts = [f"Rule #{rule.pk} '{rule.title}' ({rule.get_channel_display()}, {rule.schedule_display})"]
                if prev["sms"]:
                    parts.append(
                        f"SMS={prev['sms']['sendable_count']} sendable "
                        f"(extras={prev['sms']['extra_count']}, fleet={prev['sms']['fleet_count']}, "
                        f"est_segs={prev['sms']['estimated_segments']})"
                    )
                if prev["email"]:
                    parts.append(
                        f"Email={prev['email']['sendable_count']} sendable "
                        f"(extras={prev['email']['extra_count']}, fleet={prev['email']['fleet_count']})"
                    )
                self.stdout.write("[DRY-RUN] " + " | ".join(parts))
            return

        sms_res = enqueue_due_monthly_sms_rules(rule_id=rule_id, force=force)
        email_res = enqueue_due_monthly_email_rules(rule_id=rule_id, force=force)

        if drain:
            for job in sms_res.get("jobs") or []:
                process_sms_queue(job_id=job.pk)
            for camp in email_res.get("campaigns") or []:
                process_email_queue(campaign_id=camp.pk)

        self.stdout.write(
            f"[OK] Monthly outreach evaluated: sms_enqueued={sms_res['enqueued_rules']}, "
            f"email_enqueued={email_res['enqueued_rules']}."
        )

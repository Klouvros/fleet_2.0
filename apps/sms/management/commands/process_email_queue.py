from django.core.management.base import BaseCommand

from apps.sms.email_services import process_email_queue


class Command(BaseCommand):
    help = "Promote scheduled driver email campaigns and process queued email batches."

    def add_arguments(self, parser):
        parser.add_argument(
            "--campaign-id",
            type=int,
            default=None,
            help="Optional specific EmailCampaign ID to process.",
        )
        parser.add_argument(
            "--no-pacing",
            action="store_true",
            help="Skip inter-email sleep delay (intended for testing/backfill).",
        )

    def handle(self, *args, **options):
        sleep_fn = (lambda _s: None) if options["no_pacing"] else None
        kwargs = {"campaign_id": options["campaign_id"]}
        if sleep_fn is not None:
            kwargs["sleep_fn"] = sleep_fn
        res = process_email_queue(**kwargs)
        if res.get("skipped"):
            self.stdout.write(f"[SKIPPED] {res['reason']}")
            return
        self.stdout.write(
            self.style.SUCCESS(
                f"[OK] Email queue processed: promoted={res['promoted']}, "
                f"campaigns={res['campaigns_processed']}, sent={res['sent']}, "
                f"failed={res['failed']}, skipped={res['skipped_count']}, "
                f"cancelled={res['cancelled']}, cap_reached={res['cap_reached']}."
            )
        )

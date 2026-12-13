from django.core.management.base import BaseCommand

from apps.sms.services import process_sms_queue


class Command(BaseCommand):
    help = "Process queued JustCall SMS batch jobs sequentially with configured pacing."

    def add_arguments(self, parser):
        parser.add_argument(
            "--job-id",
            type=int,
            default=None,
            help="Optional specific SmsBatchJob ID to process.",
        )

    def handle(self, *args, **options):
        job_id = options.get("job_id")
        res = process_sms_queue(job_id=job_id)
        self.stdout.write(
            f"[OK] SMS queue processed: jobs={res['jobs_processed']}, "
            f"sent={res['sent']}, failed={res['failed']}, "
            f"skipped={res['skipped']}, cancelled={res['cancelled']}."
        )

from __future__ import annotations

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.crm.lead_services import seed_qml_winback_leads

User = get_user_model()


class Command(BaseCommand):
    help = (
        "Seed dormant former Bekman's drivers as QML Driver Leasing win-back leads "
        "after batch-verifying active, unexpired TLC licenses via NYC Open Data (jb3k-j3gp)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--days-inactive",
            type=int,
            default=60,
            help="Minimum days since last Bekman's receipt/hire activity (default: 60).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=200,
            help="Maximum TLC-verified leads to seed in this run (default: 200).",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=60,
            help="Hack licenses per NYC Open Data Socrata batch (1–75, default: 60).",
        )
        parser.add_argument(
            "--assign-to",
            type=str,
            default="",
            help="Optional Fleet 2.0 username to assign newly seeded leads to.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview eligible TLC-verified leads without writing to Postgres.",
        )
        parser.add_argument(
            "--exclude-negative-balance",
            action="store_true",
            default=None,
            help="Override CRM Settings to exclude drivers with negative Bekman's balance beyond threshold.",
        )
        parser.add_argument(
            "--max-debt",
            type=str,
            default="",
            help="Optional negative balance threshold override (e.g. 500.00).",
        )

    def handle(self, *args, **options):
        assign_user = None
        assign_username = (options.get("assign_to") or "").strip()
        if assign_username:
            assign_user = User.objects.filter(username=assign_username, is_active=True).first()
            if assign_user is None:
                raise CommandError(f"Active user '{assign_username}' not found.")

        max_debt = None
        raw_debt = (options.get("max_debt") or "").strip()
        if raw_debt:
            try:
                max_debt = Decimal(raw_debt)
            except Exception as exc:  # noqa: BLE001
                raise CommandError(f"Invalid --max-debt value '{raw_debt}': {exc}") from exc

        res = seed_qml_winback_leads(
            days_inactive=options["days_inactive"],
            limit=options["limit"],
            batch_size=options["batch_size"],
            assign_to=assign_user,
            dry_run=bool(options["dry_run"]),
            exclude_negative_balance=options["exclude_negative_balance"],
            max_debt_threshold=max_debt,
        )

        prefix = "[DRY-RUN] " if res["dry_run"] else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Win-back scan complete: scanned={res['dormant_scanned']}, "
                f"eligible_for_tlc={res.get('candidates_eligible_for_tlc', 0)}, "
                f"checked_tlc={res['candidates_checked_tlc']}, "
                f"tlc_active={res['tlc_verified_eligible']}, "
                f"tlc_inactive={res['tlc_inactive_skipped']}, "
                f"{'would_create' if res['dry_run'] else 'created'}={res['would_create'] if res['dry_run'] else res['created']}"
            )
        )
        self.stdout.write(f"Skipped breakdown: {res['skipped']}")
        if res["errors"]:
            for err in res["errors"]:
                self.stderr.write(self.style.WARNING(f"API error: {err}"))

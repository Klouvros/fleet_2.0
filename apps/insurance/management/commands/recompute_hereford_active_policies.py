from django.core.management.base import BaseCommand

from apps.insurance.services import recompute_hereford_active_policies


class Command(BaseCommand):
    help = (
        "Re-evaluate is_active across all non-blank-status Hereford LiabilityPolicy rows "
        "using the current InsuranceSettings tiered status rules and active pos_mirror links."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview activation/deactivation counts without modifying the database.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        res = recompute_hereford_active_policies(dry_run=dry_run)
        if res.get("skipped"):
            self.stderr.write(
                self.style.WARNING(
                    f"Skipped Hereford active recompute: {res.get('reason', 'unknown')}"
                )
            )
            return

        prefix = "[DRY RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Recomputed Hereford active policies: "
                f"evaluated={res['evaluated_hereford']}, "
                f"active_hereford={res['active_hereford']}, "
                f"activated={res['activated']}, "
                f"deactivated={res['deactivated']}, "
                f"legacy_deactivated={res['legacy_deactivated']}, "
                f"preserved_blank_status={res['preserved_blank_status']}."
            )
        )
        if res.get("medallion_collisions"):
            self.stdout.write(
                self.style.WARNING(
                    f"Resolved {len(res['medallion_collisions'])} cross-policy medallion collision(s)."
                )
            )
        if res.get("unrecognized_statuses"):
            self.stdout.write(
                self.style.WARNING(
                    "Unrecognized Hereford statuses found: "
                    + ", ".join(res["unrecognized_statuses"])
                )
            )

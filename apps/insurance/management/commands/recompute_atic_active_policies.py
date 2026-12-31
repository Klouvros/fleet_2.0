from django.core.management.base import BaseCommand

from apps.insurance.services import recompute_atic_active_policies


class Command(BaseCommand):
    help = (
        "Re-evaluate is_active across all non-blank-status ATIC LiabilityPolicy rows "
        "using the current InsuranceSettings ATIC tiered status rules and active pos_mirror links."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview activation/deactivation counts without modifying the database.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        res = recompute_atic_active_policies(dry_run=dry_run)
        if res.get("skipped"):
            self.stderr.write(
                self.style.WARNING(
                    f"Skipped ATIC active recompute: {res.get('reason', 'unknown')}"
                )
            )
            return

        prefix = "[DRY RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Recomputed ATIC active policies: "
                f"evaluated={res['evaluated_atic']}, "
                f"active_atic={res['active_atic']}, "
                f"activated={res['activated']}, "
                f"deactivated={res['deactivated']}, "
                f"legacy_deactivated={res['legacy_deactivated']}, "
                f"preserved_blank_status={res['preserved_blank_status']}, "
                f"preserved_other_carrier={res['preserved_other_carrier']}."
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
                    "Unrecognized ATIC statuses found: "
                    + ", ".join(res["unrecognized_statuses"])
                )
            )

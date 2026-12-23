from django.core.management.base import BaseCommand, CommandError

from apps.crm.services import get_crm_purge_counts, purge_crm_data
from apps.hack_ups.services import get_hack_ups_purge_counts, purge_hack_ups_data
from apps.insurance.services import get_insurance_purge_counts, purge_insurance_data

VALID_MODULES = ("hack_ups", "crm", "insurance")


class Command(BaseCommand):
    help = (
        "Pre-transition purge for Hack Ups, CRM, and/or Insurance & Surcharges. "
        "Runs in dry-run mode by default; pass --commit --yes to delete rows."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--modules",
            type=str,
            default="hack_ups,crm,insurance",
            help="Comma-separated list of modules to purge: hack_ups,crm,insurance",
        )
        parser.add_argument(
            "--commit",
            action="store_true",
            default=False,
            help="Actually execute deletions (without --commit, runs as a dry-run preview).",
        )
        parser.add_argument(
            "--yes",
            action="store_true",
            default=False,
            help="Confirm destructive purge when --commit is passed.",
        )
        parser.add_argument(
            "--clear-tlc-cache",
            action="store_true",
            default=False,
            help="CRM: also clear cached CrmTlcStatus rows.",
        )
        parser.add_argument(
            "--preserve-exemptions",
            action="store_true",
            default=False,
            help="Insurance: preserve MedallionInsuranceLink rows with admin exemptions or staff notes.",
        )
        parser.add_argument(
            "--preserve-bekmans-accidents",
            action="store_true",
            default=False,
            help="Insurance: keep AccidentRecord rows synced from Bekman's pos_accidents.",
        )

    def handle(self, *args, **options):
        raw_modules = [
            m.strip().lower()
            for m in (options["modules"] or "").split(",")
            if m.strip()
        ]
        if not raw_modules:
            raise CommandError("Specify at least one module via --modules hack_ups,crm,insurance")
        invalid = [m for m in raw_modules if m not in VALID_MODULES]
        if invalid:
            raise CommandError(
                f"Unknown module(s): {', '.join(invalid)}. Valid: {', '.join(VALID_MODULES)}"
            )

        commit = bool(options["commit"])
        if commit and not options["yes"]:
            raise CommandError("Destructive purge requires both --commit and --yes.")

        mode_label = "COMMIT" if commit else "DRY-RUN"
        self.stdout.write(self.style.WARNING(f"[{mode_label}] Target modules: {', '.join(raw_modules)}"))

        if "hack_ups" in raw_modules:
            counts = get_hack_ups_purge_counts()
            self.stdout.write(f"  hack_ups -> {counts}")
            if commit:
                deleted = purge_hack_ups_data()
                self.stdout.write(self.style.SUCCESS(f"  hack_ups PURGED -> {deleted}"))

        if "crm" in raw_modules:
            counts = get_crm_purge_counts()
            self.stdout.write(
                f"  crm -> {counts} (clear_tlc_cache={options['clear_tlc_cache']})"
            )
            if commit:
                deleted = purge_crm_data(clear_tlc_cache=bool(options["clear_tlc_cache"]))
                self.stdout.write(self.style.SUCCESS(f"  crm PURGED -> {deleted}"))

        if "insurance" in raw_modules:
            counts = get_insurance_purge_counts()
            self.stdout.write(
                f"  insurance -> {counts} "
                f"(preserve_exemptions={options['preserve_exemptions']}, "
                f"preserve_bekmans_accidents={options['preserve_bekmans_accidents']})"
            )
            if commit:
                deleted = purge_insurance_data(
                    preserve_exemptions=bool(options["preserve_exemptions"]),
                    preserve_bekmans_accidents=bool(options["preserve_bekmans_accidents"]),
                )
                self.stdout.write(self.style.SUCCESS(f"  insurance PURGED -> {deleted}"))

        if not commit:
            self.stdout.write(
                self.style.NOTICE("Dry-run complete (0 rows deleted). Re-run with --commit --yes to purge.")
            )

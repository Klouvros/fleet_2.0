from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand

ROLE_GROUPS = (
    "Admin",
    "Operations",
    "Read-Only",
    "Customer Service",
    "Executive",
)


class Command(BaseCommand):
    help = "Idempotently create the 4 staff role groups (production-safe; creates no dev accounts)."

    def handle(self, *args, **options):
        for group_name in ROLE_GROUPS:
            _, created = Group.objects.get_or_create(name=group_name)
            status = "created" if created else "exists"
            self.stdout.write(f"Group '{group_name}': {status}")

        self.stdout.write(self.style.SUCCESS("Staff role groups initialized."))

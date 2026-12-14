import os

from django.conf import settings
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError

from apps.core.management.commands.init_roles import ROLE_GROUPS
from apps.core.models import StaffModuleAccess, User

DEV_USERS = (
    {
        "username": "admin_dev",
        "email": "admin@fleet.local",
        "first_name": "Alex",
        "last_name": "Admin",
        "user_type": User.UserType.STAFF,
        "group": "Admin",
        "is_staff": True,
        "is_superuser": True,
        "pos_driver_id": None,
    },
    {
        "username": "ops_dev",
        "email": "ops@fleet.local",
        "first_name": "Olivia",
        "last_name": "Operations",
        "user_type": User.UserType.STAFF,
        "group": "Operations",
        "is_staff": False,
        "is_superuser": False,
        "pos_driver_id": None,
    },
    {
        "username": "cs_dev",
        "email": "cs@fleet.local",
        "first_name": "Casey",
        "last_name": "Service",
        "user_type": User.UserType.STAFF,
        "group": "Customer Service",
        "is_staff": False,
        "is_superuser": False,
        "pos_driver_id": None,
    },
    {
        "username": "exec_dev",
        "email": "exec@fleet.local",
        "first_name": "Evan",
        "last_name": "Executive",
        "user_type": User.UserType.STAFF,
        "group": "Executive",
        "is_staff": False,
        "is_superuser": False,
        "pos_driver_id": None,
    },
    {
        "username": "driver_dev",
        "email": "driver@fleet.local",
        "first_name": "Devon",
        "last_name": "Driver",
        "user_type": User.UserType.DRIVER,
        "group": None,
        "is_staff": False,
        "is_superuser": False,
        "pos_driver_id": "DRV-001",
    },
)


class Command(BaseCommand):
    help = "Idempotently seed Phase 0 staff role groups and local development test users."

    def add_arguments(self, parser):
        parser.add_argument(
            "--allow-prod",
            action="store_true",
            help="Explicitly allow running dev user seeding when DEBUG=False.",
        )

    def handle(self, *args, **options):
        if not settings.DEBUG and not options["allow_prod"]:
            raise CommandError(
                "Refusing to run seed_phase0 when DEBUG=False to prevent dev passwords in production. "
                "Run `python manage.py init_roles` in production, or pass --allow-prod to override."
            )

        dev_password = os.getenv("DEV_SEED_PASSWORD", "devpass123!")

        groups_by_name = {}
        for group_name in ROLE_GROUPS:
            group, created = Group.objects.get_or_create(name=group_name)
            groups_by_name[group_name] = group
            status = "created" if created else "exists"
            self.stdout.write(f"Group '{group_name}': {status}")

        for spec in DEV_USERS:
            user, created = User.objects.get_or_create(
                username=spec["username"],
                defaults={
                    "email": spec["email"],
                    "first_name": spec["first_name"],
                    "last_name": spec["last_name"],
                    "user_type": spec["user_type"],
                    "is_staff": spec["is_staff"],
                    "is_superuser": spec["is_superuser"],
                    "pos_driver_id": spec["pos_driver_id"],
                },
            )

            user.email = spec["email"]
            user.first_name = spec["first_name"]
            user.last_name = spec["last_name"]
            user.user_type = spec["user_type"]
            user.is_staff = spec["is_staff"]
            user.is_superuser = spec["is_superuser"]
            user.pos_driver_id = spec["pos_driver_id"]
            if created or not user.check_password(dev_password):
                user.set_password(dev_password)
            user.save()

            if spec["group"]:
                user.groups.set([groups_by_name[spec["group"]]])
            else:
                user.groups.clear()

            if (
                spec["user_type"] == User.UserType.STAFF
                and not spec["is_superuser"]
                and spec["group"] != "Admin"
            ):
                level = (
                    StaffModuleAccess.AccessLevel.EDIT
                    if spec["group"] == "Operations"
                    else StaffModuleAccess.AccessLevel.READ_ONLY
                )
                StaffModuleAccess.objects.update_or_create(
                    user=user,
                    module_key="contracts",
                    defaults={"access_level": level},
                )

            status = "created" if created else "updated"
            self.stdout.write(
                f"User '{user.username}' ({user.user_type}, group={spec['group'] or 'None'}, "
                f"is_staff={user.is_staff}, is_superuser={user.is_superuser}): {status}"
            )

        self.stdout.write(self.style.SUCCESS("Phase 0 seed complete."))

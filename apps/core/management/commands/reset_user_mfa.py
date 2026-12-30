"""Break-glass CLI command to reset TOTP and recovery devices for a locked-out user."""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.core.models import AuditLog
from apps.core.security import reset_user_mfa_devices

User = get_user_model()


class Command(BaseCommand):
    help = "Reset TOTP and recovery MFA devices for a staff/superuser account (CLI break-glass)."

    def add_arguments(self, parser):
        parser.add_argument("username", type=str, help="Username whose 2FA devices should be cleared.")

    def handle(self, *args, **options):
        username = (options["username"] or "").strip()
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist as exc:
            raise CommandError(f"User '{username}' not found.") from exc

        counts = reset_user_mfa_devices(user)
        AuditLog.objects.create(
            actor=None,
            module="core",
            record_id=str(user.pk),
            action="CLI_MFA_RESET",
            diff_json={"username": user.username, **counts},
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Reset 2FA for '{user.username}' "
                f"(totp_deleted={counts['totp_deleted']}, static_deleted={counts['static_deleted']})."
            )
        )

"""Confirm existing ISP operator logins that predate the signup mail gate.

New signups must open the confirmation link before they can sign in. Accounts
created before that rule have no ``EmailConfirmed`` row, so their correct
password is refused. This one-off command closes that gap for active ISP
operators; platform staff already bypass the gate and are left alone.
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from apps.accounts import verification
from apps.accounts.models import EmailConfirmed, Membership


class Command(BaseCommand):
    help = (
        "Confirm existing ISP operator logins. Dry run unless --apply is given; "
        "run once after deploying the confirmation gate, not routinely."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write the confirmations. Without this, only list what would change.",
        )
        parser.add_argument(
            "--include-staff",
            action="store_true",
            help="Also confirm staff/superuser logins (normally unnecessary).",
        )

    def handle(self, *args, **options):
        User = get_user_model()
        member_ids = list(Membership.objects.values_list("user_id", flat=True).distinct())
        users = User.objects.filter(pk__in=member_ids, is_active=True)
        if not options["include_staff"]:
            users = users.filter(is_staff=False, is_superuser=False)
        users = users.order_by("pk")

        confirmed_ids = set(
            EmailConfirmed.objects.filter(user_id__in=member_ids).values_list(
                "user_id", flat=True
            )
        )
        pending = [user for user in users if user.pk not in confirmed_ids]

        if not pending:
            self.stdout.write(
                self.style.SUCCESS("Every active ISP operator is already confirmed.")
            )
            return

        for user in pending:
            label = user.email or user.get_username()
            if options["apply"]:
                verification.mark_verified(user)
                self.stdout.write(self.style.SUCCESS(f"Confirmed {label}"))
            else:
                self.stdout.write(f"Would confirm {label}")

        if options["apply"]:
            self.stdout.write(
                self.style.SUCCESS(f"Confirmed {len(pending)} login(s).")
            )
        else:
            self.stdout.write(
                self.style.WARNING(
                    f"{len(pending)} login(s) would be confirmed. "
                    "Re-run with --apply to write."
                )
            )

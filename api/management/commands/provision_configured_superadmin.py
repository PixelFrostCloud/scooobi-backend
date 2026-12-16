from getpass import getpass

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import connection


def _provision_superadmin(email, password):
    User = get_user_model()
    matches = list(User.objects.filter(email__iexact=email).order_by("pk"))
    if len(matches) > 1:
        raise CommandError("More than one user has the configured superadmin email; resolve the duplicates first.")

    if matches:
        user = matches[0]
    else:
        username_field = User.USERNAME_FIELD
        username = email
        if User.objects.filter(**{f"{username_field}__iexact": username}).exists():
            raise CommandError("The configured email conflicts with an existing username; resolve the account first.")
        user = User(**{username_field: username, "email": email})

    try:
        validate_password(password, user)
    except ValidationError as exc:
        raise CommandError("; ".join(exc.messages)) from exc

    user.email = email
    user.is_active = True
    user.is_staff = True
    user.is_superuser = True
    user.set_password(password)
    user.save()
    return user, not bool(matches)


class Command(BaseCommand):
    help = "Create or reset the configured superadmin in a remote PostgreSQL database."

    def add_arguments(self, parser):
        parser.add_argument(
            "--confirm-email",
            required=True,
            help="Must match DJANGO_SUPERADMIN_EMAIL exactly (case-insensitive).",
        )

    def handle(self, *args, **options):
        email = getattr(settings, "SUPERADMIN_EMAIL", "").strip()
        if not email:
            raise CommandError("DJANGO_SUPERADMIN_EMAIL is not configured.")
        if options["confirm_email"].strip().casefold() != email.casefold():
            raise CommandError("--confirm-email must match DJANGO_SUPERADMIN_EMAIL.")
        if connection.vendor != "postgresql":
            raise CommandError("Refusing to modify a non-PostgreSQL database.")

        host = connection.settings_dict.get("HOST", "").strip()
        database = connection.settings_dict.get("NAME", "")
        if not host or host.casefold() in {"localhost", "127.0.0.1", "::1"}:
            raise CommandError("Refusing to modify a local database; use Render's external PostgreSQL URL.")

        connection.ensure_connection()
        self.stdout.write(f"Connected to PostgreSQL at {host}, database {database}.")
        typed_email = input(f"Type {email} to confirm the production account: ").strip()
        if typed_email.casefold() != email.casefold():
            raise CommandError("Email confirmation did not match; no account was changed.")

        password = getpass("New superadmin password (input hidden): ")
        confirmation = getpass("Confirm new password (input hidden): ")
        if not password or password != confirmation:
            raise CommandError("Passwords were empty or did not match; no account was changed.")

        user, created = _provision_superadmin(email, password)
        action = "Created" if created else "Updated"
        self.stdout.write(self.style.SUCCESS(f"{action} configured superadmin account: {user.email}"))

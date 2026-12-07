"""Create the first organization, its first account, and the membership that binds them.

A LOCAL WORKSPACE BOOTSTRAP, NOT AN ADMIN ENDPOINT. It runs from a shell on the
machine that owns the database, which is the only place a password can be
entered without it crossing a network, and it is the only path in this build that
writes a role. Three consequences follow, and each is deliberate:

* The role is an OPERATOR flag, validated against the declared vocabulary, and
  written to BOTH ``UserProfile.role`` (the mirror) and ``Membership.role`` (the
  authority). A mirror and an authority that disagree is the split-brain the
  source spent a campaign removing, so the one command that creates both writes
  both.
* The organization is an OPERATOR flag and is NOT read from any request. No
  request body in this build can name an organization or a role; the login view
  derives both from the authenticated account.
* The password comes from an interactive prompt or from
  ``BINAH_BOOTSTRAP_PASSWORD`` -- never from an argument, because arguments land
  in shell history and in the process table.

IDEMPOTENT PER LEG, so a failed run re-runs safely:

* an existing organization with the slug is reused, not recreated;
* an existing account with the email is reused, and is REFUSED if its profile
  points at a different organization (re-pointing a OneToOne profile would move
  that person across tenants);
* an account that already has a usable password is refused unless
  ``--reset-password`` is passed.
"""

from __future__ import annotations

import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from users.access_roles import organization_bound
from users.models import DECLARED_ROLE_VOCABULARY, Membership, Organization, UserProfile

PASSWORD_ENV_VAR = "BINAH_BOOTSTRAP_PASSWORD"

ROLE_CHOICES = sorted(DECLARED_ROLE_VOCABULARY)


class Command(BaseCommand):
    help = (
        "Create a local workspace: an organization, an account with a password, "
        "its profile and its membership. Interactive password prompt or "
        f"{PASSWORD_ENV_VAR}. Idempotent per leg."
    )

    def add_arguments(self, parser):
        parser.add_argument("--org-name", required=True, help="Organization display name.")
        parser.add_argument("--org-slug", required=True, help="Organization slug (unique).")
        parser.add_argument("--email", required=True, help="Account email; also the username.")
        parser.add_argument("--first-name", default="", help="First name (optional).")
        parser.add_argument("--last-name", default="", help="Last name (optional).")
        parser.add_argument(
            "--role",
            default="user",
            choices=ROLE_CHOICES,
            help="Role written to the profile mirror and to the membership authority.",
        )
        parser.add_argument(
            "--reset-password",
            action="store_true",
            help="Rotate the password of an account that already has a usable one.",
        )
        parser.add_argument(
            "--no-input",
            action="store_true",
            help=f"Never prompt; require {PASSWORD_ENV_VAR}. For scripted runs.",
        )

    def handle(self, *args, **options):
        email = str(options["email"]).strip().lower()
        org_name = str(options["org_name"]).strip()
        org_slug = str(options["org_slug"]).strip()
        first_name = str(options["first_name"] or "").strip()
        last_name = str(options["last_name"] or "").strip()
        role = str(options["role"])
        reset = bool(options["reset_password"])

        if not email or "@" not in email:
            raise CommandError(f"--email {email!r} is not an email address; refusing.")
        if not org_name or not org_slug:
            raise CommandError("--org-name and --org-slug are required; refusing.")
        if role not in DECLARED_ROLE_VOCABULARY:
            raise CommandError(f"--role {role!r} is not in the declared vocabulary; refusing.")

        password = self._resolve_password(no_input=bool(options["no_input"]))

        User = get_user_model()

        organization, organization_created = Organization.objects.get_or_create(
            slug=org_slug,
            defaults={"name": org_name},
        )
        if not organization_created and organization.name != org_name:
            self.stdout.write(
                self.style.WARNING(
                    f"organization {org_slug!r} already exists with name "
                    f"{organization.name!r}; keeping the existing name"
                )
            )

        existing_user = User.objects.filter(email__iexact=email).order_by("id").first()
        if existing_user is not None:
            existing_profile = (
                UserProfile.all_objects.filter(user=existing_user).first()
            )
            if existing_profile is not None and str(
                existing_profile.organization_id
            ) != str(organization.id):
                raise CommandError(
                    f"refusing to bootstrap {email!r}: that account already belongs "
                    f"to organization {existing_profile.organization_id}, not "
                    f"{organization.id}. UserProfile is OneToOne with User, so "
                    "re-pointing it would move the person across tenants."
                )
            if existing_user.has_usable_password() and not reset:
                raise CommandError(
                    f"refusing to bootstrap {email!r}: that account already has a "
                    "usable password. Pass --reset-password to rotate it."
                )

        # The organization row carries no organization column and therefore no
        # policy, so it is written outside the bind. The two TENANT tables are
        # written inside it, so the RLS bind covers the writes rather than being
        # bypassed by them.
        with transaction.atomic():
            if existing_user is None:
                user = User.objects.create_user(
                    username=email,
                    email=email,
                    password=password,
                    first_name=first_name,
                    last_name=last_name,
                )
                user_created = True
            else:
                user = existing_user
                user.set_password(password)
                user.save(update_fields=["password"])
                user_created = False

            with organization_bound(organization.id):
                profile = UserProfile.all_objects.filter(user=user).first()
                if profile is None:
                    profile = UserProfile.all_objects.create(
                        user=user,
                        organization=organization,
                        role=role,
                        is_active=True,
                    )
                    profile_created = True
                else:
                    profile.organization = organization
                    profile.role = role
                    profile.is_active = True
                    profile.save()
                    profile_created = False

                membership = (
                    Membership.all_objects.filter(
                        organization=organization, user=user
                    )
                    .order_by("-updated_at")
                    .first()
                )
                if membership is None:
                    membership = Membership.all_objects.create(
                        organization=organization,
                        user=user,
                        role=role,
                        is_active=True,
                    )
                    membership_created = True
                else:
                    membership.role = role
                    membership.is_active = True
                    membership.save(update_fields=["role", "is_active", "updated_at"])
                    membership_created = False

        self.stdout.write(
            self.style.SUCCESS(f"Bootstrapped {email} in workspace {org_slug!r}")
        )
        # Machine block: plain lines, one write each, so an operator can parse it
        # with `grep ^BOOTSTRAP_`. The password is never echoed: it came from the
        # operator or their environment.
        self.stdout.write(f"BOOTSTRAP_EMAIL={email}")
        self.stdout.write(f"BOOTSTRAP_ORG_ID={organization.id}")
        self.stdout.write(f"BOOTSTRAP_ORG_SLUG={organization.slug}")
        self.stdout.write(f"BOOTSTRAP_ROLE={role}")
        self.stdout.write(f"BOOTSTRAP_USER_CREATED={user_created}")
        self.stdout.write(f"BOOTSTRAP_PROFILE_CREATED={profile_created}")
        self.stdout.write(f"BOOTSTRAP_MEMBERSHIP_CREATED={membership_created}")

    @staticmethod
    def _resolve_password(*, no_input: bool) -> str:
        from getpass import getpass

        password = os.environ.get(PASSWORD_ENV_VAR) or ""
        if password:
            return password
        if no_input:
            raise CommandError(
                f"--no-input was passed and {PASSWORD_ENV_VAR} is not set; refusing."
            )
        # ``getpass`` reads from the controlling terminal; in a non-interactive
        # shell it falls back to stdin and would silently accept an empty string.
        first = getpass("Password: ")
        if not first:
            raise CommandError(
                f"no password supplied; set {PASSWORD_ENV_VAR} for a scripted run."
            )
        second = getpass("Password (again): ")
        if first != second:
            raise CommandError("passwords did not match; nothing was written.")
        return first

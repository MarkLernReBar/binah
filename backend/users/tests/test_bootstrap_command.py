"""The local workspace bootstrap: one command, one leg per write, no re-pointing."""

import os
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import authenticate, get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from users.management.commands.bootstrap_workspace import PASSWORD_ENV_VAR
from users.models import Membership, Organization, UserProfile
from users.tests.factories import make_member, make_organization

PASSWORD = "bootstrap-password"


def _run(**options) -> str:
    out = StringIO()
    options.setdefault("stdout", out)
    options.setdefault("no_input", True)
    call_command("bootstrap_workspace", **options)
    return out.getvalue()


class BootstrapWorkspaceTests(TestCase):
    def _bootstrap(self, **overrides):
        options = {
            "org_name": "Acme",
            "org_slug": "acme",
            "email": "admin@acme.test",
            "role": "admin",
            "first_name": "Ada",
            "last_name": "Lovelace",
        }
        options.update(overrides)
        with patch.dict(os.environ, {PASSWORD_ENV_VAR: PASSWORD}):
            return _run(**options)

    def test_creates_organization_account_profile_and_membership(self):
        output = self._bootstrap()

        organization = Organization.objects.get(slug="acme")
        user = get_user_model().objects.get(email="admin@acme.test")
        profile = UserProfile.all_objects.get(user=user)
        membership = Membership.all_objects.get(organization=organization, user=user)

        self.assertEqual(organization.name, "Acme")
        self.assertEqual(profile.organization_id, organization.id)
        self.assertEqual(membership.organization_id, organization.id)
        # The mirror and the authority are written TOGETHER: a command that wrote
        # one and not the other would recreate the split-brain the role authority
        # work removed.
        self.assertEqual(profile.role, "admin")
        self.assertEqual(membership.role, "admin")
        self.assertEqual(user.first_name, "Ada")
        self.assertTrue(user.has_usable_password())

        self.assertIn("BOOTSTRAP_EMAIL=admin@acme.test", output)
        self.assertIn(f"BOOTSTRAP_ORG_ID={organization.id}", output)
        self.assertIn("BOOTSTRAP_ROLE=admin", output)
        self.assertIn("BOOTSTRAP_USER_CREATED=True", output)
        self.assertIn("BOOTSTRAP_PROFILE_CREATED=True", output)
        self.assertIn("BOOTSTRAP_MEMBERSHIP_CREATED=True", output)
        # The password is never echoed: it came from the operator.
        self.assertNotIn(PASSWORD, output)

    def test_the_bootstrapped_account_can_sign_in(self):
        from django.test import Client

        self._bootstrap()
        response = Client().post(
            "/api/v1/auth/login/",
            {"email": "admin@acme.test", "password": PASSWORD},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["user"]["role"], "admin")

    def test_reuses_an_existing_organization_by_slug(self):
        existing = make_organization(name="Acme", slug="acme")
        output = self._bootstrap(org_name="Acme Renamed")
        self.assertEqual(Organization.objects.filter(slug="acme").count(), 1)
        # An existing tenant keeps its name: a bootstrap that renamed a live
        # workspace on a typo would be a silent product change, so the command
        # warns instead.
        self.assertEqual(Organization.objects.get(slug="acme").name, "Acme")
        self.assertIn("keeping the existing name", output)
        # The row identity is preserved: re-running never mints a second tenant.
        self.assertTrue(Organization.objects.filter(pk=existing.pk).exists())

    def test_refuses_an_account_that_already_has_a_password(self):
        self._bootstrap()
        with self.assertRaises(CommandError) as raised:
            self._bootstrap()
        self.assertIn("--reset-password", str(raised.exception))

    def test_reset_password_rotates_without_duplicating_rows(self):
        self._bootstrap()
        with patch.dict(os.environ, {PASSWORD_ENV_VAR: "rotated-password"}):
            _run(
                org_name="Acme",
                org_slug="acme",
                email="admin@acme.test",
                role="admin",
                reset_password=True,
            )

        user = get_user_model().objects.get(email="admin@acme.test")
        self.assertTrue(user.check_password("rotated-password"))
        self.assertEqual(UserProfile.all_objects.filter(user=user).count(), 1)
        self.assertEqual(Membership.all_objects.filter(user=user).count(), 1)

    def test_refuses_to_move_an_existing_person_across_tenants(self):
        foreign_org, user, profile, _membership = make_member(
            email="admin@acme.test", password=PASSWORD
        )
        with self.assertRaises(CommandError) as raised:
            self._bootstrap()
        self.assertIn("move the person across tenants", str(raised.exception))
        profile.refresh_from_db()
        self.assertEqual(profile.organization_id, foreign_org.id)

    def test_refuses_an_off_vocabulary_role(self):
        with patch.dict(os.environ, {PASSWORD_ENV_VAR: PASSWORD}):
            with self.assertRaises(CommandError):
                _run(
                    org_name="Acme",
                    org_slug="acme",
                    email="admin@acme.test",
                    role="emperor",
                )
        self.assertFalse(Organization.objects.filter(slug="acme").exists())

    def test_refuses_without_a_password_in_a_scripted_run(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(PASSWORD_ENV_VAR, None)
            with self.assertRaises(CommandError) as raised:
                _run(
                    org_name="Acme",
                    org_slug="acme",
                    email="admin@acme.test",
                    role="user",
                )
        self.assertIn(PASSWORD_ENV_VAR, str(raised.exception))
        self.assertFalse(Organization.objects.filter(slug="acme").exists())

    def test_refuses_a_non_email_address(self):
        with patch.dict(os.environ, {PASSWORD_ENV_VAR: PASSWORD}):
            with self.assertRaises(CommandError):
                _run(org_name="Acme", org_slug="acme", email="not-an-email", role="user")

    def test_the_password_is_hashed_not_stored(self):
        self._bootstrap()
        user = get_user_model().objects.get(email="admin@acme.test")
        self.assertNotEqual(user.password, PASSWORD)
        self.assertTrue(user.password.startswith("md5$") or user.password.startswith("pbkdf2_"))
        self.assertEqual(authenticate(username="admin@acme.test", password=PASSWORD).pk, user.pk)

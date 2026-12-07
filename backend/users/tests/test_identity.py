"""Identity, session authentication, and cross-organization denial.

These are the arms that must hold before anything else can be trusted: a login
that mints a claim it can honour, a claim that cannot name a tenant the account
does not belong to, and a directory that never answers with another tenant's
rows.
"""

from unittest import skipUnless

from django.db import connection
from django.test import Client, TestCase, override_settings

from users.access_roles import (
    TENANT_ADMIN_ROLES,
    normalize_platform_role,
    resolve_actor_platform_role,
)
from users.permissions import IsOrganizationAdmin, IsSameOrganization
from users.tests.factories import make_member, make_membership, make_organization, make_profile, make_user

IS_POSTGRES = connection.vendor == "postgresql"

LOGIN_URL = "/api/v1/auth/login/"
LOGOUT_URL = "/api/v1/auth/logout/"
SESSION_URL = "/api/v1/auth/session/"
PROFILES_URL = "/api/v1/auth/profiles/"
CONTRACT_URL = "/api/v1/auth/__contract/"

PASSWORD = "correct-horse-battery"


def _stub_request(*, user, organization, method="GET"):
    """The minimum a permission class reads. A class body cannot close over
    enclosing function locals, so a plain attribute-carrying object is used."""

    class _Request:
        pass

    request = _Request()
    request.method = method
    request.user = user
    request.organization = organization
    return request


class LoginTests(TestCase):
    def setUp(self):
        self.client = Client()

    def _login(self, email, password=PASSWORD, **extra):
        return self.client.post(
            LOGIN_URL,
            {"email": email, "password": password, **extra},
            content_type="application/json",
        )

    def test_login_mints_session_and_returns_resolved_identity(self):
        organization, user, profile, membership = make_member(
            email="ada@example.test", role="admin"
        )

        response = self._login("ada@example.test")

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["authenticated"])
        self.assertEqual(body["user"]["email"], "ada@example.test")
        self.assertEqual(body["user"]["role"], "admin")
        self.assertEqual(body["user"]["organizationId"], str(organization.id))
        # The session claim the tenant middleware will verify on the next request.
        self.assertEqual(self.client.session["org_id"], str(organization.id))
        self.assertEqual(list(self.client.session["amr"]), ["pwd"])
        self.assertIn("sessionid", response.cookies)

    def test_login_is_case_insensitive_on_email(self):
        make_member(email="ada@example.test")
        self.assertEqual(self._login("ADA@Example.TEST").status_code, 200)

    def test_wrong_password_is_401_with_one_message(self):
        make_member(email="ada@example.test")
        unknown = self._login("nobody@example.test")
        wrong = self._login("ada@example.test", password="nope")
        self.assertEqual(unknown.status_code, 401)
        self.assertEqual(wrong.status_code, 401)
        # Identical body: "no such account" and "wrong password" are the same
        # answer, so the endpoint is not an account-existence oracle.
        self.assertEqual(unknown.json(), wrong.json())

    def test_duplicate_email_authenticates_the_matching_account(self):
        # Django enforces unique usernames, not unique emails, so two accounts on
        # the same address carry different usernames. Picking the first row by
        # email would either authenticate the wrong account or refuse a correct
        # credential.
        org_a = make_organization(name="Org A")
        user_a = make_user(email="dup@example.test", username="dup-a", password="password-a")
        make_profile(organization=org_a, user=user_a)
        make_membership(organization=org_a, user=user_a)

        org_b = make_organization(name="Org B")
        user_b = make_user(email="dup@example.test", username="dup-b", password="password-b")
        make_profile(organization=org_b, user=user_b)
        make_membership(organization=org_b, user=user_b)

        response = self._login("dup@example.test", password="password-b")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["user"]["organizationId"], str(org_b.id))

    def test_payload_cannot_name_a_tenant_or_a_role(self):
        organization, user, profile, membership = make_member(email="ada@example.test", role="user")
        foreign = make_organization(name="Foreign")

        response = self._login(
            "ada@example.test",
            role="superadmin",
            organizationId=str(foreign.id),
        )

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()["user"]
        # Neither extra field was read: the role came from the membership
        # authority and the organization from the account's own profile.
        self.assertEqual(body["role"], "user")
        self.assertEqual(body["organizationId"], str(organization.id))
        self.assertEqual(self.client.session["org_id"], str(organization.id))

    def test_login_refused_without_a_profile(self):
        make_user(email="ghost@example.test", password=PASSWORD)
        response = self._login("ghost@example.test")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "User profile not configured")

    def test_login_refused_for_a_deactivated_profile(self):
        make_member(email="ada@example.test", profile_kwargs={"is_active": False})
        response = self._login("ada@example.test")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "Account is deactivated")

    def test_login_refused_when_the_membership_is_revoked(self):
        organization, user, profile, membership = make_member(email="ada@example.test")
        membership.is_active = False
        membership.save(update_fields=["is_active"])

        response = self._login("ada@example.test")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()["error"], "Account is not a member of this organization"
        )
        self.assertNotIn("org_id", self.client.session)

    def test_login_refused_when_the_workspace_is_inactive(self):
        organization, user, profile, membership = make_member(email="ada@example.test")
        organization.is_active = False
        organization.save(update_fields=["is_active"])

        response = self._login("ada@example.test")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "Workspace is not accepting requests")

    def test_malformed_payload_is_400_not_500(self):
        response = self.client.post(
            LOGIN_URL, {"email": "not-an-email"}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)


class SessionStatusTests(TestCase):
    def test_anonymous_visit_is_200_and_false(self):
        response = Client().get(SESSION_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"authenticated": False})

    def test_signed_in_call_is_200_and_true(self):
        make_member(email="ada@example.test")
        client = Client()
        client.post(
            LOGIN_URL,
            {"email": "ada@example.test", "password": PASSWORD},
            content_type="application/json",
        )
        response = client.get(SESSION_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"authenticated": True})

    def test_logout_flushes_the_session_and_is_idempotent(self):
        make_member(email="ada@example.test")
        client = Client()
        client.post(
            LOGIN_URL,
            {"email": "ada@example.test", "password": PASSWORD},
            content_type="application/json",
        )
        first = client.post(LOGOUT_URL)
        second = client.post(LOGOUT_URL)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(client.get(SESSION_URL).json(), {"authenticated": False})


class PostAuthRequestContractTests(TestCase):
    """What the middleware actually attached, asserted rather than inferred."""

    def _signed_in(self, **member_kwargs):
        organization, user, profile, membership = make_member(
            email="ada@example.test", **member_kwargs
        )
        client = Client()
        response = client.post(
            LOGIN_URL,
            {"email": "ada@example.test", "password": PASSWORD},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        return client, organization, user, profile, membership

    def test_contract_on_the_session_arm(self):
        client, organization, user, profile, membership = self._signed_in(role="admin")

        body = client.get(CONTRACT_URL).json()

        self.assertEqual(body["user_id"], user.pk)
        self.assertEqual(body["organization_id"], str(organization.id))
        self.assertEqual(body["membership_id"], str(membership.id))
        self.assertEqual(body["membership_role"], "admin")
        self.assertEqual(body["principal_org_id"], str(organization.id))
        self.assertEqual(body["principal_amr"], ["pwd"])
        self.assertEqual(body["ambient_org_id"], str(organization.id))
        self.assertTrue(body["ambient_org_is_object"])

    def test_contract_on_the_profile_arm(self):
        organization, user, profile, membership = make_member(email="ada@example.test")
        client = Client()
        # ``force_login`` sets the auth linkage and NO organization claim, which
        # is exactly the non-session path a service or a test client takes.
        client.force_login(user)

        body = client.get(CONTRACT_URL).json()

        self.assertEqual(body["organization_id"], str(organization.id))
        self.assertEqual(body["membership_id"], str(membership.id))
        # No session principal: there was no claim to wrap.
        self.assertIsNone(body["principal_org_id"])
        self.assertEqual(body["ambient_org_id"], str(organization.id))

    def test_unauthenticated_request_is_refused(self):
        response = Client().get(PROFILES_URL)
        self.assertIn(response.status_code, (401, 403))


class PinFailClosedTests(TestCase):
    """A session claim cannot outlive the account, the profile, or the membership."""

    def setUp(self):
        self.organization, self.user, self.profile, self.membership = make_member(
            email="ada@example.test"
        )
        self.client = Client()
        self.client.post(
            LOGIN_URL,
            {"email": "ada@example.test", "password": PASSWORD},
            content_type="application/json",
        )

    def _assert_refused(self, reason):
        response = self.client.get(PROFILES_URL)
        self.assertEqual(response.status_code, 401, response.content)
        body = response.json()
        self.assertEqual(body["code"], "tenant_pin_failed")
        self.assertEqual(body["reason"], reason)
        # The session is flushed, so the caller is told to sign in again rather
        # than being left in a loop with a cookie the server keeps refusing.
        self.assertNotIn("org_id", self.client.session)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_claim_for_another_organization_is_refused(self):
        foreign = make_organization(name="Foreign")
        session = self.client.session
        session["org_id"] = str(foreign.id)
        session.save()
        self._assert_refused("org_mismatch")

    def test_claim_naming_a_missing_organization_is_refused(self):
        session = self.client.session
        session["org_id"] = "00000000-0000-0000-0000-000000000000"
        session.save()
        self._assert_refused("unknown_organization")

    def test_inactive_workspace_is_refused(self):
        self.organization.is_active = False
        self.organization.save(update_fields=["is_active"])
        self._assert_refused("non_routable")

    def test_deactivated_user_is_refused(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self._assert_refused("unauthenticated_session")

    def test_deactivated_profile_is_refused(self):
        self.profile.is_active = False
        self.profile.save(update_fields=["is_active"])
        self._assert_refused("unauthenticated_session")

    def test_revoked_membership_is_refused(self):
        self.membership.is_active = False
        self.membership.save(update_fields=["is_active"])
        self._assert_refused("membership_revoked")


class DirectoryIsolationTests(TestCase):
    def setUp(self):
        self.organization, self.user, self.profile, self.membership = make_member(
            email="ada@example.test", role="admin"
        )
        self.foreign_org, self.foreign_user, self.foreign_profile, _ = make_member(
            email="grace@example.test"
        )
        self.client = Client()
        self.client.post(
            LOGIN_URL,
            {"email": "ada@example.test", "password": PASSWORD},
            content_type="application/json",
        )

    def test_list_returns_only_the_request_organization(self):
        response = self.client.get(PROFILES_URL)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        rows = body["results"] if isinstance(body, dict) else body
        ids = {row["id"] for row in rows}
        self.assertEqual(ids, {str(self.profile.id)})
        self.assertEqual(rows[0]["role"], "admin")

    def test_foreign_profile_is_404_not_403(self):
        response = self.client.get(f"{PROFILES_URL}{self.foreign_profile.id}/")
        self.assertEqual(response.status_code, 404)

    def test_foreign_organization_is_404(self):
        response = self.client.get(f"/api/v1/auth/organizations/{self.foreign_org.id}/")
        self.assertEqual(response.status_code, 404)

    def test_own_organization_is_readable(self):
        response = self.client.get(f"/api/v1/auth/organizations/{self.organization.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["slug"], self.organization.slug)

    def test_self_update_is_allowed(self):
        response = self.client.patch(
            f"{PROFILES_URL}{self.profile.id}/",
            {"phone": "+15550100"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.phone, "+15550100")

    def test_peer_update_is_refused(self):
        peer = make_profile(organization=self.organization, user=make_user())
        response = self.client.patch(
            f"{PROFILES_URL}{peer.id}/",
            {"phone": "+15550199"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()["detail"], "You can only modify your own profile.")

    def test_delete_is_not_routed_at_all(self):
        # The viewset does not expose destroy, and the permission class refuses
        # DELETE as a second guard. Either way, a profile is not deletable here.
        response = self.client.delete(f"{PROFILES_URL}{self.profile.id}/")
        self.assertEqual(response.status_code, 405)
        self.assertTrue(type(self.profile).all_objects.filter(pk=self.profile.pk).exists())


class ViewerIsReadOnlyTests(TestCase):
    def setUp(self):
        self.organization, self.user, self.profile, self.membership = make_member(
            email="ada@example.test", role="viewer"
        )
        self.client = Client()
        self.client.post(
            LOGIN_URL,
            {"email": "ada@example.test", "password": PASSWORD},
            content_type="application/json",
        )

    def test_viewer_can_read(self):
        self.assertEqual(self.client.get(PROFILES_URL).status_code, 200)

    def test_viewer_cannot_write_even_to_their_own_profile(self):
        response = self.client.patch(
            f"{PROFILES_URL}{self.profile.id}/",
            {"phone": "+15550100"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(
            response.json()["detail"],
            "A viewer has read-only access to this organization.",
        )
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.phone, "")


class AuthorityResolutionTests(TestCase):
    """Role comes from the membership, never from the mirror or ``is_superuser``."""

    def test_membership_beats_the_profile_mirror(self):
        organization, user, profile, membership = make_member(role="user")
        profile.role = "superadmin"
        profile.save(update_fields=["role"])

        self.assertEqual(
            resolve_actor_platform_role(actor=user, organization=organization), "user"
        )
        self.assertNotIn(
            normalize_platform_role("user"), TENANT_ADMIN_ROLES
        )

    def test_no_membership_resolves_no_role(self):
        organization, user, profile, membership = make_member(role="admin")
        membership.delete()

        self.assertIsNone(resolve_actor_platform_role(actor=user, organization=organization))

    def test_superuser_flag_confers_no_platform_role(self):
        organization, user, profile, membership = make_member(role="user")
        user.is_superuser = True
        user.save(update_fields=["is_superuser"])
        membership.delete()

        self.assertIsNone(resolve_actor_platform_role(actor=user, organization=organization))

    def test_inactive_membership_resolves_no_role(self):
        organization, user, profile, membership = make_member(role="admin")
        membership.is_active = False
        membership.save(update_fields=["is_active"])

        self.assertIsNone(resolve_actor_platform_role(actor=user, organization=organization))

    def test_mismatched_organization_denies(self):
        organization, user, profile, membership = make_member(role="admin")
        foreign = make_organization(name="Foreign")

        self.assertIsNone(resolve_actor_platform_role(actor=user, organization=foreign))

    def test_unsaved_organization_denies(self):
        organization, user, profile, membership = make_member(role="admin")
        from users.models import Organization

        self.assertIsNone(
            resolve_actor_platform_role(actor=user, organization=Organization(name="x"))
        )

    def test_object_level_same_organization_rule(self):
        organization, user, profile, membership = make_member(role="admin")
        foreign_org = make_organization(name="Foreign")
        foreign_profile = make_profile(
            organization=foreign_org, user=make_user(), role="admin"
        )

        request = _stub_request(user=user, organization=organization)

        permission = IsSameOrganization()
        self.assertTrue(permission.has_object_permission(request, None, profile))
        self.assertFalse(permission.has_object_permission(request, None, foreign_profile))

    def test_admin_permission_reads_the_bound_organization(self):
        organization, user, profile, membership = make_member(role="admin")
        foreign_org = make_organization(name="Foreign")

        permission = IsOrganizationAdmin()
        self.assertTrue(
            permission.has_permission(
                _stub_request(user=user, organization=organization, method="POST"), None
            )
        )
        self.assertFalse(
            permission.has_permission(
                _stub_request(user=user, organization=foreign_org, method="POST"), None
            )
        )


class MembershipConstraintTests(TestCase):
    def test_one_membership_per_user_per_organization(self):
        from django.db import IntegrityError, transaction

        organization, user, profile, membership = make_member()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                make_membership(organization=organization, user=user, role="admin")

    def test_role_vocabulary_is_enforced_by_the_database(self):
        from django.db import IntegrityError, transaction

        organization, user, profile, membership = make_member()
        other = make_user()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                make_membership(organization=organization, user=other, role="emperor")


@skipUnless(IS_POSTGRES, "the request-level bind is a PostgreSQL primitive")
class RlsBoundRequestTests(TestCase):
    """The middleware binds ``app.org_id`` for the VIEW, not merely for its own reads.

    Gated on the vendor because the GUC write is PostgreSQL-only; the flag itself
    is turned on per class so the arm under test is the one with RLS enabled.
    """

    def setUp(self):
        self.organization, self.user, self.profile, self.membership = make_member(
            email="ada@example.test"
        )
        self.client = Client()
        response = self.client.post(
            LOGIN_URL,
            {"email": "ada@example.test", "password": PASSWORD},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    @override_settings(TENANT_RLS_ENABLED=True)
    def test_the_view_sees_the_bound_organization(self):
        body = self.client.get(CONTRACT_URL).json()
        self.assertEqual(body["live_bind"], str(self.organization.id))
        self.assertEqual(body["ambient_org_id"], str(self.organization.id))
        # Cleanup happened on the way out, so a later reader on this connection
        # cannot inherit the bind.
        from tenancy.rls import organization_bind_value
        from django.db import connections

        self.assertIsNone(organization_bind_value(connections["default"]))

    @override_settings(TENANT_RLS_ENABLED=True)
    def test_a_failing_view_does_not_commit(self):
        from users.models import Membership

        before = Membership.all_objects.filter(organization=self.organization).count()
        client = Client(raise_request_exception=False)
        client.post(
            LOGIN_URL,
            {"email": "ada@example.test", "password": PASSWORD},
            content_type="application/json",
        )

        response = client.post("/api/v1/auth/__boom/")

        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            Membership.all_objects.filter(organization=self.organization).count(), before
        )

"""The service boundary Command Center reads identity through.

Two things are being proven, and they are different questions:

* the AUTHORITY rule -- an active ``Membership`` row answers and nothing else
  does, so a revoked row, an inactive profile and a Django superuser flag all
  deny;
* the PROJECTION -- what a capability receives, and that the member directory
  never leaks a peer organization's rows.
"""

from __future__ import annotations

import uuid

from django.contrib.auth.models import AnonymousUser
from django.test import TestCase

from users.command_center_service import (
    ActiveMembershipSummary,
    LinkedMembershipAuthority,
    compact_organization,
    find_active_membership_summary,
    find_command_center_organization_by_id,
    find_command_center_organization_by_slug,
    find_command_center_user_by_id,
    get_command_center_organization_by_id,
    get_command_center_organization_by_slug,
    list_active_membership_summaries,
    list_active_organization_refs,
    list_operator_organization_refs,
    organization_ref_id,
    resolve_active_membership_admin_authority,
    resolve_active_membership_authority,
    resolve_linked_membership_authority,
)
from users.models import Organization
from users.tests.factories import (
    make_member,
    make_membership,
    make_organization,
    make_profile,
    make_user,
)


class AuthorityTests(TestCase):
    def test_an_active_membership_answers(self):
        organization, user, _profile, membership = make_member(role="admin")
        authority = resolve_active_membership_authority(
            organization=organization, actor=user
        )
        self.assertIsInstance(authority, LinkedMembershipAuthority)
        self.assertEqual(authority.membership_id, membership.id)
        self.assertEqual(authority.organization_id, organization.id)
        self.assertEqual(authority.user_id, str(user.pk))
        self.assertEqual(authority.role, "admin")

    def test_a_revoked_membership_denies(self):
        organization, user, _profile, membership = make_member()
        membership.is_active = False
        membership.save(update_fields=["is_active"])
        self.assertIsNone(
            resolve_active_membership_authority(organization=organization, actor=user)
        )

    def test_a_membership_in_another_organization_denies(self):
        _org_a, user, _profile, _membership = make_member()
        other = make_organization()
        self.assertIsNone(resolve_active_membership_authority(organization=other, actor=user))

    def test_an_actor_with_no_membership_denies_even_with_a_profile_role(self):
        organization = make_organization()
        user = make_user()
        # The profile mirror says admin; the mirror is not an authority.
        make_profile(organization=organization, user=user, role="admin")
        self.assertIsNone(
            resolve_active_membership_authority(organization=organization, actor=user)
        )

    def test_a_superuser_flag_confers_no_platform_role(self):
        organization, user, _profile, _membership = make_member()
        user.is_superuser = True
        user.save(update_fields=["is_superuser"])
        # A superuser who IS a member keeps that membership's role ...
        self.assertIsNotNone(
            resolve_active_membership_authority(organization=organization, actor=user)
        )
        # ... but a superuser with no membership still resolves nothing.
        outsider = make_user(is_superuser=True)
        self.assertIsNone(
            resolve_active_membership_authority(organization=organization, actor=outsider)
        )

    def test_an_anonymous_actor_denies(self):
        organization = make_organization()
        self.assertIsNone(
            resolve_active_membership_authority(
                organization=organization, actor=AnonymousUser()
            )
        )

    def test_an_inactive_django_user_denies(self):
        organization, user, _profile, _membership = make_member()
        user.is_active = False
        user.save(update_fields=["is_active"])
        self.assertIsNone(
            resolve_active_membership_authority(organization=organization, actor=user)
        )

    def test_a_deactivated_profile_does_not_change_membership_authority(self):
        # THE SPLIT, STATED SO IT IS NOT A SURPRISE: this boundary answers about
        # the MEMBERSHIP. A deactivated profile is refused by
        # ``tenancy.middleware`` (which flushes the session and binds nothing) and
        # by the permission classes, which read the profile before any role. If
        # this boundary also denied on the profile, a worker path with no request
        # -- and therefore no profile read -- would silently lose the authority
        # the membership grants.
        organization, user, profile, _membership = make_member()
        profile.is_active = False
        profile.save(update_fields=["is_active"])
        self.assertIsNotNone(
            resolve_active_membership_authority(organization=organization, actor=user)
        )

    def test_an_inactive_organization_still_resolves_membership_authority(self):
        # The organization's own state is the middleware's and the permission
        # classes' gate. This boundary answers about the MEMBERSHIP, and
        # conflating the two would make a suspended workspace look like a revoked
        # account.
        organization, user, _profile, _membership = make_member()
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        self.assertIsNotNone(
            resolve_active_membership_authority(organization=organization, actor=user)
        )

    def test_admin_authority_is_a_narrowing_of_member_authority(self):
        organization, admin, _profile, _membership = make_member(role="admin")
        self.assertIsNotNone(
            resolve_active_membership_admin_authority(organization=organization, actor=admin)
        )
        _org, member, _p, _m = make_member(role="user")
        self.assertIsNone(
            resolve_active_membership_admin_authority(organization=_org, actor=member)
        )

    def test_a_superadmin_holds_admin_authority(self):
        organization, user, _profile, _membership = make_member(role="superadmin")
        self.assertIsNotNone(
            resolve_active_membership_admin_authority(organization=organization, actor=user)
        )

    def test_a_viewer_holds_no_admin_authority(self):
        organization, user, _profile, _membership = make_member(role="viewer")
        self.assertIsNone(
            resolve_active_membership_admin_authority(organization=organization, actor=user)
        )

    def test_the_trusted_principal_arm_reads_the_same_membership(self):
        organization, user, _profile, membership = make_member(role="admin")
        authority = resolve_linked_membership_authority(
            organization=organization, actor=user
        )
        self.assertEqual(authority.membership_id, membership.id)
        self.assertEqual(authority.role, "admin")

    def test_the_trusted_principal_arm_still_denies_a_revoked_membership(self):
        organization, user, _profile, membership = make_member()
        membership.is_active = False
        membership.save(update_fields=["is_active"])
        self.assertIsNone(
            resolve_linked_membership_authority(organization=organization, actor=user)
        )


class OrganizationReadTests(TestCase):
    def test_lookups_answer_by_id_and_slug(self):
        organization = make_organization(slug="read-me")
        self.assertEqual(get_command_center_organization_by_slug("read-me"), organization)
        self.assertEqual(get_command_center_organization_by_id(str(organization.id)), organization)
        self.assertEqual(
            find_command_center_organization_by_id(str(organization.id)), organization
        )
        self.assertEqual(
            find_command_center_organization_by_slug("read-me"), organization
        )

    def test_a_missing_or_malformed_id_answers_none(self):
        for value in ("", None, "not-a-uuid", "00000000-0000-0000-0000-000000000000"):
            self.assertIsNone(find_command_center_organization_by_id(value))

    def test_a_missing_organization_raises_through_the_get_form(self):
        with self.assertRaises(Organization.DoesNotExist):
            get_command_center_organization_by_id(str(uuid.uuid4()))

    def test_a_user_lookup_answers_by_id_and_none_for_junk(self):
        user = make_user()
        self.assertEqual(find_command_center_user_by_id(user.pk), user)
        self.assertEqual(find_command_center_user_by_id(str(user.pk)), user)
        self.assertIsNone(find_command_center_user_by_id(""))
        self.assertIsNone(find_command_center_user_by_id("not-a-pk"))

    def test_the_compact_reference_carries_no_lifecycle_claim(self):
        organization = make_organization(name="Ref Org", slug="ref-org")
        ref = compact_organization(organization)
        self.assertEqual(ref["id"], str(organization.id))
        self.assertEqual(ref["slug"], "ref-org")
        self.assertEqual(ref["name"], "Ref Org")
        self.assertIs(ref["is_active"], True)
        self.assertNotIn("lifecycle_state", ref)
        self.assertEqual(organization_ref_id(ref), str(organization.id))

    def test_the_active_sweep_names_only_active_organizations(self):
        active = make_organization(slug="active-one")
        suspended = make_organization(slug="suspended-one", is_active=False)
        ids = {ref["id"] for ref in list_active_organization_refs()}
        self.assertIn(str(active.id), ids)
        self.assertNotIn(str(suspended.id), ids)

    def test_the_operator_sweep_includes_suspended_organizations(self):
        suspended = make_organization(slug="operator-sees-me", is_active=False)
        ids = {ref["id"] for ref in list_operator_organization_refs()}
        self.assertIn(str(suspended.id), ids)


class DirectoryTests(TestCase):
    def test_the_directory_projects_one_active_member(self):
        organization, user, _profile, membership = make_member(role="admin")
        summaries = list_active_membership_summaries(organization=organization)
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]
        self.assertIsInstance(summary, ActiveMembershipSummary)
        self.assertEqual(summary.membership_id, membership.id)
        self.assertEqual(summary.user_id, str(user.pk))
        self.assertEqual(summary.role, "admin")
        self.assertTrue(summary.display_name)
        self.assertEqual(summary.role_label, "Admin")

    def test_the_directory_never_names_another_organization(self):
        mine, _user, _profile, _membership = make_member()
        other, _u, _p, _m = make_member()
        summaries = list_active_membership_summaries(organization=mine)
        self.assertEqual(
            {summary.organization_id for summary in summaries}, {mine.id}
        )
        self.assertNotIn(other.id, {summary.organization_id for summary in summaries})

    def test_a_revoked_member_is_absent_from_the_directory(self):
        organization, _user, _profile, membership = make_member()
        membership.is_active = False
        membership.save(update_fields=["is_active"])
        self.assertEqual(list_active_membership_summaries(organization=organization), [])

    def test_search_narrows_by_name_or_email(self):
        organization = make_organization()
        ada = make_user(email="ada@example.test", first_name="Ada")
        make_membership(organization=organization, user=ada)
        grace = make_user(email="grace@example.test", first_name="Grace")
        make_membership(organization=organization, user=grace)
        self.assertEqual(
            [s.email for s in list_active_membership_summaries(organization=organization, search="ada")],
            ["ada@example.test"],
        )

    def test_one_membership_is_readable_by_id_and_junk_answers_none(self):
        organization, _user, _profile, membership = make_member()
        summary = find_active_membership_summary(
            organization=organization, membership_id=membership.id
        )
        self.assertEqual(summary.membership_id, membership.id)
        self.assertIsNone(
            find_active_membership_summary(organization=organization, membership_id="junk")
        )

    def test_a_membership_from_another_organization_is_not_readable(self):
        # Ask organization A for organization B's membership id. The predicate and
        # the bind both name A, so B's row is not reachable from A.
        mine, _mine_user, _mine_profile, _mine_membership = make_member()
        _other, _other_user, _other_profile, other_membership = make_member()
        self.assertIsNone(
            find_active_membership_summary(
                organization=mine, membership_id=other_membership.id
            )
        )

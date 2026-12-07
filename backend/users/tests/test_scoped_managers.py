"""The in-process scoping instrument, proven independently of RLS.

RLS only applies to a bound connection whose role is not the table owner. The
scoped manager applies always, in-process, on every connection. Two instruments,
different blind spots -- so each is proven on its own terms.
"""

from django.test import TestCase, override_settings

from tenancy.context import clear_current_organization, organization_scope
from users.models import Membership, UserProfile
from users.tests.factories import make_member, make_organization


@override_settings(TENANT_SCOPED_MANAGERS_ENABLED=True)
class ScopedManagerTests(TestCase):
    def setUp(self):
        clear_current_organization()
        self.org_a, self.user_a, self.profile_a, self.membership_a = make_member()
        self.org_b, self.user_b, self.profile_b, self.membership_b = make_member()

    def tearDown(self):
        clear_current_organization()

    def test_no_ambient_organization_yields_nothing(self):
        self.assertEqual(UserProfile.objects.count(), 0)
        self.assertEqual(Membership.objects.count(), 0)

    def test_ambient_organization_narrows_to_its_rows(self):
        with organization_scope(self.org_a):
            self.assertEqual([row.pk for row in UserProfile.objects.all()], [self.profile_a.pk])
            self.assertEqual(
                [row.pk for row in Membership.objects.all()], [self.membership_a.pk]
            )

    def test_switching_ambient_organization_switches_the_rows(self):
        with organization_scope(self.org_a):
            self.assertEqual(
                list(UserProfile.objects.values_list("pk", flat=True)), [self.profile_a.pk]
            )
        with organization_scope(self.org_b):
            self.assertEqual(
                list(UserProfile.objects.values_list("pk", flat=True)), [self.profile_b.pk]
            )

    def test_all_objects_is_never_scoped(self):
        self.assertEqual(UserProfile.all_objects.count(), 2)
        self.assertEqual(Membership.all_objects.count(), 2)
        with organization_scope(self.org_a):
            self.assertEqual(UserProfile.all_objects.count(), 2)

    def test_reverse_descriptors_stay_unscoped(self):
        # THE MIDDLEWARE DEPENDS ON THIS. It reads ``user.profile`` with no
        # organization bound yet; a scoped base manager would raise
        # DoesNotExist on the first read of every request.
        self.assertIs(UserProfile._meta.default_manager, UserProfile.all_objects)
        self.assertIsNone(
            UserProfile.objects.filter(pk=self.profile_a.pk).values_list("pk", flat=True).first()
        )
        self.assertEqual(self.user_a.profile.pk, self.profile_a.pk)
        self.assertEqual(
            sorted(self.org_a.members.values_list("pk", flat=True)), [self.profile_a.pk]
        )
        self.assertEqual(
            sorted(self.org_a.memberships.values_list("pk", flat=True)),
            [self.membership_a.pk],
        )

    def test_for_current_organization_helper(self):
        self.assertEqual(UserProfile.objects.for_current_organization().count(), 0)
        with organization_scope(self.org_a):
            self.assertEqual(
                UserProfile.objects.for_current_organization().count(), 1
            )

    def test_unscoped_helper_returns_the_injected_manager(self):
        from users.access_roles import unscoped

        self.assertIs(unscoped(UserProfile), UserProfile.all_objects)

    @override_settings(TENANT_SCOPED_MANAGERS_ENABLED=False)
    def test_flag_off_leaves_the_default_manager_unfiltered(self):
        self.assertEqual(UserProfile.objects.count(), 2)


class ScopedManagerRegistrationTests(TestCase):
    def test_org_bearing_models_are_registered(self):
        self.assertTrue(hasattr(UserProfile, "all_objects"))
        self.assertTrue(hasattr(Membership, "all_objects"))

    def test_organization_itself_is_not_scoped(self):
        # ``Organization`` carries no organization FK, so a scoped manager on it
        # would be meaningless -- and would break the middleware's very first
        # lookup, which loads the organization row.
        self.assertFalse(hasattr(make_organization(name="Probe"), "all_objects"))

    def test_registration_is_idempotent(self):
        from tenancy.scoping import register_organization_scoped_managers

        self.assertEqual(register_organization_scoped_managers(), 0)

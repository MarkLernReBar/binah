"""``TenantScopedCommand``: the tenant is named, bound, or the command refuses.

The arms below are the four outcomes an operator can actually reach: a named
organization, a named slug, both (refused), neither (refused), and an opt-out
command that is legitimately organization-wide.
"""

from __future__ import annotations

import io

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from tenancy.context import get_current_organization_id
from tenancy.management.tenant_command import TenantScopedCommand
from users.tests.factories import make_organization


class _Recorder(TenantScopedCommand):
    help = "test-only"

    def handle_tenant(self, *args, tenant_db_alias=None, **options):
        from tenancy.context import get_current_organization

        organization = get_current_organization()
        self.stdout.write(
            f"alias={tenant_db_alias} org={getattr(organization, 'slug', None)}"
        )
        return None


class _OptedOut(TenantScopedCommand):
    help = "test-only"
    requires_tenant = False

    def handle_tenant(self, *args, tenant_db_alias=None, **options):
        self.stdout.write(f"alias={tenant_db_alias} org={get_current_organization_id()}")
        return None


def _run(command_class, **options):
    command = command_class()
    command.stdout = io.StringIO()
    command.stderr = io.StringIO()
    command.handle(**options)
    return command.stdout.getvalue()


class TenantScopedCommandTests(TestCase):
    def test_the_base_defines_org_id_and_not_org_slug(self):
        # The commands that subclass this define --org-slug themselves; a second
        # definition here is a duplicate argparse option string.
        import argparse

        parser = argparse.ArgumentParser()
        _Recorder().add_arguments(parser)
        option_strings = {opt for action in parser._actions for opt in action.option_strings}
        self.assertIn("--org-id", option_strings)
        self.assertNotIn("--org-slug", option_strings)

    def test_no_tenant_named_is_refused(self):
        with self.assertRaises(CommandError) as caught:
            _run(_Recorder, tenant_org_id=None)
        self.assertIn("--org-id", str(caught.exception))

    def test_both_selectors_is_refused(self):
        organization = make_organization()
        with self.assertRaises(CommandError) as caught:
            _run(_Recorder, tenant_org_id=str(organization.id), org_slug=organization.slug)
        self.assertIn("not both", str(caught.exception))

    def test_an_unknown_organization_is_refused(self):
        with self.assertRaises(CommandError) as caught:
            _run(_Recorder, tenant_org_id="00000000-0000-0000-0000-000000000000")
        self.assertIn("no organization found", str(caught.exception))

    def test_a_named_organization_is_bound_for_the_whole_call(self):
        organization = make_organization(slug="bound-org")
        output = _run(_Recorder, tenant_org_id=str(organization.id))
        self.assertIn("alias=default", output)
        self.assertIn("org=bound-org", output)
        # The ambient organization is restored, not left behind.
        self.assertIsNone(get_current_organization_id())

    def test_a_named_slug_resolves_and_binds(self):
        organization = make_organization(slug="slug-org")
        output = _run(_Recorder, org_slug="slug-org")
        self.assertIn("org=slug-org", output)
        self.assertEqual(organization.slug, "slug-org")

    def test_an_opted_out_command_runs_unbound(self):
        # Nothing is bound, so the alias handed to the command is ``None`` rather
        # than a default that would look like a decision the command did not make.
        output = _run(_OptedOut, tenant_org_id=None)
        self.assertIn("alias=None", output)
        self.assertIn("org=None", output)

    def test_a_subclass_without_handle_tenant_is_refused_loudly(self):
        class _Unimplemented(TenantScopedCommand):
            help = "test-only"

        with self.assertRaises(NotImplementedError):
            _Unimplemented().handle_tenant()


class CommandRegistrationTests(TestCase):
    def test_a_real_knowledge_command_refuses_without_a_tenant(self):
        # The shipped commands subclass this base; prove the refusal reaches an
        # operator as a CommandError and not as a traceback. Guarded because the
        # identity suite also runs against a settings module that mounts only
        # ``core``/``tenancy``/``users``.
        from django.apps import apps

        if not apps.is_installed("organization_knowledge"):
            self.skipTest("organization_knowledge is not installed in this settings module")
        with self.assertRaises(CommandError):
            call_command("brain_hold_report", stdout=io.StringIO(), stderr=io.StringIO())

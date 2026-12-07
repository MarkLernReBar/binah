"""Model resolution: the organization's own model, or a typed refusal."""

from __future__ import annotations

import uuid

from django.test import TestCase

from binah_providers.contracts import ProviderConfigError
from binah_providers.model_resolution import (
    organization_id_of,
    provider_enabled,
    provider_status,
    require_provider_config,
    resolve_completion_endpoint,
    resolve_provider_config,
    save_provider_settings,
    settings_row,
)
from binah_providers.models import ProviderSettings


class FakeOrganization:
    def __init__(self, identity: uuid.UUID) -> None:
        self.id = identity
        self.pk = identity


class OrganizationIdentityTest(TestCase):
    def test_parses_uuid_strings_objects_and_refuses_the_rest(self):
        identity = uuid.uuid4()
        self.assertEqual(organization_id_of(identity), identity)
        self.assertEqual(organization_id_of(str(identity)), identity)
        self.assertEqual(organization_id_of(FakeOrganization(identity)), identity)
        for value in (None, "org-1", 12, object(), {"id": str(identity)}):
            self.assertIsNone(organization_id_of(value), value)


class ResolutionTest(TestCase):
    def setUp(self) -> None:
        self.organization = FakeOrganization(uuid.uuid4())

    def test_absent_settings_are_none_and_a_typed_refusal(self):
        self.assertIsNone(resolve_provider_config(self.organization))
        with self.assertRaises(ProviderConfigError) as caught:
            require_provider_config(self.organization)
        self.assertEqual(caught.exception.reason_code, "provider_settings_missing")
        endpoint, reason = resolve_completion_endpoint(self.organization)
        self.assertIsNone(endpoint)
        # Absent and disabled both read as "not switched on": nothing is broken,
        # the workspace simply has no model yet.
        self.assertIn("not switched on", reason)

    def test_disabled_settings_are_none_and_said_plainly(self):
        save_provider_settings(
            self.organization,
            provider="openai",
            model="gpt-5",
            api_key="sk-test",
            is_enabled=False,
        )
        self.assertIsNone(resolve_provider_config(self.organization))
        self.assertFalse(provider_enabled(self.organization))
        endpoint, reason = resolve_completion_endpoint(self.organization)
        self.assertIsNone(endpoint)
        self.assertIn("not switched on", reason)

    def test_enabled_without_a_key_is_refused(self):
        save_provider_settings(
            self.organization, provider="openai", model="gpt-5", is_enabled=True
        )
        with self.assertRaises(ProviderConfigError) as caught:
            require_provider_config(self.organization)
        self.assertEqual(caught.exception.reason_code, "provider_key_missing")

    def test_unsupported_provider_is_refused(self):
        save_provider_settings(
            self.organization, provider="openai", model="gpt-5", api_key="sk-test"
        )
        ProviderSettings.objects.filter(
            organization_id=organization_id_of(self.organization)
        ).update(provider="bedrock")
        with self.assertRaises(ProviderConfigError) as caught:
            require_provider_config(self.organization)
        self.assertEqual(caught.exception.reason_code, "provider_unsupported")

    def test_a_foreign_model_prefix_is_refused(self):
        save_provider_settings(
            self.organization,
            provider="openai",
            model="anthropic:claude-sonnet",
            api_key="sk-test",
        )
        with self.assertRaises(ProviderConfigError) as caught:
            require_provider_config(self.organization)
        self.assertEqual(caught.exception.reason_code, "model_unsupported")

    def test_own_prefix_is_stripped_for_the_runtime_model_name(self):
        save_provider_settings(
            self.organization,
            provider="anthropic",
            model="anthropic:claude-sonnet-5",
            api_key="sk-ant-test",
            api_base_url="https://api.anthropic.example/v1",
        )
        config = require_provider_config(self.organization)
        self.assertEqual(config.deepagents_model, "anthropic:claude-sonnet-5")
        self.assertEqual(config.api_base_url, "https://api.anthropic.example/v1")

    def test_simple_model_falls_back_to_the_complex_one_and_says_so(self):
        save_provider_settings(
            self.organization,
            provider="openai",
            model="gpt-5",
            simple_model="",
            api_key="sk-test",
        )
        simple = require_provider_config(self.organization, task_class="simple")
        self.assertEqual(simple.model, "gpt-5")
        self.assertTrue(simple.model_fallback_from_blank)

        save_provider_settings(
            self.organization, provider="openai", model="gpt-5", simple_model="gpt-5-mini"
        )
        simple = require_provider_config(self.organization, task_class="simple")
        self.assertEqual(simple.model, "gpt-5-mini")
        self.assertFalse(simple.model_fallback_from_blank)
        self.assertEqual(
            require_provider_config(self.organization, task_class="complex").model, "gpt-5"
        )

    def test_openrouter_gets_its_default_base_url(self):
        save_provider_settings(
            self.organization,
            provider="openrouter",
            model="anthropic/claude-sonnet-5",
            api_key="sk-or-v1-test",
        )
        config = require_provider_config(self.organization)
        self.assertEqual(config.openai_compatible_base_url, "https://openrouter.ai/api/v1")

    def test_openai_with_an_openrouter_key_uses_the_openrouter_base(self):
        save_provider_settings(
            self.organization, provider="openai", model="gpt-5", api_key="sk-or-v1-test"
        )
        config = require_provider_config(self.organization)
        self.assertEqual(config.openai_compatible_base_url, "https://openrouter.ai/api/v1")

    def test_compatible_providers_need_a_base_url(self):
        save_provider_settings(
            self.organization, provider="nebius", model="some-model", api_key="key"
        )
        with self.assertRaises(ProviderConfigError) as caught:
            require_provider_config(self.organization)
        self.assertEqual(caught.exception.reason_code, "provider_base_url_missing")

    def test_unknown_task_class_is_refused(self):
        save_provider_settings(
            self.organization, provider="openai", model="gpt-5", api_key="sk-test"
        )
        with self.assertRaises(ProviderConfigError) as caught:
            require_provider_config(self.organization, task_class="Telepathy")
        self.assertEqual(caught.exception.reason_code, "task_class_unknown")

    def test_registered_workflow_name_selects_its_class(self):
        save_provider_settings(
            self.organization,
            provider="openai",
            model="gpt-5",
            simple_model="gpt-5-mini",
            api_key="sk-test",
        )
        config = require_provider_config(self.organization, task_class="DreamingPagePhraser")
        self.assertEqual(config.model, "gpt-5-mini")


class CompletionEndpointTest(TestCase):
    def setUp(self) -> None:
        self.organization = FakeOrganization(uuid.uuid4())

    def test_openai_endpoint_carries_model_key_and_base(self):
        save_provider_settings(
            self.organization,
            provider="openai",
            model="gpt-5",
            simple_model="gpt-5-mini",
            api_key="sk-test",
            api_base_url="https://api.openai.example/v1",
        )
        endpoint, reason = resolve_completion_endpoint(self.organization)
        self.assertEqual(reason, "")
        assert endpoint is not None
        self.assertEqual(endpoint.provider, "openai")
        self.assertEqual(endpoint.model, "gpt-5-mini")
        self.assertEqual(endpoint.base_url, "https://api.openai.example/v1")
        self.assertEqual(endpoint.api_key, "sk-test")
        self.assertNotIn("sk-test", repr(endpoint))

    def test_openrouter_bare_openai_model_is_qualified(self):
        save_provider_settings(
            self.organization,
            provider="openrouter",
            model="gpt-5",
            api_key="sk-or-v1-test",
        )
        endpoint, reason = resolve_completion_endpoint(self.organization)
        self.assertEqual(reason, "")
        assert endpoint is not None
        self.assertEqual(endpoint.model, "openai/gpt-5")
        self.assertEqual(endpoint.base_url, "https://openrouter.ai/api/v1")

    def test_google_cannot_serve_an_openai_shaped_request(self):
        save_provider_settings(
            self.organization, provider="google", model="gemini-3-pro", api_key="key"
        )
        endpoint, reason = resolve_completion_endpoint(self.organization)
        self.assertIsNone(endpoint)
        self.assertIn("not available on this provider", reason)

    def test_anthropic_without_a_compatible_base_is_refused_the_same_way(self):
        save_provider_settings(
            self.organization, provider="anthropic", model="claude-sonnet-5", api_key="key"
        )
        endpoint, reason = resolve_completion_endpoint(self.organization)
        self.assertIsNone(endpoint)
        self.assertIn("not available on this provider", reason)

    def test_a_key_that_cannot_be_decrypted_is_not_reported_as_missing(self):
        row = save_provider_settings(
            self.organization, provider="openai", model="gpt-5", api_key="sk-test"
        )
        ProviderSettings.objects.filter(pk=row.pk).update(
            api_key_ciphertext="not-a-fernet-token"
        )
        with self.assertRaises(ProviderConfigError) as caught:
            require_provider_config(self.organization)
        self.assertEqual(caught.exception.reason_code, "provider_key_unreadable")


class StatusTest(TestCase):
    def test_status_is_secret_free_and_names_the_reason(self):
        organization = FakeOrganization(uuid.uuid4())
        self.assertEqual(provider_status(organization)["reason"], "provider_settings_missing")
        save_provider_settings(
            organization, provider="openai", model="gpt-5", api_key="sk-test"
        )
        status = provider_status(organization)
        self.assertTrue(status["configured"])
        self.assertTrue(status["has_key"])
        self.assertNotIn("sk-test", str(status))
        self.assertIsNotNone(settings_row(organization))

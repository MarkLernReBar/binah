from unittest.mock import patch

import pytest
from django.core.management import call_command, CommandError

from binah_providers.model_resolution import resolve_completion_endpoint
from users.access_roles import organization_bound
from users.models import Organization


@pytest.mark.django_db
def test_operator_can_select_a_private_model_server():
    org = Organization.objects.create(name="Local model", slug="local-model")
    flags = {"workspace": org.slug, "provider": "openai_compatible", "model": "workspace-model"}
    endpoint_url = "http://model:8000/v1"
    with patch("binah.management.commands.configure_knowledge_model.getpass", return_value="synthetic-key"):
        with pytest.raises(CommandError, match="base-url"):
            call_command("configure_knowledge_model", **flags)
        call_command("configure_knowledge_model", base_url=endpoint_url, **flags)
    with organization_bound(org.pk):
        endpoint, _ = resolve_completion_endpoint(org)
        assert endpoint is not None
        assert (endpoint.model, endpoint.base_url) == ("workspace-model", endpoint_url)

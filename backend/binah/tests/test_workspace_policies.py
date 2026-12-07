"""Exercise both policy shapes with a PostgreSQL role that owns no tables."""
import uuid

import pytest
from django.db import connection, transaction

from binah_providers.models import ProviderSettings
from context_profiles.models import ContextProfile
from organization_knowledge.tests.non_owner_role import non_owner_role
from users.models import Organization


@pytest.mark.django_db(transaction=True)
def test_workspace_policies_require_a_bound_tenant():
    orgs = [Organization.objects.create(name=name, slug=name) for name in ("alder", "birch")]
    for org in orgs:
        ContextProfile.all_objects.create(organization=org, name="Main", slug="main")
        ProviderSettings.objects.create(organization_id=org.pk, provider="openai", is_enabled=False)

    tables = (ContextProfile._meta.db_table, ProviderSettings._meta.db_table)
    with non_owner_role(
        role=f"binah_policy_{uuid.uuid4().hex[:10]}",
        grants=[("SELECT", table) for table in tables],
        require_policies=[(table, "binah_workspace") for table in tables],
    ):
        with transaction.atomic(), connection.cursor() as cursor:
            for scope in ("", str(orgs[0].pk), str(orgs[1].pk)):
                cursor.execute("SELECT set_config('app.org_id', %s, true)", [scope])
                for table in tables:
                    cursor.execute(f"SELECT organization_id::text FROM {connection.ops.quote_name(table)}")
                    assert [row[0] for row in cursor.fetchall()] == ([scope] if scope else [])

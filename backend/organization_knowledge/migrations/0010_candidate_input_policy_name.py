"""Rename the candidate-input RLS policy to the canonical census name.

Migration 0009 created this table's policy as ``ok_candidate_input_tenant``.
The G10 database-policy census (``tenancy.g10_readback``) only recognizes
``<table>_tenant_isolation`` and ``<table>_strict_tenant_isolation``, so the
table was declared ``forced_fail_closed`` in ``tenancy.rls`` yet observed as
``unprotected`` -- reported missing by ``g10_enforcement_readback
--database-readback`` while the policy was in fact present and forced.

The canonical name is exactly 63 bytes (46-byte table + 17-byte suffix), the
Postgres identifier limit, so it is stored whole and the census matcher's
``left(..., 63)`` equality matches it. The predicates are copied verbatim from
0009; only the name changes.
"""

from django.db import migrations

TABLE = "organization_knowledge_knowledgecandidateinput"
CANONICAL_POLICY = f"{TABLE}_tenant_isolation"
LEGACY_POLICY = "ok_candidate_input_tenant"


def apply_policy_name(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(f"""
DROP POLICY "{LEGACY_POLICY}" ON "{TABLE}";
CREATE POLICY "{CANONICAL_POLICY}" ON "{TABLE}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
""")


def reverse_policy_name(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(f"""
DROP POLICY "{CANONICAL_POLICY}" ON "{TABLE}";
CREATE POLICY "{LEGACY_POLICY}" ON "{TABLE}"
  USING (organization_id::text = current_setting('app.org_id', true))
  WITH CHECK (organization_id::text = current_setting('app.org_id', true));
""")


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0009_knowledgecandidateinput"),
    ]

    operations = [
        migrations.RunPython(apply_policy_name, reverse_policy_name),
    ]

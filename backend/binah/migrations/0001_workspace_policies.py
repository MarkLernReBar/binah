"""Enforce the workspace boundary on product data using the runtime database role."""
from django.db import migrations


# These tables enter this migration without an existing policy.
NEWLY_PROTECTED = (
    "context_profiles_contextprofile",
    "trainer_trainersession",
    "trainer_trainercomparison",
    "learning_support_aipreference",
    "learning_support_contentedit",
    "learning_support_preferencelearningevent",
)
# A permissive policy on these tables already scopes reads when a tenant is bound.
# The additional restrictive policy also denies an unbound connection.
ALREADY_PROTECTED = (
    "binah_providers_providersettings",
    "binah_providers_observationperiodread",
    "binah_providers_privatenote",
    "knowledge_inputs_input_binding",
    "knowledge_inputs_output_binding",
    "knowledge_inputs_input_event",
)
PREDICATE = "organization_id::text = current_setting('app.org_id', true)"


def protect(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for table in (*NEWLY_PROTECTED, *ALREADY_PROTECTED):
        name = schema_editor.quote_name(table)
        schema_editor.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        mode = "PERMISSIVE" if table in NEWLY_PROTECTED else "RESTRICTIVE"
        schema_editor.execute(
            f"CREATE POLICY binah_workspace ON {name} AS {mode} "
            f"USING ({PREDICATE}) WITH CHECK ({PREDICATE})"
        )


def restore(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for table in (*NEWLY_PROTECTED, *ALREADY_PROTECTED):
        name = schema_editor.quote_name(table)
        schema_editor.execute(f"DROP POLICY binah_workspace ON {name}")
        if table in NEWLY_PROTECTED:
            schema_editor.execute(f"ALTER TABLE {name} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [
        ("context_profiles", "0006_context_profile_knowledge_lens"),
        ("trainer", "0001_initial"),
        ("learning_support", "0001_initial"),
        ("knowledge_inputs", "0001_initial"),
        ("binah_providers", "0002_enable_tenant_rls"),
    ]
    operations = [migrations.RunPython(protect, restore)]

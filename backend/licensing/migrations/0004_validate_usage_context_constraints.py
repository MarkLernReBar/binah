from django.contrib.postgres.operations import ValidateConstraint
from django.db import migrations


class VendorSafeValidateConstraint(ValidateConstraint):
    """SQLite constraints are already validated when 0003 rebuilds the table."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            return super().database_forwards(
                app_label, schema_editor, from_state, to_state
            )
        return None


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("licensing", "0003_usage_context"),
    ]

    operations = [
        VendorSafeValidateConstraint(
            model_name="usageevent",
            name="lic_usage_actor_source",
        ),
        VendorSafeValidateConstraint(
            model_name="usageevent",
            name="lic_usage_context_required",
        ),
        VendorSafeValidateConstraint(
            model_name="usageevent",
            name="lic_usage_quantity_outcome",
        ),
    ]

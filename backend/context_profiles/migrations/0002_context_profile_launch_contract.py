from django.db import migrations, models


class Migration(migrations.Migration):
    """Contract fields for the launch/knowledge binding.

    The source's ``AlterModelManagers`` operation (``all_objects``) is NOT
    carried: in this tree the unscoped ``all_objects`` manager and the scoped
    ``objects`` manager are contributed at runtime by
    ``tenancy.scoping.register_organization_scoped_managers`` from
    ``TenancyConfig.ready``, for every model carrying an ``organization`` FK. A
    migration-state manager here would make ``makemigrations`` propose the
    opposite change on every run, and the runtime registration is what actually
    decides the manager pair. ``all_objects`` therefore behaves exactly as in the
    source, arrived at by the composition hook rather than by this migration.
    """

    dependencies = [
        ("context_profiles", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="contextprofile",
            name="applies_to_engines",
            field=models.JSONField(
                blank=True,
                default=list,
                help_text=(
                    "Command Center engines this profile can guide; "
                    "empty applies to all engines."
                ),
            ),
        ),
        migrations.AddField(
            model_name="contextprofile",
            name="contract_version",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="contextprofile",
            name="launch_requirements",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text=(
                    "Versioned generic context and knowledge requirements "
                    "used by launch readiness."
                ),
            ),
        ),
    ]

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("organization_knowledge", "0035_brain_core_pack_visibility")]
    operations = [
        migrations.AddField(model_name="brainpagerevision", name="source_state",
                            field=models.JSONField(null=True, blank=True, default=None)),
        migrations.AddField(model_name="brainpageedit", name="base_source_state",
                            field=models.JSONField(null=True, blank=True, default=None)),
        migrations.AddField(model_name="brainpageedit", name="proposed_source_state",
                            field=models.JSONField(null=True, blank=True, default=None)),
        migrations.AddField(model_name="brainpageedit", name="reconcile_hash",
                            field=models.CharField(max_length=64, blank=True, default="")),
    ]

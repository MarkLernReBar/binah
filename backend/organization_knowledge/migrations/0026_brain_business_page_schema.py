"""Nullable business metadata; existing native records retain explicit missing metadata."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("organization_knowledge", "0025_object_type_vocabulary")]
    operations = [
        migrations.AddField(
            model_name="brainpage",
            name="business_metadata",
            field=models.JSONField(blank=True, default=None, null=True),
        ),
        migrations.AddField(
            model_name="brainpagerevision",
            name="business_metadata",
            field=models.JSONField(blank=True, default=None, null=True),
        ),
    ]

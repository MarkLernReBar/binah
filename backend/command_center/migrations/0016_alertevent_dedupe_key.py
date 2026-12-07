from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("command_center", "0015_enginerun_lease_expires_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="alertevent",
            name="dedupe_key",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddConstraint(
            model_name="alertevent",
            constraint=models.UniqueConstraint(
                condition=~models.Q(dedupe_key=""),
                fields=("organization", "dedupe_key"),
                name="cc_alert_org_dedupe_uniq",
            ),
        ),
    ]

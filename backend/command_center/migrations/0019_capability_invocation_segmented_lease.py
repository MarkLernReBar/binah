from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("command_center", "0018_integration_mapping_graph_revision")]

    operations = [
        migrations.AddField(
            model_name="capabilityinvocationreceipt",
            name="invocation_claim_token",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="capabilityinvocationreceipt",
            name="invocation_lease_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]

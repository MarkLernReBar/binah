from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("knowledge_assistant", "0002_receipt_append_only_and_tenant_policy")]
    operations = [
        migrations.AlterField(
            model_name="assistantknowledgereceipt",
            name="kind",
            field=models.CharField(max_length=16, choices=[
                ("answer", "Grounded answer"), ("finder", "Finder entry points"),
                ("followup", "Follow-up by page id"), ("proposal", "Submitted proposal"),
            ]),
        ),
    ]

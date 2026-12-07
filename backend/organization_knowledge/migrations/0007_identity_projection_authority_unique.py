from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organization_knowledge", "0006_company_brain_entity_anchors"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="knowledgeidentityprojection",
            name="org_knowledge_identity_subject_uniq",
        ),
        migrations.AddConstraint(
            model_name="knowledgeidentityprojection",
            constraint=models.UniqueConstraint(
                fields=("organization", "object_type", "canonical_id", "authority"),
                name="ok_identity_subject_auth_uniq",
            ),
        ),
    ]

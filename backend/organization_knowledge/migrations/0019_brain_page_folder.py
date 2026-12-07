from django.db import migrations, models


class Migration(migrations.Migration):
    """Additive: a page's folder. Empty means it still needs a home."""

    dependencies = [
        ("organization_knowledge", "0018_company_brain_model"),
    ]

    operations = [
        migrations.AddField(
            model_name="brainpage",
            name="folder",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
    ]

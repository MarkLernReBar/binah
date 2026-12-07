"""Allow an empty ``GlobalOpsWork.payload``.

State-only: ``blank`` is a validation attribute, so this ``AlterField`` emits
no DDL. Django counts ``{}`` among ``Field.empty_values``, so
``payload = JSONField(default=dict)`` without ``blank=True`` made
``GlobalOpsWork.save()``'s ``full_clean()`` reject the default value the field
itself had just applied — a no-arg task could never be enqueued.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("task_outbox", "0004_globalopswork"),
    ]

    operations = [
        migrations.AlterField(
            model_name="globalopswork",
            name="payload",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]

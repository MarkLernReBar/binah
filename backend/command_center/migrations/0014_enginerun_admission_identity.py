from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("command_center", "0013_agentic_policy_authority"),
    ]

    operations = [
        migrations.AddField(
            model_name="enginerun",
            name="admission_key",
            field=models.CharField(
                blank=True,
                db_default="",
                db_index=True,
                default="",
                max_length=255,
            ),
        ),
        migrations.AddField(
            model_name="enginerun",
            name="request_hash",
            field=models.CharField(
                blank=True,
                db_default="",
                db_index=True,
                default="",
                max_length=64,
            ),
        ),
        migrations.AddConstraint(
            model_name="enginerun",
            constraint=models.UniqueConstraint(
                condition=~models.Q(admission_key=""),
                fields=("organization", "engine_key", "admission_key"),
                name="cc_engine_run_admission_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="enginerun",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(admission_key="", request_hash="")
                    | (~models.Q(admission_key="") & ~models.Q(request_hash=""))
                ),
                name="cc_engine_run_admission_hash_pair",
            ),
        ),
    ]

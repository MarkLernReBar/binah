from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("command_center", "0014_enginerun_admission_identity"),
    ]

    operations = [
        # Nullable AddField only, and deliberately nothing else: this is a
        # metadata-only catalog write that takes no table rewrite and no
        # write-blocking lock. NULL is a load-bearing sentinel ("never leased"),
        # so a DEFAULT would be actively wrong -- it would backfill legacy orphan
        # rows into looking freshly leased and hide them from the reaper.
        #
        # An index on (status, lease_expires_at) was considered and rejected: it
        # would add a write-blocking CREATE INDEX here, and it would make every
        # step transition's lease renewal a non-HOT update forever. See the index
        # rationale on EngineRun.Meta.
        migrations.AddField(
            model_name="enginerun",
            name="lease_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]

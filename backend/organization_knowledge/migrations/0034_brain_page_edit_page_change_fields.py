"""Let a page say why it stopped being knowledge, and who retired it.

Additive. Two nullable/blank columns on ``BrainPage``: ``retired_reason`` and ``retired_by``,
written by ``propose_brain_bundle_delta`` when it withdraws an undecided draft the bundle no
longer carries. A withdrawal writes no ``BrainReviewDecision`` and no revision, so the page row
is the whole record of why it left — and it must name the reason and the actor rather than
relying on the log.

No new table, no backfill, no data rewrite, and no row changes status. Row-level security is
unchanged: the table already carries its forced tenant policy and a column needs no policy of
its own.

Rollback is ``migrate organization_knowledge 0033``. Reverse is safe while nothing has been
withdrawn with a recorded reason: it drops the columns the withdrawal path writes and loses
only that text.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("organization_knowledge", "0033_workspace_read_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="brainpage",
            name="retired_reason",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="brainpage",
            name="retired_by",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
    ]

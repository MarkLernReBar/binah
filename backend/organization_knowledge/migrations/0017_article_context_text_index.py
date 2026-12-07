"""Add the expression trigram GIN index for article recall (OKL Slice 1B).

Additive only: one index over the article title and body expressions of
``KnowledgeRevision.payload`` (``LOWER(payload ->> 'title')`` and
``LOWER(payload ->> 'body')`` with ``gin_trgm_ops``), no backfill, no new
column, no new table, and no destructive step -- the guarded-migration
(OKL-07) style. The reverse is a single ``DROP INDEX``. The ``pg_trgm``
extension already exists (migration 0004).

The strict-tenant RLS census does not change: no new table exists, so no
new policy, trigger, or role statement is needed, and every existing
policy keeps its recognized name.

The index stores nothing for revisions whose payload lacks ``title``/``body``
(the expressions are NULL for them), so non-article providers sharing the
table add no index entries. Article recall matches on exactly these
lowered expressions with a lowercase ``LIKE``, which is what the index
serves.

Why raw DDL and not ``GinIndex(OpClass(...))`` in model state: Django 5.2
wraps every non-column index element in parentheses AFTER the operator
class, emitting ``USING gin ((LOWER(x) gin_trgm_ops))``. Postgres index
grammar requires the operator class to follow the parenthesized expression
-- ``USING gin ((LOWER(x)) gin_trgm_ops)`` -- so Django's rendering
(including the documented ``GinIndex(OpClass(Upper("description"),
name="gin_trgm_ops"))`` example) fails with a syntax error; verified by
probe against this stack (Django 5.2.16, Postgres 15, psycopg 3) before
this migration was written. The statement below is the probe-verified valid
form. No model state records it, so ``makemigrations --check`` stays
clean; the index is additive and drops with one statement.
"""

from django.db import migrations

INDEX_DDL = """
    CREATE INDEX "ok_revision_article_text_gin"
        ON "organization_knowledge_knowledgerevision"
        USING gin (
            (LOWER((payload ->> 'title'))) gin_trgm_ops,
            (LOWER((payload ->> 'body'))) gin_trgm_ops
        )
"""

DROP_DDL = 'DROP INDEX "ok_revision_article_text_gin"'


class Migration(migrations.Migration):

    dependencies = [
        ("organization_knowledge", "0016_consolidation_proposals"),
    ]

    operations = [
        migrations.RunSQL(sql=INDEX_DDL, reverse_sql=DROP_DDL),
    ]

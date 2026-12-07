"""Add the expression trigram indexes the library search's candidate probes read (SEQ3-151).

Additive only: seven expression GIN indexes over the lowered text a candidate probe matches —
a Brain page's title, body, aliases, roles and owner, a claim's text, and a Playbook's title —
with no backfill, no new column, no new table and no destructive step. The reverse is one
``DROP INDEX`` per index. ``pg_trgm`` already exists (migration 0004). The index expressions are
0017's pattern (``ok_revision_article_text_gin``), including the reason for raw DDL instead of
``GinIndex(OpClass(...))`` in model state: Django 5.2 renders the operator class after the
parenthesised expression, which Postgres refuses, so no model state records these indexes and
``makemigrations --check`` stays clean.

Why these indexes exist. The library search used to verify the whole catalog population before
it could answer, which cannot finish at library scale. It now asks these indexes for a bounded
candidate set and verifies only that set. A probe is a lowercase ``LIKE`` on the question's
words and their stems plus a ``pg_trgm`` word-similarity probe; both are served by a
``gin_trgm_ops`` index on exactly the lowered expression written here. ``search_document`` on
the accepted projection table and the article title/body pair already carry their own trigram
indexes (0004, 0017) and are not repeated.

Why this migration is non-atomic and uses ``CONCURRENTLY``. A plain ``CREATE INDEX`` takes a
``SHARE`` lock for the whole build: reads continue, writes wait. On the cell measured on
2026-11-06 before extraction into binah (D1b EXPLAIN receipt), the Brain page table held
**40,644 live rows** and the claim table averaged about three claims per page; on a tenant that large a blocking
build is a write outage, and the fleet applies this migration to every tenant database. So each
index is built with ``CREATE INDEX CONCURRENTLY``, which cannot run inside a transaction —
hence ``atomic = False``. ``IF NOT EXISTS`` makes a retry after an interrupted concurrent build
possible, and an interrupted build leaves an INVALID index that this statement replaces rather
than a failed deploy. ``DropIndex`` is concurrent for the same reason.

No timeout is set here. The pre-migration guard (`tenancy/migration_guard.py`, installed on
``pre_migrate``) enforces ``lock_timeout`` and ``statement_timeout`` and refuses a session-sourced
value — "a stray SET passes SHOW identically but does NOT extend to the other backends" — so the
migration relies on the migrator role/database settings the guard requires. A session-level SET
here would also leak onto a pooled backend under the fleet's transaction-mode pooler.
The Playbook table is tiny (a few rows per tenant), but it is indexed the same way: a uniform
procedure is easier to review than a size threshold that can drift.

The strict-tenant RLS census does not change: no new table exists, so no policy, trigger or role
statement is needed and every existing policy keeps its recognized name.
"""

from django.db import migrations

INDEXES: tuple[tuple[str, str, str], ...] = (
    (
        "ok_brain_page_title_gin",
        "organization_knowledge_brainpage",
        '(LOWER("title"))',
    ),
    (
        "ok_brain_page_body_gin",
        "organization_knowledge_brainpage",
        '(LOWER("body"))',
    ),
    (
        "ok_brain_page_aliases_gin",
        "organization_knowledge_brainpage",
        '(LOWER(COALESCE(("facets" ->> \'aliases\'), \'\')))',
    ),
    (
        "ok_brain_page_roles_gin",
        "organization_knowledge_brainpage",
        '(LOWER(COALESCE(("roles")::text, \'\')))',
    ),
    (
        "ok_brain_page_author_gin",
        "organization_knowledge_brainpage",
        '(LOWER(COALESCE("author_ref", \'\')))',
    ),
    (
        "ok_brain_claim_text_gin",
        "organization_knowledge_brainclaim",
        '(LOWER("text"))',
    ),
    (
        "ok_playbook_title_gin",
        "organization_knowledge_playbook",
        '(LOWER("title"))',
    ),
)


def create_index(name: str, table: str, expression: str) -> str:
    return (
        f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{name}" '
        f'ON "{table}" USING gin ({expression} gin_trgm_ops)'
    )


def drop_index(name: str) -> str:
    return f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"'


class Migration(migrations.Migration):

    # ``CREATE INDEX CONCURRENTLY`` cannot run inside a transaction.
    atomic = False

    dependencies = [
        ("organization_knowledge", "0029_remove_brainpage_ok_brain_page_type_valid_and_more"),
    ]

    operations = [
        *[
            migrations.RunSQL(
                sql=create_index(name, table, expression),
                reverse_sql=drop_index(name),
            )
            for name, table, expression in INDEXES
        ],
    ]

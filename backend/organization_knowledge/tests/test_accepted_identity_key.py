"""The stored catalog identity key: written with the revision, equal to the computed key,
read by an index, backfilled idempotently, and safe to migrate forward and back.

The catalog's key is ``entity:<kind>:<leaf>`` and one read had to compute it for every
revision of an organization before it could return one (7.5-16 s on 120k revisions). It
cannot be an index expression (it reads the projection through a subquery) nor a column
of the append-only revision table, so ``AcceptedKnowledgeIdentityKey`` stores it, one
insert-only row per revision. These proofs hold that table to the key it replaces.
"""

from __future__ import annotations

import importlib
import random
import string
import uuid

from django.db import connection, connections, transaction
from django.db.models import Func, IntegerField
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase, override_settings

import pytest

from organization_knowledge import _wiki_catalog_sources as sources
from organization_knowledge import identity_key
from organization_knowledge import wiki_catalog as catalog
from organization_knowledge import wiki_catalog_contracts as wire
from organization_knowledge.models import AcceptedKnowledgeIdentityKey, AcceptedKnowledgeRevision
from organization_knowledge.tests.wiki_fixture import WikiFixtureMixin
from tenancy import rls
from tenancy.connection_manager import current_tenant_db_alias
from organization_knowledge.tests.non_owner_role import non_owner_role

pytestmark = pytest.mark.django_db

BACKFILL = importlib.import_module(
    "organization_knowledge.migrations.0023_backfill_accepted_identity_key"
)

#: Every payload shape the key distinguishes: named subjects, blank and non-string
#: subjects, whitespace of every width, a repeated ``entity:<kind>:`` prefix, and none.
SHAPES = [
    {"subject_type": 17, "subject_id": "wrong"},
    {"subject_type": "company", "subject_id": 17},
    {"subject_type": " ", "subject_id": "wrong"},
    {"subject_type": "\tcompany\n", "subject_id": " acme\t"},
    {"subject_type": "company", "subject_id": "entity:company:entity:company:acme"},
    {"subject_type": "company", "subject_id": "acme"},
    {"subject_type": "company", "subject_id": "acme"},
    {"subject_type": "person", "subject_id": "ada"},
    {},
    {},
]


@pytest.fixture
def world():
    with override_settings(TENANT_RLS_ENABLED=True):
        fixture = WikiFixtureMixin()
        fixture.setUp()
        try:
            yield fixture
        finally:
            fixture.tearDown()


@pytest.fixture
def index_plan_world(transactional_db, request):
    """Reset physical storage before requesting this plan test's world fixture."""
    from django.core.management import call_command

    alias = current_tenant_db_alias()
    if alias != "default":
        raise RuntimeError("The index-plan reset requires the default test database")
    database = connections[alias]
    if (
        database.vendor != "postgresql"
        or database.in_atomic_block
        or not database.get_autocommit()
    ):
        raise RuntimeError("The index-plan reset requires PostgreSQL in test autocommit")
    call_command(
        "flush",
        database=alias,
        verbosity=0,
        interactive=False,
        reset_sequences=False,
        allow_cascade=False,
        inhibit_post_migrate=False,
    )
    return request.getfixturevalue("world")


def accept_shapes(world, shapes=SHAPES):
    return [
        world.accept_shaped(f"shape-{index}", compiled_payload={"name": f"Item {index}", **shape})
        for index, shape in enumerate(shapes)
    ]


def computed(world, *, historical=False):
    """The key the catalog computed before the table existed, per revision id."""
    context = world.context(read=True)
    with sources.read_leg(context):
        rows = sources.identity_rows(context, historical=historical)
        return {row_id: key for row_id, key in rows.values_list("id", "_key")}


def stored(world):
    return {
        row.revision_id: row.identity_key
        for row in AcceptedKnowledgeIdentityKey.objects.filter(organization=world.organization)
    }


def test_inserting_a_revision_writes_its_key_in_the_same_transaction(world):
    accepted = accept_shapes(world)

    assert len(stored(world)) == len(accepted)
    assert AcceptedKnowledgeRevision.objects.filter(organization=world.organization).count() == len(
        accepted
    )


def test_the_stored_key_equals_the_computed_key_on_every_payload_shape(world):
    accept_shapes(world)

    keys = computed(world)

    assert len(keys) == len(SHAPES)
    assert stored(world) == {uuid.UUID(str(k)): v for k, v in keys.items()}
    # The shapes that name a subject share a page; blank or non-string ones fall back.
    assert set(keys.values()) >= {"entity:company:acme", "entity:person:ada"}
    assert sum(1 for key in keys.values() if key == "entity:company:acme") >= 2


def test_indexed_reads_return_exactly_the_computed_reads_in_the_same_order(world):
    accept_shapes(world)
    context = world.context(read=True)
    with sources.read_leg(context):
        legacy = list(sources.identity_rows(context).values_list("_key", "id"))
        indexed = list(sources.identity_rows(context, indexed=True).values_list("_key", "id"))
        after = legacy[3][0]
        legacy_next = list(
            sources.identity_rows(context)
            .filter(_key__gt=after)
            .order_by("_key")
            .values_list("_key", flat=True)
            .distinct()[:3]
        )
        indexed_next = list(
            sources.identity_rows(context, indexed=True)
            .filter(_key__gt=after)
            .order_by("_key")
            .values_list("_key", flat=True)
            .distinct()[:3]
        )
    assert indexed == legacy
    assert indexed_next == legacy_next


def distinct_keys(context, after=""):
    """The keys the catalog read before the windowed walk existed: one DISTINCT statement."""
    rows = sources.identity_rows(context, recent=True, indexed=True)
    if after:
        rows = rows.filter(_key__gt=after)
    return list(rows.order_by("_key").values_list("_key", flat=True).distinct())


@pytest.mark.parametrize("limit", [1, 3, 5, 40])
def test_indexed_identity_keys_returns_exactly_the_distinct_reads_keys(world, limit):
    """The batch walk is the same answer as the DISTINCT over the eligible claim rows.

    ``accept_shapes`` gives several revisions one key (``entity:company:acme``), which
    is the case the DISTINCT existed for: a page key repeats across revisions, so the
    population needs the key once, at the position of its first eligible revision.
    """
    accept_shapes(world)
    context = world.context(read=True)
    with sources.read_leg(context):
        expected = distinct_keys(context)
        assert len(expected) > 1
        assert sources.indexed_identity_keys(context, "", limit) == expected[:limit]
        for cursor in (expected[0], expected[len(expected) // 2]):
            remaining = [key for key in expected if key > cursor]
            assert sources.indexed_identity_keys(context, cursor, limit) == remaining[:limit]
        assert sources.indexed_identity_keys(context, expected[-1], limit) == []


def test_indexed_identity_keys_steps_over_ineligible_revisions_across_windows(world, monkeypatch):
    """A window boundary may fall inside a run of ineligible revisions; no key is lost.

    The DISTINCT read filtered eligibility over the whole population in one statement, so
    it could never be wrong at a boundary. The batch walk reads a bounded window and
    resumes after the last key it *proved*, which is what makes the boundary safe.
    """
    from datetime import timedelta

    from django.utils import timezone

    from organization_knowledge.models import KnowledgeObject

    accepted = [
        world.accept_shaped(
            f"window-{index}",
            compiled_payload={"subject_type": "company", "subject_id": f"w{index}", "name": "n"},
        )
        for index in range(7)
    ]
    # Two revisions of one identity, so a key's revisions straddle candidate windows.
    accepted.extend(
        world.accept_shaped(
            f"window-shared-{index}",
            compiled_payload={"subject_type": "company", "subject_id": "shared", "name": "n"},
        )
        for index in range(2)
    )
    for index in (1, 2, 4):
        revision = AcceptedKnowledgeRevision.objects.select_related(
            "candidate__source_revision"
        ).get(id=accepted[index]["accepted_revision_id"])
        source = KnowledgeObject.objects.get(
            id=revision.candidate.source_revision.knowledge_object_id
        )
        source.retention_until = timezone.now() - timedelta(seconds=1)
        source.save(update_fields=["retention_until"])
    monkeypatch.setattr(sources, "IDENTITY_KEY_WINDOW", 2)
    monkeypatch.setattr(sources, "IDENTITY_KEY_WINDOW_MAX", 4)
    context = world.context(read=True)
    with sources.read_leg(context):
        expected = distinct_keys(context)
        assert "entity:company:shared" in expected
        assert len(expected) == len(set(expected))
        for limit in (1, 2, 3):
            walked, after = [], ""
            for _ in range(100):
                batch = sources.indexed_identity_keys(context, after, limit)
                if not batch:
                    break
                walked.extend(batch)
                after = batch[-1]
            assert walked == expected, (limit, walked, expected)


def test_a_population_batch_is_two_statements_and_not_a_distinct_over_the_join(world):
    """Cost is bounded by the batch, not the library, and the join is gone.

    The regression this pins: ``SELECT DISTINCT identity_key`` over the eligible claim
    rows could not stop at N keys, so Postgres evaluated eligibility for the whole
    population and planned a Nested Loop with a join filter -- 4.0 s for one 48-key
    batch at 17,876 keys on the deployed cell. The batch is now the same two statements
    ``next_indexed_identity`` uses: an index-only candidate window, then eligibility for
    exactly those revision ids by primary key.
    """
    from django.test.utils import CaptureQueriesContext

    context = world.context(read=True)
    alias = current_tenant_db_alias()
    counts = []
    for size in (6, 60):
        while len(stored(world)) < size:
            index = len(stored(world))
            world.accept_shaped(
                f"batch-{index}",
                compiled_payload={
                    "subject_type": "company",
                    "subject_id": f"b{index}",
                    "name": "n",
                },
            )
        with sources.read_leg(context):
            with CaptureQueriesContext(connections[alias]) as queries:
                keys = sources.indexed_identity_keys(context, "", 5)
        statements = [query["sql"] for query in queries.captured_queries]
        assert len(keys) == 5
        assert not any(
            "SELECT DISTINCT" in sql and "identity_key" in sql for sql in statements
        ), statements
        counts.append(len(statements))
    assert counts == [2, 2], counts


def walk(context):
    """Every key ``next_indexed_identity`` yields from the start, one cursor step at a time."""
    keys, after = [], ""
    for _ in range(200):
        key = sources.next_indexed_identity(context, after)
        if key is None:
            return keys
        keys.append(key)
        after = key
    raise AssertionError("identity walk did not end")


def test_next_indexed_identity_walks_the_keys_exactly_as_the_computed_key_does(world):
    accept_shapes(world)
    context = world.context(read=True)
    with sources.read_leg(context):
        expected = sorted(set(sources.identity_rows(context).values_list("_key", flat=True)))
        assert walk(context) == expected
        assert sources.next_indexed_identity(context, expected[-1]) is None
        assert sources.next_indexed_identity(context, "entity:zzz") is None
        assert sources.next_indexed_identity(context, expected[1]) == expected[2]


def test_next_indexed_identity_skips_runs_of_ineligible_keys_across_batches(world, monkeypatch):
    """Retained-out claims are ineligible; the walk must step past them, batch by batch."""
    from datetime import timedelta

    from django.utils import timezone

    from organization_knowledge.models import KnowledgeObject

    accepted = [
        world.accept_shaped(
            f"run-{index}",
            compiled_payload={"subject_type": "company", "subject_id": f"c{index}", "name": "n"},
        )
        for index in range(7)
    ]
    for index in (1, 2, 3, 4):
        revision = AcceptedKnowledgeRevision.objects.select_related(
            "candidate__source_revision"
        ).get(id=accepted[index]["accepted_revision_id"])
        source = KnowledgeObject.objects.get(
            id=revision.candidate.source_revision.knowledge_object_id
        )
        source.retention_until = timezone.now() - timedelta(seconds=1)
        source.save(update_fields=["retention_until"])
    monkeypatch.setattr(sources, "IDENTITY_CANDIDATE_BATCH", 2)
    monkeypatch.setattr(sources, "IDENTITY_CANDIDATE_BATCH_MAX", 4)
    context = world.context(read=True)
    with sources.read_leg(context):
        expected = sorted(set(sources.identity_rows(context).values_list("_key", flat=True)))
        assert expected == [
            "entity:company:c0",
            "entity:company:c5",
            "entity:company:c6",
        ]
        assert walk(context) == expected


def test_the_identity_read_costs_the_same_two_statements_whatever_the_library_size(world):
    """Cost is bounded by the batch, not the library: candidates, then eligibility.

    The time bound lives in the slice evidence (42 ms median on 120k revisions against
    7.5-16 s); a wall-clock assertion would only measure the host. What cannot flake is
    that reading the next key stays two statements however many pages exist.
    """
    from django.test.utils import CaptureQueriesContext

    context = world.context(read=True)
    alias = current_tenant_db_alias()
    counts = []
    for size in (8, 40):
        while len(stored(world)) < size:
            index = len(stored(world))
            world.accept_shaped(
                f"scale-{index}",
                compiled_payload={
                    "subject_type": "company",
                    "subject_id": f"s{index}",
                    "name": "n",
                },
            )
        with sources.read_leg(context):
            with CaptureQueriesContext(connections[alias]) as queries:
                assert sources.next_indexed_identity(context, "") is not None
        counts.append(len(queries))
    assert counts == [2, 2], counts


def test_the_catalog_lists_the_same_pages_in_the_same_order_as_the_computed_key(world):
    accept_shapes(world)
    context = world.context(read=True)
    with sources.read_leg(context):
        expected = sorted(
            {key for key in sources.identity_rows(context).values_list("_key", flat=True)}
        )
    entries, cursor = [], None
    for _ in range(40):
        answer = catalog.catalog(context, wire.CatalogQuery(limit=100), cursor=cursor)
        entries.extend(answer.entries)
        if answer.pagination.complete and answer.facets.complete:
            break
        cursor = answer.pagination.next_cursor or answer.facets.next_cursor
    assert [entry.page_key for entry in entries] == expected


def test_the_indexed_query_joins_the_key_table_with_the_organization_predicate(world):
    context = world.context(read=True)
    with sources.read_leg(context):
        sql = str(sources.identity_rows(context, indexed=True).values("_key").query)
    table = '"organization_knowledge_acceptedknowledgeidentitykey"'
    assert f"INNER JOIN {table}" in sql
    assert "LEFT OUTER JOIN" + " " + table not in sql
    assert f'{table}."organization_id" = ' in sql


def test_the_index_is_declared_on_the_model_and_exists_in_the_database(world):
    names = [index.name for index in AcceptedKnowledgeIdentityKey._meta.indexes]
    fields = [index.fields for index in AcceptedKnowledgeIdentityKey._meta.indexes]
    assert names == ["ok_identity_key_scan_idx", "ok_identity_key_overflow_idx"]
    assert fields == [["organization", "identity_key", "revision"], ["organization", "revision"]]
    with connections[current_tenant_db_alias()].cursor() as cursor:
        cursor.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'ok_identity_key_scan_idx'"
        )
        (definition,) = cursor.fetchone()
        cursor.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'ok_identity_key_overflow_idx'"
        )
        (overflow,) = cursor.fetchone()
    assert "(organization_id, identity_key, revision_id)" in definition
    assert "octet_length(identity_key) <= 2000" in definition
    assert "(organization_id, revision_id)" in overflow
    assert "octet_length(identity_key) > 2000" in overflow


@pytest.mark.django_db(transaction=True, databases=["default"])
def test_the_key_index_serves_the_ordered_key_scan_the_catalog_needs(index_plan_world, monkeypatch):
    """The real ordinary candidate arm reads a populated key index without sorting."""
    import json

    world = index_plan_world

    population = 2000
    alias = clone_missing_revisions(world, population, monkeypatch)
    accept_shapes(world)
    for index, leaf in enumerate(OVERFLOW_SUBJECTS):
        world.accept_shaped(
            f"plan-overflow-{index}",
            compiled_payload={"name": "Overflow", "subject_type": "company", "subject_id": leaf},
        )
    database = connections[alias]
    context = world.context(read=True)
    with sources.read_leg(context):
        keys = AcceptedKnowledgeIdentityKey.objects.using(alias).filter(
            organization_id=world.organization.id
        )
        sized = keys.alias(
            key_bytes=Func("identity_key", function="octet_length", output_field=IntegerField())
        )
        assert keys.count() == population + len(SHAPES) + len(OVERFLOW_SUBJECTS)
        assert sized.filter(key_bytes__lte=2000).count() == population + len(SHAPES)
        assert sized.filter(key_bytes__gt=2000).count() == len(OVERFLOW_SUBJECTS)
        assert population >= 10 * sources.IDENTITY_CANDIDATE_BATCH
        expected = list(
            sources.identity_rows(context)
            .order_by("_key")
            .values_list("_key", flat=True)
            .distinct()
        )
        assert expected
        table = AcceptedKnowledgeIdentityKey._meta.db_table
        # Cost-based plan assertions require statistics for this transaction's fixture.
        with database.cursor() as cursor:
            cursor.execute("ANALYZE " + database.ops.quote_name(table))
            cursor.execute(
                "SELECT reltuples FROM pg_catalog.pg_class WHERE oid=%s::regclass", [table]
            )
            assert cursor.fetchone()[0] >= population + len(SHAPES) + len(OVERFLOW_SUBJECTS)

        statements = []

        def capture(execute, sql, params, many, execution_context):
            if "UNION ALL" in sql and table in sql:
                statements.append((sql, tuple(params) if params is not None else ()))
            return execute(sql, params, many, execution_context)

        with database.execute_wrapper(capture):
            result = sources.next_indexed_identity(context, "entity:")
        assert result == expected[0]
        assert walk(context) == expected
        # Explain the actual first candidate union, preserving its bound parameters.
        assert statements
        sql, params = statements[0]
        assert "UNION ALL" in sql and table in sql, (sql, params)
        assert sql.lower().count("octet_length") == 2, (sql, params)
        with database.cursor() as cursor:
            cursor.execute("EXPLAIN (VERBOSE, COSTS, FORMAT JSON) " + sql, params)
            explanation = cursor.fetchone()[0]
        nodes = [explanation[0]["Plan"]]
        for node in nodes:
            nodes.extend(node.get("Plans", []))
        unions = [node for node in nodes if node["Node Type"] in {"Append", "Merge Append"}]
        assert len(unions) == 1, explanation
        assert len(unions[0]["Plans"]) == 2, explanation
        ordinary = []
        for arm in unions[0]["Plans"]:
            branch = [arm]
            for node in branch:
                branch.extend(node.get("Plans", []))
            indexes = [node for node in branch if node.get("Index Name") == "ok_identity_key_scan_idx"]
            if indexes:
                ordinary.append((arm, indexes))
        assert len(ordinary) == 1 and len(ordinary[0][1]) == 1, explanation
        index = ordinary[0][1][0]
        assert index["Plan Rows"] >= sources.IDENTITY_CANDIDATE_BATCH, explanation
        assert str(world.organization.id) in index.get("Index Cond", ""), explanation
        assert "identity_key" in index.get("Index Cond", ""), explanation
        plan = json.dumps(ordinary[0][0], sort_keys=True)
        assert "ok_identity_key_scan_idx" in plan, plan
        assert "Sort" not in plan, plan


def without_key_writer(monkeypatch):
    """Insert revisions the way a release that predates the key table did: no key row.

    The key table is append-only (migration 0022 attaches the immutable-history trigger, and
    CI migrates its database), so a test cannot DELETE key rows to simulate a gap; it must
    never write them.
    """
    monkeypatch.setattr(identity_key, "record_identity_key", lambda revision, *, using: None)


def expected_keys(world):
    """The live builder's key for every revision of the organization, by revision id."""
    alias = current_tenant_db_alias()
    return {
        revision.pk: identity_key.identity_key_of(revision, using=alias)
        for revision in AcceptedKnowledgeRevision.objects.filter(organization=world.organization)
    }


def test_the_backfill_sql_equals_the_live_key_builder_and_is_idempotent(world, monkeypatch):
    without_key_writer(monkeypatch)
    accept_shapes(world)
    assert stored(world) == {}
    expected = expected_keys(world)
    alias = current_tenant_db_alias()

    first = BACKFILL.backfill_organization(connections[alias], world.organization.id)

    assert first == len(SHAPES)
    assert stored(world) == expected
    assert BACKFILL.backfill_organization(connections[alias], world.organization.id) == 0
    assert stored(world) == expected


def test_the_backfill_works_in_bounded_batches(world, monkeypatch):
    without_key_writer(monkeypatch)
    accept_shapes(world)
    expected = expected_keys(world)
    monkeypatch.setattr(BACKFILL, "BATCH", 3)
    alias = current_tenant_db_alias()

    assert BACKFILL.backfill_organization(connections[alias], world.organization.id) == len(SHAPES)
    assert stored(world) == expected


def test_a_catalog_read_writes_the_keys_a_revision_without_one_would_lose(world, monkeypatch):
    without_key_writer(monkeypatch)
    accept_shapes(world)
    expected = expected_keys(world)
    assert stored(world) == {}
    context = world.context(read=True)

    answer = catalog.catalog(context, wire.CatalogQuery(limit=100))

    assert stored(world) == expected
    assert answer.entries


def test_each_read_catches_late_old_code_inserts(world, monkeypatch):
    without_key_writer(monkeypatch)
    accept_shapes(world, SHAPES[:2])
    alias = current_tenant_db_alias()
    # The first check finds the two revisions with no key and writes them.
    assert identity_key.ensure_identity_keys(world.organization.id, using=alias) == 2
    world.accept_shaped("late", compiled_payload={"name": "late"})
    assert identity_key.ensure_identity_keys(world.organization.id, using=alias) == 1


OVERFLOW_SUBJECTS = [
    "😀" * 512,
    "".join(random.Random(2903).choices(string.ascii_letters + string.digits, k=10_000)),
]


@pytest.mark.parametrize("leaf", OVERFLOW_SUBJECTS, ids=["unicode", "incompressible"])
@pytest.mark.parametrize("path", ["writer", "heal", "migration"])
def test_publication_preserves_valid_identity_above_index_threshold(world, monkeypatch, leaf, path):
    if path != "writer":
        without_key_writer(monkeypatch)
    item = world.accept_shaped(
        "long", compiled_payload={"name": "Long", "subject_type": "company", "subject_id": leaf}
    )
    if path == "heal":
        assert (
            identity_key.ensure_identity_keys(
                world.organization.id, using=current_tenant_db_alias()
            )
            == 1
        )
    elif path == "migration":
        assert (
            BACKFILL.backfill_organization(
                connections[current_tenant_db_alias()], world.organization.id
            )
            == 1
        )
    assert stored(world)[uuid.UUID(str(item["accepted_revision_id"]))] == "entity:company:" + leaf


def test_rolled_back_self_heal_does_not_publish_completeness(world, monkeypatch):
    from django.db import transaction

    without_key_writer(monkeypatch)
    world.accept_shaped("rollback", compiled_payload={"name": "Rollback"})
    alias = current_tenant_db_alias()
    with pytest.raises(RuntimeError, match="abort"):
        with transaction.atomic(using=alias):
            assert identity_key.ensure_identity_keys(world.organization.id, using=alias) == 1
            raise RuntimeError("abort")
    assert stored(world) == {}
    assert identity_key.ensure_identity_keys(world.organization.id, using=alias) == 1
    assert len(stored(world)) == 1


@pytest.mark.parametrize("count", [4, 5])
def test_self_heal_checks_true_exhaustion_after_last_full_batch(world, monkeypatch, count):
    from organization_knowledge.services import KnowledgeServiceError

    without_key_writer(monkeypatch)
    for index in range(count):
        world.accept_shaped(f"boundary-{index}", compiled_payload={"name": str(index)})
    monkeypatch.setattr(identity_key, "SELF_HEAL_BATCH", 2)
    monkeypatch.setattr(identity_key, "SELF_HEAL_LIMIT", 4)
    alias = current_tenant_db_alias()
    if count == 4:
        assert identity_key.ensure_identity_keys(world.organization.id, using=alias) == 4
        assert len(stored(world)) == 4
    else:
        with pytest.raises(KnowledgeServiceError, match="more remain"):
            identity_key.ensure_identity_keys(world.organization.id, using=alias)


PRE_CHANGE = ("organization_knowledge", "0021_brain_revision_reason")
LEAF = ("organization_knowledge", "0023_backfill_accepted_identity_key")
TABLE = "organization_knowledge_acceptedknowledgeidentitykey"

def _table_exists():
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", [TABLE])
        return cursor.fetchone()[0]


def _migrate(target):
    executor = MigrationExecutor(connection)
    executor.migrate([target])
    connection.close_if_unusable_or_obsolete()


def _migrate_to_the_full_graph():
    """Reapply every migration the reverse step unapplied, in every app.

    Reversing to PRE_CHANGE also unapplies each later migration that depends on it, and
    forward to LEAF does not bring those back: the session's database must end as it began.
    """
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())
    connection.close_if_unusable_or_obsolete()


@pytest.mark.django_db(transaction=True)
@override_settings(TENANT_RLS_ENABLED=True)
def test_the_migrations_run_forward_back_and_forward_over_a_populated_table():
    """Forward, reverse, forward: the table, its backfill, RLS and trigger come and go clean.

    The accepted writes go through strict storage, so the whole case runs with
    TENANT_RLS_ENABLED, not only the fixture's setUp.
    """
    fixture = WikiFixtureMixin()
    fixture.setUp()
    try:
        accept_shapes(fixture)
        for index, leaf in enumerate(OVERFLOW_SUBJECTS):
            fixture.accept_shaped(
                f"migration-overflow-{index}",
                compiled_payload={
                    "name": "Long migration subject",
                    "subject_type": "company",
                    "subject_id": leaf,
                },
            )
        expected = stored(fixture)
        assert len(expected) == len(SHAPES) + len(OVERFLOW_SUBJECTS)
        applied = MigrationRecorder(connection).applied_migrations()
        assert LEAF in applied, "This regression requires the actual full migration graph"
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT to_regprocedure('organization_knowledge_reject_history_mutation()') IS NOT NULL"
            )
            assert cursor.fetchone()[0], "The real immutable-history function must be installed"

        _migrate(PRE_CHANGE)
        assert not _table_exists()

        _migrate(LEAF)
        assert _table_exists()
        assert stored(fixture) == expected
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = %s",
                [TABLE],
            )
            assert cursor.fetchone() == (True, True)
            cursor.execute(
                "SELECT count(*) FROM pg_trigger WHERE tgrelid = %s::regclass AND NOT tgisinternal",
                [TABLE],
            )
            assert cursor.fetchone()[0] == 1

        _migrate(PRE_CHANGE)
        assert not _table_exists()

        _migrate(LEAF)
        assert _table_exists()
        assert stored(fixture) == expected
    finally:
        _migrate_to_the_full_graph()
        fixture.tearDown()


def clone_missing_revisions(world, count, monkeypatch):
    """Real full-schema revisions; one valid seed preserves every required FK/hash field."""
    without_key_writer(monkeypatch)
    seed = world.accept_shaped("boundary-seed", compiled_payload={"name": "Boundary"})
    alias = current_tenant_db_alias()
    quote = connections[alias].ops.quote_name
    columns = [field.column for field in AcceptedKnowledgeRevision._meta.concrete_fields]
    replacements = {
        "id": "md5(%s || g::text)::uuid",
        "revision_number": "r.revision_number + g",
        "idempotency_key": "%s || g::text",
    }
    expressions = [replacements.get(name, "r." + quote(name)) for name in columns]
    prefix = uuid.uuid4().hex
    with connections[alias].cursor() as cursor:
        cursor.execute(
            'INSERT INTO "organization_knowledge_acceptedknowledgerevision" ('
            + ",".join(map(quote, columns))
            + ") SELECT "
            + ",".join(expressions)
            + ' FROM "organization_knowledge_acceptedknowledgerevision" r CROSS JOIN generate_series(1,%s) g '
            + "WHERE r.id=%s AND r.organization_id=%s",
            [prefix, prefix, count - 1, seed["accepted_revision_id"], world.organization.id],
        )
    return alias


@pytest.mark.parametrize("count", [50_000, 50_001])
def test_actual_self_heal_limit_commits_exact_boundary_and_rolls_back_overflow(
    world, monkeypatch, count
):
    from organization_knowledge.services import KnowledgeServiceError

    alias = clone_missing_revisions(world, count, monkeypatch)
    context = world.context(read=True)
    if count == 50_000:
        with sources.read_leg(context):
            assert not identity_key.missing_identity_keys(
                world.organization.id, using=alias
            ).exists()
        assert (
            AcceptedKnowledgeIdentityKey.objects.filter(organization=world.organization).count()
            == count
        )
    else:
        with pytest.raises(KnowledgeServiceError, match="more remain"):
            with sources.read_leg(context):
                raise AssertionError("a genuinely incomplete library must not be returned")
        assert (
            AcceptedKnowledgeIdentityKey.objects.filter(organization=world.organization).count()
            == 0
        )


@pytest.mark.django_db(transaction=True)
def test_actual_5000_concurrent_backfill_conflicts_do_not_omit_row_5001(world, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from django.db import transaction
    from threading import Event
    import time

    alias = clone_missing_revisions(world, 5001, monkeypatch)
    organization_id = world.organization.id
    database = connections[alias]
    worker_ready, executing_batch = Event(), Event()
    worker_pid = None

    def backfill():
        nonlocal worker_pid
        worker = connections[alias]

        def observe_batch(execute, sql, params, many, execution_context):
            if sql != BACKFILL.BACKFILL_SQL:
                return execute(sql, params, many, execution_context)
            executing_batch.set()
            try:
                return execute(sql, params, many, execution_context)
            finally:
                executing_batch.clear()

        try:
            with worker.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                worker_pid = cursor.fetchone()[0]
            worker_ready.set()
            with worker.execute_wrapper(observe_batch):
                return BACKFILL.backfill_organization(worker, organization_id)
        finally:
            worker.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic(using=alias):
            with database.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                writer_pid = cursor.fetchone()[0]
                cursor.execute(
                    'INSERT INTO "organization_knowledge_acceptedknowledgeidentitykey" '
                    "(revision_id,organization_id,identity_key,created_at) "
                    'SELECT id,organization_id,%s,now() FROM "organization_knowledge_acceptedknowledgerevision" '
                    "WHERE organization_id=%s ORDER BY id LIMIT 5000",
                    ["entity:account:boundary-seed", organization_id],
                )
            future = pool.submit(backfill)
            blocked = False
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if future.done():
                    future.result()
                    break
                if worker_ready.is_set():
                    with database.cursor() as cursor:
                        cursor.execute("SELECT pg_stat_clear_snapshot()")
                        cursor.execute(
                            "SELECT state='active' AND wait_event_type='Lock' "
                            "AND %s=ANY(pg_blocking_pids(pid)) "
                            "AND query LIKE '%%WITH batch AS (%%' FROM pg_stat_activity "
                            "WHERE datname=current_database() AND pid=%s",
                            [writer_pid, worker_pid],
                        )
                        row = cursor.fetchone()
                    blocked = bool(row and row[0] and executing_batch.is_set())
                if blocked:
                    break
                time.sleep(0.02)
            if future.done():
                future.result()
            assert blocked, "the independent backfill did not reach the real ON CONFLICT wait"
        assert future.result(timeout=20) == 1
    assert not identity_key.missing_identity_keys(organization_id, using=alias).exists()
    assert (
        AcceptedKnowledgeIdentityKey.objects.filter(organization_id=organization_id).count() == 5001
    )


def test_mixed_overflow_unicode_discovery_uses_database_order_and_exact_resume(world, monkeypatch):
    import random
    import string

    rng = random.Random(2903)
    long_key = "".join(rng.choices(string.ascii_letters + string.digits, k=9000))
    leaves = ["Zulu", "éclair", "😀" * 512, "a" + long_key, "é" + long_key, "alpha"]
    for index, leaf in enumerate(leaves + [leaves[2]]):
        world.accept_shaped(
            str(index),
            compiled_payload={"name": str(index), "subject_type": "company", "subject_id": leaf},
        )
    from datetime import timedelta
    from django.utils import timezone
    from organization_knowledge.models import KnowledgeObject

    # Short and overflow ineligible candidates cross both ordered windows.
    for index, leaf in enumerate(
        ["a0", "a" + long_key + "blocked", "é0", "é" + long_key + "blocked"]
    ):
        item = world.accept_shaped(
            f"blocked-{index}",
            compiled_payload={
                "name": "Hidden",
                "subject_type": "company",
                "subject_id": leaf,
            },
        )
        revision = AcceptedKnowledgeRevision.objects.get(id=item["accepted_revision_id"])
        source = KnowledgeObject.objects.get(
            id=revision.candidate.source_revision.knowledge_object_id
        )
        source.retention_until = timezone.now() - timedelta(seconds=1)
        source.save(update_fields=["retention_until"])
    monkeypatch.setattr(sources, "IDENTITY_CANDIDATE_BATCH", 2)
    monkeypatch.setattr(sources, "IDENTITY_CANDIDATE_BATCH_MAX", 4)
    context = world.context(read=True)
    with sources.read_leg(context):
        expected = list(
            sources.identity_rows(context)
            .order_by("_key")
            .values_list("_key", flat=True)
            .distinct()
        )
        assert walk(context) == expected
        for before, after in zip(expected, expected[1:]):
            assert sources.next_indexed_identity(context, before) == after


def test_full_django_migration_state_matches_live_identity_key_declaration():
    from django.apps import apps
    from django.db.migrations.autodetector import MigrationAutodetector
    from django.db.migrations.loader import MigrationLoader
    from django.db.migrations.state import ProjectState

    key = ("organization_knowledge", "acceptedknowledgeidentitykey")
    # --no-migrations disables every app's migration module for schema setup.
    # A connection-less loader still honors that setting: prove the empty
    # history cannot stand in for the repository's actual migration graph.
    disabled_modules = {config.label: None for config in apps.get_app_configs()}
    with override_settings(MIGRATION_MODULES=disabled_modules):
        disabled_loader = MigrationLoader(None)
        assert not disabled_loader.graph.nodes
        assert key not in disabled_loader.project_state().models
        with override_settings(MIGRATION_MODULES={}):
            loader = MigrationLoader(None)
            historical = loader.project_state()
    assert ("organization_knowledge", "0022_accepted_identity_key") in loader.graph.nodes
    # Full startup registers scoped managers. An isolated model registration
    # incorrectly suggests all_objects should be replaced by objects in0022.
    live = ProjectState.from_apps(apps)
    assert historical.models[key].managers == live.models[key].managers
    changes = MigrationAutodetector(historical, live).changes(graph=loader.graph)
    operations = [
        operation
        for migration in changes.get("organization_knowledge", [])
        for operation in migration.operations
    ]
    assert not [
        operation for operation in operations if getattr(operation, "name", "").lower() == key[1]
    ]


# The boundary proof of that same table's forced-fail-closed posture: a real
# restricted role reading and writing it on a migrated database. It stays in this
# module because it needs WikiFixtureMixin and schema only this surface's
# migrations create, and an organization_knowledge import from core_platform would
# invert the dependency. The declared-posture assertion that needs neither lives
# in core_platform at tenancy/tests/test_accepted_identity_key_rls.py.
POLICY = TABLE + "_strict_tenant_isolation"


@pytest.mark.nightly
@override_settings(TENANT_RLS_ENABLED=True)
class IdentityKeyRLSBoundaryTests(WikiFixtureMixin, TransactionTestCase):
    # This is an actual migrated-schema proof. A model-built database without
    # policies fails the preflight rather than returning a vacuous green result.
    def test_restricted_role_unbound_bound_foreign_write_and_revoked_bind(self):
        own = self.accept("rls-own", display_name="Own")
        alias = current_tenant_db_alias()
        connection = connections[alias]
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT relrowsecurity,relforcerowsecurity FROM pg_class WHERE oid=%s::regclass",
                [TABLE],
            )
            self.assertEqual(cursor.fetchone(), (True, True))
            cursor.execute(
                "SELECT qual,with_check FROM pg_policies WHERE tablename=%s AND policyname=%s",
                [TABLE, POLICY],
            )
            using, check = cursor.fetchone()
            self.assertFalse(rls.policy_predicate_is_fail_open(using))
            self.assertFalse(rls.policy_predicate_is_fail_open(check))
        role = "keyrepair_probe_" + uuid.uuid4().hex[:16]
        with non_owner_role(
            role=role,
            grants=[("SELECT, INSERT", TABLE)],
            require_policies=[(TABLE, POLICY)],
            using=alias,
        ):
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT rolsuper,rolbypassrls,rolcanlogin FROM pg_roles WHERE rolname=current_user"
                )
                self.assertEqual(cursor.fetchone(), (False, False, False))
                # Raw SELECT deliberately avoids scoped-manager filtering. Only
                # PostgreSQL and the real connection-local binder can hide rows.
                cursor.execute(f'SELECT revision_id FROM "{TABLE}"')
                self.assertEqual(cursor.fetchall(), [])
            with rls.tenant_database_unit(str(self.organization.id), using=alias):
                self.assertTrue(rls.organization_bind_is_live(connection))
                self.assertEqual(rls.organization_bind_value(connection), str(self.organization.id))
                with connection.cursor() as cursor:
                    cursor.execute(f'SELECT revision_id FROM "{TABLE}"')
                    self.assertEqual(
                        cursor.fetchall(), [(uuid.UUID(str(own["accepted_revision_id"])),)]
                    )
                from django.db import DatabaseError

                with self.assertRaises(DatabaseError) as denied, transaction.atomic(using=alias):
                    with connection.cursor() as cursor:
                        cursor.execute(
                            f'INSERT INTO "{TABLE}" (revision_id,organization_id,identity_key,created_at) VALUES (%s,%s,%s,now())',
                            [uuid.uuid4(), self.other_organization.id, "entity:account:foreign"],
                        )
                cause = denied.exception.__cause__
                self.assertEqual(
                    getattr(cause, "sqlstate", getattr(cause, "pgcode", None)), "42501"
                )
                self.assertIn("row-level security", str(denied.exception).lower())
            with connection.cursor() as cursor:
                cursor.execute(f'SELECT revision_id FROM "{TABLE}"')
                self.assertEqual(cursor.fetchall(), [])

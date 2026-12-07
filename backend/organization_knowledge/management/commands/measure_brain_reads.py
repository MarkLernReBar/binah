"""Time the Brain's read paths against a seeded scale corpus, and fail on the numbers.

This is the instrument the Brain had no way to answer "does this still answer when
the tenant has thousands of documents?" with. It measures four reads a person
actually performs, on whatever corpus ``seed_brain_scale_fixture`` built for the
same ``--seed``:

* ``catalog.first_page`` — the library list, first answer;
* ``brain.page_open`` — one page with its claims;
* ``brain.read_history`` — the revision history behind one claim (history is
  page-scoped: a claim's history *is* the history of the page that owns it);
* ``catalog.continuation`` and ``brain.second_page_open`` — the second page of
  each, so a read that is cheap only on its first answer cannot hide.

It also times the catalog's two whole-library overheads separately
(``catalog.phase.library_guard``, ``catalog.phase.fingerprint``) and reports the
residual scan time, which is what answers "which phase dominates".

WHY A MANAGEMENT COMMAND AND NOT ONLY A TEST
---------------------------------------------
The corpus is seeded once and measured many times: the point of the instrument is
to re-run it *after a change* against the same 5,000 documents. A pytest test gets
a fresh database, so it would have to re-seed on every run and could never be
compared with the previous number. The command is therefore the harness; the
``@pytest.mark.slow`` test next to it drives the same code through ``call_command``
on a small corpus, so the harness itself stays covered.

FAILING IS THE POINT
--------------------
Every sample is printed, with p50/p90/max, and the command exits non-zero when the
p90 of any measured phase exceeds ``--max-ms`` (default 1500). Today, on a large
corpus, it is expected to fail: that is the red loop. The same command after a read
fix passes without being changed, which is the ratchet.

REALISM AND LIMITS
------------------
It reads through the product service layer (``wiki_catalog.catalog``,
``brain_reads.read_accepted_page``, ``brain_reads.accepted_page_history``) with a
read-only context, inside the tenant scope, and it never writes product data —
except the access receipts the read path itself records, which are part of the
measured work. It does not measure HTTP transport, browser render or a real
tenant's RLS policy cost; see the runbook note printed at the end of each run.

Local databases only, like the seeder: it refuses a non-local host unless
``--force``.

Usage::

    python manage.py measure_brain_reads --max-ms 1500
    python manage.py measure_brain_reads --org demo --seed 7 --repeat 1 --json
"""

from __future__ import annotations

import json
import time
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import connections

from organization_knowledge import brain_reads, scale_fixture, wiki, wiki_catalog
from organization_knowledge.wiki_catalog_graph import LIBRARY_GRAPH_LIMIT, library_graph
from organization_knowledge.models import BrainPage
from organization_knowledge.services import READ_PERMISSION, KnowledgeRequestContext
from organization_knowledge.wiki_catalog_contracts import CatalogQuery
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id
from tenancy.rls import tenant_database_unit_if_unbound

#: Phases whose own duration is checked against ``--max-ms``.
MEASURED_PHASES = (
    "catalog.first_page",
    "graph.library",
    "links.backlinks",
    "catalog.continuation",
    "catalog.phase.library_guard",
    "catalog.phase.fingerprint",
    "brain.page_open",
    "brain.second_page_open",
    "brain.read_history",
)


def _milliseconds(started: float) -> float:
    return (time.monotonic() - started) * 1000.0


class _StatementCounter:
    """Count the SQL statements one phase issues, whatever ``DEBUG`` is set to.

    A phase's duration says it is slow; this says whether it is slow per statement
    (database) or per statement count (an N+1 in the read). The catalog is the
    interesting one: a whole-library answer that issues hundreds of statements per
    entry is the shape this instrument exists to expose.
    """

    def __init__(self) -> None:
        self.count = 0
        self.seconds = 0.0

    def __call__(self, execute, sql, params, many, context):
        self.count += 1
        started = time.monotonic()
        try:
            return execute(sql, params, many, context)
        finally:
            self.seconds += time.monotonic() - started


class Command(BaseCommand):
    help = (
        "Time catalog, page-open and history reads against a seeded Brain scale "
        "corpus; print every sample and fail when a p90 exceeds --max-ms."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("--org", default="demo", help="organization slug (default: demo)")
        parser.add_argument("--seed", type=int, default=1, help="corpus identity (default: 1)")
        parser.add_argument(
            "--corpus",
            default="scale",
            help=(
                "which seeded corpus to measure: 'scale' is the labelled synthetic "
                "fixture; anything else is a corpus slug naming "
                "fixtures/corpora/<slug>.json, whose real corpus is written by "
                "seed_client_corpus (default: scale)"
            ),
        )
        parser.add_argument(
            "--max-ms",
            type=float,
            default=1500.0,
            help="p90 ceiling per phase in milliseconds (default: 1500)",
        )
        parser.add_argument("--repeat", type=int, default=5, help="samples per phase (default: 5)")
        parser.add_argument("--limit", type=int, default=50, help="catalog page size (default: 50)")
        parser.add_argument(
            "--actor",
            default="",
            help="admin username to read as (default: first admin, else a system principal)",
        )
        parser.add_argument(
            "--json", action="store_true", help="also print the report as one JSON object"
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="allow a non-local database (throwaway databases only)",
        )

    def handle(self, *args, **options):
        self._validate(options)
        names = scale_fixture.CorpusNames.for_seed(options["seed"])
        corpus_kind = options.get("corpus") or "scale"
        if corpus_kind != "scale":
            from organization_knowledge import client_corpus
            from organization_knowledge.corpus_spec import CorpusSpecError, load_corpus_spec

            try:
                self.spec = load_corpus_spec(corpus_kind)
            except CorpusSpecError as exc:
                raise CommandError(str(exc)) from exc
            slug_prefix = client_corpus.corpus_slug_prefix(options["seed"], self.spec)
            publisher_key = self.spec.publisher_key
            seed_command = (
                f"manage.py seed_client_corpus --org {options['org']} "
                f"--corpus {self.spec.corpus} --pages 500 --seed {options['seed']} "
                "--apply --diff-hash <dry-run hash>"
            )
        else:
            slug_prefix = names.prefix
            publisher_key = scale_fixture.PUBLISHER_KEY
            seed_command = (
                f"manage.py seed_brain_scale_fixture --org {options['org']} --seed {names.seed}"
            )
        organization = scale_fixture.resolve_organization(options["org"])
        set_current_organization_id(organization.id)
        # Measure the connection the tenant's reads actually resolve to: the bare
        # `django.db.connection` proxy would count statements on whichever database
        # the router happens to point at, which is exactly the routing question the
        # bare-connection rule exists to keep visible.
        db_alias = current_tenant_db_alias()
        try:
            # A deployed cell refuses an org-scoped statement on a connection with no
            # ``app.org_id`` bind (TENANT_ORG_READ_TRIPWIRE=refuse).
            # ``set_current_organization_id`` only sets the Python-side context; the BIND
            # is what makes the statement legal, and ``_corpus_pages`` is the first
            # org-scoped read this command issues. Measured on staging 2026-10-25: the
            # corpus measurement raised UnboundOrgReadError from this exact query and the
            # task exited 1 before timing a single read, so a deployed cell could not
            # measure the corpus it had just been able to seed. ``if_unbound`` keeps a
            # caller's own matching bind, so nesting stays correct.
            with tenant_database_unit_if_unbound(str(organization.id), using=db_alias):
                slugs = self._corpus_pages(organization, slug_prefix)
                if not slugs:
                    raise CommandError(
                        f"no pages for corpus {corpus_kind!r} seed {names.seed} in organization "
                        f"{organization.slug!r}; run `{seed_command}` first"
                    )
                context, reader = self._read_context(organization, options["actor"])
                corpus = self._corpus_counts(organization, slug_prefix, publisher_key)
                corpus["kind"] = corpus_kind
                report = self._measure(
                    context, slugs=slugs, options=options, db_alias=db_alias
                )
        finally:
            clear_current_organization()

        report["corpus"] = corpus
        report["reader"] = reader
        report["environment"] = scale_fixture.environment_note()
        report["max_ms"] = options["max_ms"]
        breaches = self._print(report)
        if options["json"]:
            self.stdout.write(json.dumps(report, sort_keys=True))
        if breaches:
            raise CommandError(
                "p90 over %g ms: %s"
                % (
                    options["max_ms"],
                    ", ".join(f"{row['phase']} p90={row['p90_ms']:.0f}ms" for row in breaches),
                )
            )
        return None

    # -- validation and setup ---------------------------------------------

    def _validate(self, options: dict[str, Any]) -> None:
        if options["repeat"] < 1:
            raise CommandError("--repeat must be at least 1")
        if options["max_ms"] <= 0:
            raise CommandError("--max-ms must be positive")
        if not 1 <= options["limit"] <= 100:
            raise CommandError("--limit must be between 1 and 100")
        try:
            scale_fixture.assert_local_database(force=options["force"])
        except scale_fixture.ScaleFixtureRefused as exc:
            raise CommandError(str(exc)) from exc

    def _corpus_pages(self, organization, prefix: str) -> list[str]:
        return list(
            BrainPage.all_objects.filter(
                organization_id=organization.id,
                slug__startswith=prefix,
                status=BrainPage.Status.ACCEPTED,
            )
            .order_by("slug")
            .values_list("slug", flat=True)
        )

    def _corpus_counts(
        self, organization, prefix: str, publisher_key: str
    ) -> dict[str, int]:
        from organization_knowledge.models import (
            AcceptedKnowledgeProjection,
            AcceptedKnowledgeRelationship,
            BrainClaim,
            BrainPageRevision,
        )

        pages = BrainPage.all_objects.filter(
            organization_id=organization.id, slug__startswith=prefix
        )
        return {
            "pages": pages.count(),
            "claims": BrainClaim.all_objects.filter(
                organization_id=organization.id, page__slug__startswith=prefix
            ).count(),
            "page_revisions": BrainPageRevision.all_objects.filter(
                organization_id=organization.id, page__slug__startswith=prefix
            ).count(),
            "documents": AcceptedKnowledgeProjection.all_objects.filter(
                organization_id=organization.id,
                publisher_key=publisher_key,
                status=AcceptedKnowledgeProjection.Status.ACTIVE,
            ).count(),
            "relationships": AcceptedKnowledgeRelationship.all_objects.filter(
                organization_id=organization.id
            ).count(),
        }

    def _read_context(self, organization, username: str) -> tuple[KnowledgeRequestContext, str]:
        """A read-only context, preferring a real administrator's membership grants."""

        note = ""
        actor = None
        if username:
            actor = scale_fixture.resolve_admin_actor(organization, username=username)
        else:
            try:
                actor = scale_fixture.resolve_admin_actor(organization)
            except scale_fixture.ScaleFixtureRefused:
                note = "no admin user; read as a system principal with no access grants"
        if actor is not None:
            from organization_knowledge.access_grants import effective_access_grants

            reader = scale_fixture.actor_id(actor)
            context = KnowledgeRequestContext._build(
                organization=organization,
                actor_id=reader,
                permission_scope=(READ_PERMISSION,),
                purpose="Brain scale read measurement",
                request_id="brain-scale:measure",
                access_grants=effective_access_grants(organization=organization, actor=actor),
            )
            return context, reader
        reader = "system:brain-scale-measure"
        context = KnowledgeRequestContext.from_system_principal(
            organization=organization,
            actor_id=reader,
            permission_scope=(READ_PERMISSION,),
            purpose="Brain scale read measurement",
            request_id="brain-scale:measure",
            system_actor_reason="measure the Brain read paths on a local fixture corpus",
        )
        return context, f"{reader} ({note})"

    # -- measurement ------------------------------------------------------

    def _measure(
        self,
        context: KnowledgeRequestContext,
        *,
        slugs: list[str],
        options: dict[str, Any],
        db_alias: str,
    ) -> dict[str, Any]:
        repeat = options["repeat"]
        limit = options["limit"]
        query = CatalogQuery(limit=limit)

        page_slug = slugs[0]
        second_slug = slugs[1] if len(slugs) > 1 else slugs[0]
        # Backlinks are read on the subject that actually has inbound edges, chosen
        # from the stored relationships rather than assumed. In a real client corpus
        # corpus that is a concept or metro page; picking a page with only outgoing
        # edges would time an empty answer and report it as a backlink cost.
        backlink_subject = self._backlink_subject(context)
        backlink_rows: list[int] = []

        def timed_backlinks():
            answer = wiki.wiki_backlinks(context, subject_key=backlink_subject)
            backlink_rows.append(len(answer.get("backlinks") or answer.get("items") or []))
            return answer

        samples: dict[str, list[float]] = {phase: [] for phase in MEASURED_PHASES}
        statements: dict[str, list[int]] = {phase: [] for phase in MEASURED_PHASES}
        db_seconds: dict[str, list[float]] = {phase: [] for phase in MEASURED_PHASES}
        notes: list[str] = []
        last_answer: dict[str, Any] = {}
        continuation_cursors = 0

        def timed(phase: str, call):
            counter = _StatementCounter()
            started = time.monotonic()
            with connections[db_alias].execute_wrapper(counter):
                result = call()
            samples[phase].append(_milliseconds(started))
            statements[phase].append(counter.count)
            db_seconds[phase].append(counter.seconds * 1000.0)
            return result

        for _ in range(repeat):
            first = timed("catalog.first_page", lambda: wiki_catalog.catalog(context, query))
            last_answer = {
                "entries": len(first.entries),
                "entries_stop": first.answer_bound.entries_stop,
                "elapsed_seconds": round(first.answer_bound.elapsed_seconds, 3),
                "overhead_seconds": round(first.answer_bound.overhead_seconds, 3),
                "closing_check": first.answer_bound.closing_check,
                "complete": first.pagination.complete,
            }
            if first.pagination.next_cursor:
                cursor = first.pagination.next_cursor
                timed(
                    "catalog.continuation",
                    lambda: wiki_catalog.catalog(context, query, cursor=cursor),
                )
                continuation_cursors += 1

        for _ in range(repeat):
            timed(
                "catalog.phase.library_guard", lambda: wiki_catalog.library_physical_guard(context)
            )
            timed("catalog.phase.fingerprint", lambda: wiki_catalog.fingerprint(context))
            timed(
                "brain.page_open",
                lambda: brain_reads.read_accepted_page(context, slug=page_slug),
            )
            timed(
                "brain.second_page_open",
                lambda: brain_reads.read_accepted_page(context, slug=second_slug),
            )
            timed(
                "brain.read_history",
                lambda: brain_reads.accepted_page_history(context, slug=page_slug),
            )
            if backlink_subject:
                timed("links.backlinks", timed_backlinks)
            # The library graph and the backlinks are the two reads whose budget is
            # a product promise rather than a list answer: the reader's graph batch
            # gets 20 s (useCompanyBrainLibraryGraph) and the backlink panel is what
            # makes a page navigable at all. A corpus with no edges times them at
            # zero useful work, so an empty answer is reported, never silently
            # treated as a fast one.
            timed("graph.library", lambda: library_graph(context, limit=LIBRARY_GRAPH_LIMIT))

        if not backlink_subject:
            notes.append(
                "the corpus has no accepted relationship with an inbound edge, so no "
                "backlink read was timed"
            )
        if backlink_rows and not any(backlink_rows):
            notes.append(
                "the backlink read returned no rows for the sampled address, so its "
                "duration measures an empty answer, not a page with inbound edges"
            )
        if not continuation_cursors:
            notes.append(
                "the first catalog answer completed the whole library, so there was no "
                "continuation to time at this corpus size"
            )
        rows = []
        for phase, values in samples.items():
            if not values:
                continue
            row = scale_fixture.summarize(phase, values)
            counts = statements[phase]
            row["statements_p50"] = sorted(counts)[len(counts) // 2] if counts else 0
            row["db_ms_p50"] = round(scale_fixture.percentile(db_seconds[phase], 0.5), 1)
            rows.append(row)
        derived = self._derived_scan(rows)
        return {
            "seed": options["seed"],
            "page_slug": page_slug,
            "second_page_slug": second_slug,
            "catalog_answer": last_answer,
            "phases": rows,
            "derived": derived,
            "notes": notes,
        }

    @staticmethod
    def _backlink_subject(context) -> str:
        """The subject with the most inbound edges, or "" when the corpus has none."""

        from django.db.models import Count

        from organization_knowledge.models import KnowledgeGraphEdge

        # Address the subject the way the product does: the snapshot node's own
        # ``subject_key``. A projection ``subject_ref`` is not a wiki address, and
        # passing one raises "wiki subject not found" instead of measuring.
        row = (
            KnowledgeGraphEdge.all_objects.filter(organization_id=context.organization_id)
            .values("target_node__subject_key")
            .annotate(inbound=Count("id"))
            .order_by("-inbound", "target_node__subject_key")
            .first()
        )
        if not row:
            return ""
        return str(row["target_node__subject_key"] or "")

    @staticmethod
    def _derived_scan(rows: list[dict[str, Any]]) -> dict[str, Any]:
        """What the catalog spent scanning, as measured-minus-measured.

        Derived and labelled as such: the answer's own `overhead_seconds` covers the
        same opening work the two overhead phases time directly, so the residual is a
        difference of two instrument readings, not an independently verified figure.
        """

        by_phase = {str(row["phase"]): row for row in rows}
        first = by_phase.get("catalog.first_page")
        guard = by_phase.get("catalog.phase.library_guard")
        fingerprint = by_phase.get("catalog.phase.fingerprint")
        if not (first and guard and fingerprint):
            return {}
        residual = float(first["p50_ms"]) - float(guard["p50_ms"]) - float(fingerprint["p50_ms"])
        return {
            "phase": "catalog.phase.scan (derived)",
            "derived_from": "catalog.first_page p50 - library_guard p50 - fingerprint p50",
            "p50_ms": round(max(residual, 0.0), 1),
        }

    # -- reporting --------------------------------------------------------

    def _print(self, report: dict[str, Any]) -> list[dict[str, Any]]:
        corpus = report["corpus"]
        self.stdout.write(
            "Brain read measurement — org seed=%d, %d pages, %d claims, %d documents (%s)"
            % (
                report["seed"],
                corpus["pages"],
                corpus["claims"],
                corpus["documents"],
                report["environment"],
            )
        )
        self.stdout.write("  reader: %s" % report["reader"])
        self.stdout.write(
            "  %-30s %4s %9s %9s %9s %7s %9s  %s"
            % ("phase", "n", "p50 ms", "p90 ms", "max ms", "stmts", "db ms", "verdict")
        )
        breaches: list[dict[str, Any]] = []
        for row in report["phases"]:
            failed = float(row["p90_ms"]) > float(report["max_ms"])
            if failed:
                breaches.append(row)
            self.stdout.write(
                "  %-30s %4d %9.1f %9.1f %9.1f %7d %9.1f  %s"
                % (
                    row["phase"],
                    row["count"],
                    row["p50_ms"],
                    row["p90_ms"],
                    row["max_ms"],
                    row.get("statements_p50", 0),
                    row.get("db_ms_p50", 0.0),
                    "RED (p90 over %.0f ms)" % report["max_ms"] if failed else "ok",
                )
            )
        derived = report.get("derived") or {}
        if derived:
            self.stdout.write(
                "  %-30s %4s %9.1f %9s %9s %7s %9s  derived"
                % (derived["phase"], "-", derived["p50_ms"], "-", "-", "-", "-")
            )
            self.stdout.write("      (= %s)" % derived["derived_from"])
        answer = report.get("catalog_answer") or {}
        if answer:
            self.stdout.write(
                "  catalog answer: entries=%s stop=%s complete=%s elapsed=%.2fs "
                "overhead=%.2fs closing=%s"
                % (
                    answer["entries"],
                    answer["entries_stop"],
                    answer["complete"],
                    answer["elapsed_seconds"],
                    answer["overhead_seconds"],
                    answer["closing_check"],
                )
            )
        for note in report.get("notes") or []:
            self.stdout.write("  note: %s" % note)
        self.stdout.write(
            "  limits: service-layer timings in this process on this host's database; "
            "HTTP transport, browser paint and tenant RLS policy cost are not included."
        )
        if breaches:
            self.stdout.write(
                self.style.ERROR(
                    "  FAIL: %d phase(s) over %.0f ms p90 — %s"
                    % (
                        len(breaches),
                        report["max_ms"],
                        ", ".join("%s %.0f ms" % (row["phase"], row["p90_ms"]) for row in breaches),
                    )
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS("  PASS: every phase p90 within %.0f ms" % report["max_ms"])
            )
        return breaches

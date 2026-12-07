"""Seed a local, labelled Brain fixture corpus large enough to measure.

Why this exists: the Brain's read cost question ("does this still answer when the
tenant has thousands of documents?") could not be reproduced, so every change was
argued rather than measured. This command builds the load.

WHAT IT WRITES
--------------
* ``--documents`` accepted-knowledge documents (intake revision, candidate,
  accepted projection + revision) — the population the catalog's identity phase
  and the library-version guard walk.
* ``--pages`` native Brain pages, each with ``--claims-per-page`` accepted claims,
  one accepted revision and one review decision per claim — the population a
  person opens, lists and reads history for.

Both counts default to the same number, so "a 5,000-document Brain" means 5,000 of
each. They are separate populations on purpose: a source-backed page has no
readable history, so projections alone cannot measure ``Read history``.

HOW IT WRITES
-------------
The first ``--service-sample`` rows of each population go through the real service
layer (``services.publish`` -> ``derivation.compile_candidate`` ->
``lifecycle.publish_accepted``; ``brain_review.propose_page`` ->
``proposal_preview`` -> ``accept``). The rest are ``bulk_create``d with the row
shape those paths produced, because the service layer costs about 1.4 s per
document here and 5,000 of them would take two hours. Every bulk row is labelled a
FIXTURE: the ``fixture_brain_scale`` provider key, the
``fixture-scale-<seed token>-`` slug prefix, ``author_ref``
``fixture:brain_scale`` and a ``{"fixture": "brain_scale"}`` metadata stamp.

The bulk path is not trusted: ``_verify`` re-reads a sample of both populations
through the product read paths and fails the command when a row is invisible. A
fixture that silently drops out of the read path would make every later
measurement wrong while still looking green.

SAFETY AND IDEMPOTENCY
----------------------
* Refuses a non-local database host unless ``--force``.
* Idempotent per ``--seed``: the seed names the corpus, and existing slugs and
  idempotency keys are skipped, so a re-run adds nothing. A different ``--seed``
  is a different corpus and is added alongside.
* Refuses a non-``DEBUG`` database unless ``--force``: this is dev tooling.

Usage::

    python manage.py seed_brain_scale_fixture --pages 5000
    python manage.py seed_brain_scale_fixture --org demo --pages 200 --claims-per-page 4
"""

from __future__ import annotations

import json
import time
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Case, Value, When
from django.utils import timezone

from organization_knowledge import brain_review, scale_fixture
from organization_knowledge.derivation import compile_candidate
from organization_knowledge.graph_snapshot import build_snapshot
from organization_knowledge.lifecycle import publish_accepted
from organization_knowledge.models import (
    AcceptedKnowledgeProjection,
    AcceptedKnowledgeRevision,
    BrainClaim,
    BrainPage,
    BrainPageRevision,
    BrainReviewDecision,
    KnowledgeCandidate,
    KnowledgeEvidence,
    KnowledgeObject,
    KnowledgeRevision,
)
from organization_knowledge.registries import (
    AcceptanceAuthorityContract,
    AcceptedPublisherContract,
    ClaimTypeContract,
    OrganizationKnowledgeRegistry,
    OrganizationRegistryConfiguration,
    RegistryContribution,
)
from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeRequestContext,
    publish,
)
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id

BATCH_SIZE = 1000


def _registry(
    organization_id: str,
) -> tuple[OrganizationKnowledgeRegistry, OrganizationRegistryConfiguration]:
    registry = OrganizationKnowledgeRegistry()
    registry.register(
        RegistryContribution(
            claim_types=(
                ClaimTypeContract(scale_fixture.CLAIM_TYPE, "v1", "low", "organization_knowledge"),
            ),
            authorities=(
                AcceptanceAuthorityContract(
                    scale_fixture.AUTHORITY_KEY,
                    "v1",
                    "deterministic_policy",
                    "organization_knowledge",
                    (scale_fixture.CLAIM_TYPE,),
                ),
            ),
            publishers=(
                AcceptedPublisherContract(
                    scale_fixture.PUBLISHER_KEY,
                    "v1",
                    "organization_knowledge",
                    (scale_fixture.CLAIM_TYPE,),
                    (scale_fixture.AUTHORITY_KEY,),
                    "v1",
                ),
            ),
        )
    )
    configuration = OrganizationRegistryConfiguration(
        organization_id=organization_id,
        publisher_keys=(scale_fixture.PUBLISHER_KEY,),
        authority_keys=(scale_fixture.AUTHORITY_KEY,),
        version_pins=(
            (scale_fixture.PUBLISHER_KEY, "v1"),
            (scale_fixture.AUTHORITY_KEY, "v1"),
        ),
    )
    return registry, configuration


def _compiler(request: dict[str, Any]) -> dict[str, Any]:
    return {
        "claim_type": scale_fixture.CLAIM_TYPE,
        "subject_ref": request["source_ref"],
        "payload": dict(request["payload"]),
        "epistemic_class": "observed",
        "derivation": {"rule": "brain_scale_fixture_v1"},
    }


class Command(BaseCommand):
    help = (
        "Seed a labelled, idempotent local Brain corpus large enough to measure "
        "catalog, page and history read cost. Local databases only."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("--org", default="demo", help="organization slug (default: demo)")
        parser.add_argument(
            "--pages", type=int, default=5000, help="native Brain pages (default: 5000)"
        )
        parser.add_argument(
            "--claims-per-page", type=int, default=3, help="accepted claims per page (default: 3)"
        )
        parser.add_argument(
            "--documents",
            type=int,
            default=None,
            help="accepted-knowledge documents (default: same as --pages)",
        )
        parser.add_argument("--seed", type=int, default=1, help="corpus identity (default: 1)")
        parser.add_argument(
            "--service-sample",
            type=int,
            default=3,
            help="rows written through the real service layer per population (default: 3)",
        )
        parser.add_argument(
            "--actor",
            default="",
            help="admin username whose identity accepts the native sample (default: first admin)",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="allow a non-local or non-debug database (throwaway databases only)",
        )
        parser.add_argument(
            "--json", action="store_true", help="also print the receipt as one JSON object"
        )

    def handle(self, *args, **options):
        started = time.monotonic()
        # ``--documents`` defaults to the page count. Resolve it before validation,
        # which compares the two counts and cannot compare a None.
        if options["documents"] is None:
            options["documents"] = options["pages"]
        self._validate(options)
        names = scale_fixture.CorpusNames.for_seed(options["seed"])
        documents = options["documents"]

        organization = scale_fixture.resolve_organization(options["org"])
        set_current_organization_id(organization.id)
        try:
            counts = self._seed(
                organization=organization,
                names=names,
                pages=options["pages"],
                claims_per_page=options["claims_per_page"],
                documents=documents,
                service_sample=options["service_sample"],
                actor_username=options["actor"],
            )
            # A corpus with no graph snapshot is not readable: ``wiki_page``
            # resolves a bare key through the serving snapshot, and ``wiki/index``
            # and ``wiki_backlinks`` both refuse with "knowledge graph snapshot not
            # found". Seeding rows without building that snapshot therefore produces
            # a Brain that answers nothing while every row exists -- measured on a
            # 5,000-page corpus, where the page rendered an empty article shell and
            # 5,000 accepted pages were unreachable. The build is cheap relative to
            # the seed (2.0 s for 5,000 pages) and is what makes the corpus readable.
            # ``now``, never a UTC day boundary: ``build_snapshot`` refuses a midnight
            # ``as_of`` exactly as ``rebuild_knowledge_snapshot`` guards it, because a
            # boundary instant replays a cached build. The build instant belongs in
            # the request id: the replay guard refuses a reused request id whose
            # request hash (which carries ``as_of``) differs, so a stable id here
            # would make the second run of an identical seed fail instead of build.
            as_of = timezone.now()
            snapshot = build_snapshot(
                self._system_context(
                    organization, names.token, f"snapshot-{as_of.isoformat()}"
                ),
                as_of=as_of,
            )
            verified = self._verify(
                organization, names, pages=options["pages"], documents=documents
            )
        finally:
            clear_current_organization()

        elapsed = time.monotonic() - started
        totals = self._totals(organization, names)
        receipt = {
            "status": "seeded",
            "seed": names.seed,
            "token": names.token,
            "organization": organization.slug,
            "written": counts,
            "totals": totals,
            "verified": verified,
            "snapshot": {
                "snapshot_id": snapshot.get("snapshot_id"),
                "node_count": snapshot.get("node_count"),
                "edge_count": snapshot.get("edge_count"),
            },
            "elapsed_seconds": round(elapsed, 1),
        }
        self.stdout.write(
            "seeded corpus seed=%d token=%s org=%s (%s)"
            % (names.seed, names.token, organization.slug, scale_fixture.environment_note())
        )
        self.stdout.write(
            "  written now   : %d pages, %d claims, %d documents (%d via service layer)"
            % (
                counts["pages_created"],
                counts["claims_created"],
                counts["documents_created"],
                counts["service_rows"],
            )
        )
        self.stdout.write(
            "  already there : %d pages, %d documents (idempotent re-run)"
            % (counts["pages_skipped"], counts["documents_skipped"])
        )
        self.stdout.write(
            "  corpus totals : %d pages, %d claims, %d documents"
            % (totals["pages"], totals["claims"], totals["documents"])
        )
        self.stdout.write(
            "  verified reads: %d sampled reads, %s" % (verified["reads"], verified["detail"])
        )
        self.stdout.write("  elapsed       : %.1f s" % elapsed)
        if options["json"]:
            self.stdout.write(json.dumps(receipt, sort_keys=True))
        return None

    # -- validation -------------------------------------------------------

    def _validate(self, options: dict[str, Any]) -> None:
        if options["pages"] < 0 or options["documents"] < 0:
            raise CommandError("--pages and --documents must not be negative")
        if options["claims_per_page"] < 1:
            raise CommandError("--claims-per-page must be at least 1")
        if options["service_sample"] < 0:
            raise CommandError("--service-sample must not be negative")
        if not settings.DEBUG and not options["force"]:
            raise CommandError(
                "DEBUG is false for this database; this is dev fixture tooling. "
                "Pass --force only for a throwaway database you own."
            )
        try:
            scale_fixture.assert_local_database(force=options["force"])
        except scale_fixture.ScaleFixtureRefused as exc:
            raise CommandError(str(exc)) from exc

    # -- seeding ----------------------------------------------------------

    def _seed(
        self,
        *,
        organization,
        names: scale_fixture.CorpusNames,
        pages: int,
        claims_per_page: int,
        documents: int,
        service_sample: int,
        actor_username: str,
    ) -> dict[str, int]:
        counts = {
            "pages_created": 0,
            "claims_created": 0,
            "documents_created": 0,
            "pages_skipped": 0,
            "documents_skipped": 0,
            "service_rows": 0,
        }
        existing = scale_fixture.existing_page_slugs(organization.id, names.prefix)
        page_entries = scale_fixture.corpus_entries(names, pages)
        missing_pages = scale_fixture.missing_indexes(page_entries, existing)
        counts["pages_skipped"] = len(page_entries) - len(missing_pages)

        document_present = self._existing_document_indexes(organization, names, documents)
        missing_documents = [index for index in range(documents) if index not in document_present]
        counts["documents_skipped"] = documents - len(missing_documents)

        sample_pages = [entry for entry in missing_pages if entry.index < service_sample]
        bulk_pages = [entry for entry in missing_pages if entry.index >= service_sample]
        sample_documents = [index for index in missing_documents if index < service_sample]
        bulk_documents = [index for index in missing_documents if index >= service_sample]

        if sample_pages or sample_documents:
            counts["service_rows"] = len(sample_pages) + len(sample_documents)
            actor = scale_fixture.resolve_admin_actor(organization, username=actor_username)
            registry, configuration = _registry(str(organization.id))
            self._seed_service_sample(
                organization=organization,
                names=names,
                actor=actor,
                registry=registry,
                configuration=configuration,
                pages=sample_pages,
                claims_per_page=claims_per_page,
                documents=sample_documents,
            )
            counts["pages_created"] += len(sample_pages)
            counts["claims_created"] += len(sample_pages) * claims_per_page
            counts["documents_created"] += len(sample_documents)

        if bulk_pages:
            created = self._bulk_pages(
                organization=organization,
                names=names,
                entries=bulk_pages,
                claims_per_page=claims_per_page,
            )
            counts["pages_created"] += created
            counts["claims_created"] += created * claims_per_page
        if bulk_documents:
            created = self._bulk_documents(
                organization=organization, names=names, indexes=bulk_documents
            )
            counts["documents_created"] += created
        return counts

    @staticmethod
    def _existing_document_indexes(
        organization, names: scale_fixture.CorpusNames, documents: int
    ) -> set[int]:
        present: set[int] = set()
        if documents <= 0:
            return present
        rows = AcceptedKnowledgeProjection.all_objects.filter(
            organization_id=organization.id,
            publisher_key=scale_fixture.PUBLISHER_KEY,
            object_type=scale_fixture.OBJECT_TYPE,
            status=AcceptedKnowledgeProjection.Status.ACTIVE,
        ).values_list("subject_ref", flat=True)
        prefix = f"fixture-scale:{names.token}:doc:"
        for subject_ref in rows:
            if not subject_ref.startswith(prefix):
                continue
            try:
                present.add(int(subject_ref[len(prefix) :]))
            except ValueError:
                continue
        return present

    def _seed_service_sample(
        self,
        *,
        organization,
        names: scale_fixture.CorpusNames,
        actor,
        registry,
        configuration,
        pages: list[scale_fixture.ScaleEntry],
        claims_per_page: int,
        documents: list[int],
    ) -> None:
        """The calibration rows: real lifecycle writes, deterministic idempotency keys."""

        alias = current_tenant_db_alias()
        for index in documents:
            with transaction.atomic(using=alias):
                intake = publish(
                    self._system_context(organization, names.token, f"publish-{index}"),
                    provider_key=scale_fixture.PROVIDER_KEY,
                    object_type=scale_fixture.OBJECT_TYPE,
                    source_ref=names.document_source_ref(index),
                    payload=self._document_payload(names, index),
                    observed_at=scale_fixture.observed_at(),
                    idempotency_key=f"{names.prefix}publish:{index:06d}",
                    receipt_metadata=scale_fixture.fixture_metadata(names.token),
                )
                candidate = compile_candidate(
                    self._system_context(organization, names.token, f"compile-{index}"),
                    source_revision_id=intake["revision_id"],
                    compiler_key=scale_fixture.COMPILER_KEY,
                    compiler_version="v1",
                    compiler_kind="deterministic",
                    compiler=_compiler,
                    idempotency_key=f"{names.prefix}compile:{index:06d}",
                )
                publish_accepted(
                    self._system_context(organization, names.token, f"accept-{index}"),
                    registry=registry,
                    configuration=configuration,
                    candidate_id=candidate["candidate_id"],
                    publisher_key=scale_fixture.PUBLISHER_KEY,
                    authority_key=scale_fixture.AUTHORITY_KEY,
                    object_type=scale_fixture.OBJECT_TYPE,
                    idempotency_key=f"{names.prefix}accepted:{index:06d}",
                    effective_at=scale_fixture.observed_at(),
                    as_of=scale_fixture.observed_at(),
                )
        for entry in pages:
            claims = self._claim_inputs(names, entry.index, claims_per_page)
            with transaction.atomic(using=alias):
                proposed = brain_review.propose_page(
                    self._person_context(
                        organization, actor, names.token, f"propose-{entry.index}", write=True
                    ),
                    page_type="company",
                    title=self._page_title(entry.index),
                    slug=entry.page_slug,
                    body=self._page_body(entry.index),
                    as_of=scale_fixture.observed_at(),
                    author_kind=BrainPage.AuthorKind.MEMBER,
                    author_ref=scale_fixture.AUTHOR_REF,
                    claims=claims,
                )
            preview = brain_review.proposal_preview(
                self._person_context(
                    organization, actor, names.token, f"preview-{entry.index}", write=False
                ),
                page_id=proposed["page_id"],
                reviewer_role="superadmin",
            )
            with transaction.atomic(using=alias):
                brain_review.accept(
                    self._person_context(
                        organization, actor, names.token, f"accept-{entry.index}", write=True
                    ),
                    page_id=proposed["page_id"],
                    reviewer_role="superadmin",
                    preview_token=preview["preview_token"],
                    base_version=preview["base"]["version"],
                )

    # -- bulk fixture rows ------------------------------------------------

    def _bulk_pages(
        self,
        *,
        organization,
        names: scale_fixture.CorpusNames,
        entries: list[scale_fixture.ScaleEntry],
        claims_per_page: int,
    ) -> int:
        alias = current_tenant_db_alias()
        created = 0
        for start in range(0, len(entries), BATCH_SIZE):
            batch = entries[start : start + BATCH_SIZE]
            page_rows, claim_rows, revision_rows, decision_rows = [], [], [], []
            for entry in batch:
                page_id = scale_fixture.deterministic_uuid("page", names.token, entry.index)
                revision_id = scale_fixture.deterministic_uuid(
                    "page-revision", names.token, entry.index
                )
                claims = self._claim_inputs(names, entry.index, claims_per_page)
                page_rows.append(
                    BrainPage(
                        id=page_id,
                        organization_id=organization.id,
                        page_type="company",
                        title=self._page_title(entry.index),
                        slug=entry.page_slug,
                        body=self._page_body(entry.index),
                        status=BrainPage.Status.ACCEPTED,
                        as_of=scale_fixture.observed_at(),
                        author_kind=BrainPage.AuthorKind.MEMBER,
                        author_ref=scale_fixture.AUTHOR_REF,
                        folder="",
                    )
                )
                frozen = []
                for ordinal, claim in enumerate(claims):
                    claim_id = scale_fixture.deterministic_uuid(
                        "page-claim", names.token, entry.index, ordinal
                    )
                    claim_rows.append(
                        BrainClaim(
                            id=claim_id,
                            organization_id=organization.id,
                            page_id=page_id,
                            text=claim["text"],
                            source_ref=claim["source_ref"],
                            observed_at=claim["observed_at"],
                            confidence=claim["confidence"],
                            status=BrainClaim.Status.ACCEPTED,
                        )
                    )
                    frozen.append(
                        {
                            "id": str(claim_id),
                            "text": claim["text"],
                            "source_ref": claim["source_ref"],
                            "observed_at": claim["observed_at"].isoformat(),
                            "confidence": claim["confidence"],
                        }
                    )
                    decision_rows.append(
                        BrainReviewDecision(
                            organization_id=organization.id,
                            page_id=page_id,
                            claim_id=claim_id,
                            outcome=BrainReviewDecision.Outcome.ACCEPTED,
                            actor_id=scale_fixture.AUTHOR_REF,
                            revision_id=revision_id,
                        )
                    )
                revision_rows.append(
                    BrainPageRevision(
                        id=revision_id,
                        organization_id=organization.id,
                        page_id=page_id,
                        version=1,
                        page_type="company",
                        title=self._page_title(entry.index),
                        body=self._page_body(entry.index),
                        as_of=scale_fixture.observed_at(),
                        claims=frozen,
                        accepted_by=scale_fixture.AUTHOR_REF,
                        reason="",
                    )
                )
            with transaction.atomic(using=alias):
                BrainPage.objects.bulk_create(page_rows, batch_size=BATCH_SIZE)
                BrainClaim.objects.bulk_create(claim_rows, batch_size=BATCH_SIZE)
                BrainPageRevision.objects.bulk_create(revision_rows, batch_size=BATCH_SIZE)
                BrainReviewDecision.objects.bulk_create(decision_rows, batch_size=BATCH_SIZE)
            created += len(page_rows)
        return created

    def _bulk_documents(
        self,
        *,
        organization,
        names: scale_fixture.CorpusNames,
        indexes: list[int],
    ) -> int:
        """Intake + accepted rows in the exact shape the lifecycle wrote for the sample."""

        alias = current_tenant_db_alias()
        created = 0
        for start in range(0, len(indexes), BATCH_SIZE):
            batch = indexes[start : start + BATCH_SIZE]
            objects, revisions, candidates, projections, accepted = [], [], [], [], []
            evidence_rows = []
            for index in batch:
                subject_ref = names.document_source_ref(index)
                payload = self._document_payload(names, index)
                object_id = scale_fixture.deterministic_uuid("object", names.token, index)
                intake_id = scale_fixture.deterministic_uuid("intake", names.token, index)
                candidate_id = scale_fixture.deterministic_uuid("candidate", names.token, index)
                projection_id = scale_fixture.deterministic_uuid("projection", names.token, index)
                accepted_id = scale_fixture.deterministic_uuid("accepted", names.token, index)
                source_ref = names.document_source_ref(index)
                content_hash = scale_fixture.hash64("content", names.token, index)
                objects.append(
                    KnowledgeObject(
                        id=object_id,
                        organization_id=organization.id,
                        provider_key=scale_fixture.PROVIDER_KEY,
                        object_type=scale_fixture.OBJECT_TYPE,
                        source_ref=source_ref,
                        status=KnowledgeObject.Status.ACTIVE,
                        # The object guard trigger refuses a pointer to a revision that
                        # does not exist yet, so the pointer is advanced after the
                        # revision insert below (the same order the lifecycle writes).
                        current_revision_id=None,
                        metadata=scale_fixture.fixture_metadata(names.token),
                    )
                )
                revisions.append(
                    KnowledgeRevision(
                        id=intake_id,
                        organization_id=organization.id,
                        knowledge_object_id=object_id,
                        revision_number=1,
                        payload=payload,
                        content_hash=content_hash,
                        request_hash=scale_fixture.hash64("intake-request", names.token, index),
                        idempotency_key=f"{names.prefix}publish:{index:06d}",
                        observed_at=scale_fixture.observed_at(),
                    )
                )
                evidence_rows.append(
                    KnowledgeEvidence(
                        organization_id=organization.id,
                        revision_id=intake_id,
                        source_type=scale_fixture.PROVIDER_KEY,
                        source_ref=source_ref,
                        observed_at=scale_fixture.observed_at(),
                    )
                )
                candidates.append(
                    KnowledgeCandidate(
                        id=candidate_id,
                        organization_id=organization.id,
                        source_revision_id=intake_id,
                        claim_type=scale_fixture.CLAIM_TYPE,
                        subject_ref=subject_ref,
                        epistemic_class="observed",
                        payload=payload,
                        payload_hash=content_hash,
                        evidence_hash=scale_fixture.hash64("evidence", names.token, index),
                        candidate_hash=scale_fixture.hash64("candidate", names.token, index),
                        derivation_hash=scale_fixture.hash64("derivation", names.token, index),
                        compiler_key=scale_fixture.COMPILER_KEY,
                        compiler_version="v1",
                        compiler_kind="deterministic",
                        derivation={"rule": "brain_scale_fixture_v1"},
                        request_hash=scale_fixture.hash64("compile-request", names.token, index),
                        idempotency_key=f"{names.prefix}compile:{index:06d}",
                    )
                )
                projections.append(
                    AcceptedKnowledgeProjection(
                        id=projection_id,
                        organization_id=organization.id,
                        publisher_key=scale_fixture.PUBLISHER_KEY,
                        object_type=scale_fixture.OBJECT_TYPE,
                        subject_ref=subject_ref,
                        status=AcceptedKnowledgeProjection.Status.ACTIVE,
                        current_revision_id=None,
                        search_document=f"{payload['name']} {payload['text']}",
                        required_access_grants=[],
                    )
                )
                accepted.append(
                    AcceptedKnowledgeRevision(
                        id=accepted_id,
                        organization_id=organization.id,
                        projection_id=projection_id,
                        candidate_id=candidate_id,
                        revision_number=1,
                        claim_type=scale_fixture.CLAIM_TYPE,
                        epistemic_class="observed",
                        payload=payload,
                        payload_hash=content_hash,
                        evidence_hash=scale_fixture.hash64("evidence", names.token, index),
                        candidate_hash=scale_fixture.hash64("candidate", names.token, index),
                        derivation_hash=scale_fixture.hash64("derivation", names.token, index),
                        publisher_key=scale_fixture.PUBLISHER_KEY,
                        publisher_version="v1",
                        authority_key=scale_fixture.AUTHORITY_KEY,
                        authority_type="deterministic_policy",
                        authority_version="v1",
                        approval_receipt_ref="",
                        admission_receipt={
                            "fixture": "brain_scale",
                            "seed_token": names.token,
                            "bulk": True,
                        },
                        derivation={"rule": "brain_scale_fixture_v1"},
                        effective_at=scale_fixture.observed_at(),
                        as_of=scale_fixture.observed_at(),
                        request_hash=scale_fixture.hash64("accept-request", names.token, index),
                        idempotency_key=f"{names.prefix}accepted:{index:06d}",
                    )
                )
            object_pointers = [(row.knowledge_object_id, row.id) for row in revisions]
            projection_pointers = [(row.projection_id, row.id) for row in accepted]
            with transaction.atomic(using=alias):
                KnowledgeObject.objects.bulk_create(objects, batch_size=BATCH_SIZE)
                KnowledgeRevision.objects.bulk_create(revisions, batch_size=BATCH_SIZE)
                # ``services.publish`` writes exactly one evidence row per revision;
                # the bulk path must reproduce it or the revision carries no citable
                # source. ``lifecycle.resolve_accepted`` reads evidence through the
                # intake revision id, and ``knowledge.resolve``'s closed schema requires
                # ``evidence`` with ``minItems: 1``, so a revision without this row is
                # rejected by the served contract rather than merely uncited.
                KnowledgeEvidence.objects.bulk_create(evidence_rows, batch_size=BATCH_SIZE)
                KnowledgeCandidate.objects.bulk_create(candidates, batch_size=BATCH_SIZE)
                AcceptedKnowledgeProjection.objects.bulk_create(projections, batch_size=BATCH_SIZE)
                AcceptedKnowledgeRevision.objects.bulk_create(accepted, batch_size=BATCH_SIZE)
                self._advance_pointers(KnowledgeObject, object_pointers)
                self._advance_pointers(AcceptedKnowledgeProjection, projection_pointers)
            created += len(batch)
        return created

    @staticmethod
    def _advance_pointers(model, pairs: list[tuple]) -> None:
        """Move every ``current_revision_id`` pointer in one statement per batch."""

        if not pairs:
            return
        # ``objects``/``all_objects`` are append-only managers here (``update`` refuses);
        # the pointer move is a legitimate lifecycle write, so it goes through the plain
        # base manager, filtered by the exact ids just inserted.
        model._base_manager.filter(id__in=[row_id for row_id, _ in pairs]).update(
            current_revision_id=Case(
                *[When(id=row_id, then=Value(revision_id)) for row_id, revision_id in pairs]
            )
        )

    # -- shared row shape -------------------------------------------------

    @staticmethod
    def _page_title(index: int) -> str:
        return f"Fixture Scale Page {index:06d}"

    @staticmethod
    def _page_body(index: int) -> str:
        return (
            f"Fixture scale body for page {index:06d}. This page exists so catalog, "
            "page-open and history reads can be measured against a realistic population."
        )

    @staticmethod
    def _document_payload(names: scale_fixture.CorpusNames, index: int) -> dict[str, Any]:
        return {
            "subject_type": "company",
            "subject_id": f"fixture-company-{index:06d}",
            "name": f"Fixture Scale Company {index:06d}",
            "text": (
                f"Fixture scale company {index:06d} is an accepted-knowledge document "
                "seeded to measure Brain read cost."
            ),
        }

    @staticmethod
    def _claim_inputs(
        names: scale_fixture.CorpusNames, index: int, claims_per_page: int
    ) -> list[dict[str, Any]]:
        return [
            {
                "text": (
                    f"Fixture scale claim {index:06d}.{ordinal} about fixture company "
                    f"{index % 997:03d}."
                ),
                "source_ref": f"fixture:brain-scale:{names.token}:{index:06d}:{ordinal}",
                "observed_at": scale_fixture.observed_at(),
                "confidence": "high",
            }
            for ordinal in range(claims_per_page)
        ]

    # -- contexts ---------------------------------------------------------

    @staticmethod
    def _system_context(organization, token: str, request_id: str) -> KnowledgeRequestContext:
        return KnowledgeRequestContext.from_system_principal(
            organization=organization,
            actor_id="system:brain-scale-fixture",
            permission_scope=(WRITE_PERMISSION,),
            purpose="local Brain scale fixture",
            request_id=f"brain-scale:{token}:{request_id}",
            system_actor_reason="explicit local Brain scale fixture lifecycle",
        )

    @staticmethod
    def _person_context(
        organization, actor, token: str, request_id: str, *, write: bool
    ) -> KnowledgeRequestContext:
        return KnowledgeRequestContext._build(
            organization=organization,
            actor_id=scale_fixture.actor_id(actor),
            permission_scope=(WRITE_PERMISSION if write else READ_PERMISSION,),
            purpose="local Brain scale fixture review",
            request_id=f"brain-scale:{token}:{request_id}",
        )

    # -- verification -----------------------------------------------------

    def _verify(
        self,
        organization,
        names: scale_fixture.CorpusNames,
        *,
        pages: int,
        documents: int,
    ) -> dict:
        """Read a sample back through the product paths. Invisible rows fail the seed."""

        from organization_knowledge import _wiki_catalog_sources, brain_reads

        reads = 0
        details: list[str] = []
        if pages <= 0 and documents <= 0:
            return {"reads": 0, "detail": "empty corpus"}
        context = self._read_context(organization)
        for index in sorted({0, pages // 2, pages - 1}) if pages > 0 else []:
            slug = names.page_slug(index)
            opened = brain_reads.read_accepted_page(context, slug=slug)
            reads += 1
            if not opened["claims"]:
                raise CommandError(f"seeded page {slug} opens with no claims")
            history = brain_reads.accepted_page_history(context, slug=slug)
            reads += 1
            if not history:
                raise CommandError(f"seeded page {slug} has no readable history")
            details.append(f"{slug}: v{history[0]['version']} {len(opened['claims'])} claims")
        # The documents are read by the catalog's identity statement, not by a page
        # read. Check one with that same statement, so a bulk row the catalog cannot
        # key would fail here instead of quietly shrinking the measured population.
        if documents > 0:
            document_key = (
                _wiki_catalog_sources.identity_rows(context)
                .filter(projection_id=self._document_projection_id(organization, names, 0))
                .values_list("_key", flat=True)
                .first()
            )
            reads += 1
            if not document_key:
                raise CommandError(
                    "seeded accepted-knowledge document is not keyed by the catalog identity read"
                )
            details.append(f"document key {document_key}")
        return {"reads": reads, "detail": "; ".join(details)}

    @staticmethod
    def _document_projection_id(organization, names: scale_fixture.CorpusNames, index: int):
        projection = AcceptedKnowledgeProjection.all_objects.filter(
            organization_id=organization.id,
            publisher_key=scale_fixture.PUBLISHER_KEY,
            object_type=scale_fixture.OBJECT_TYPE,
            subject_ref=f"fixture-scale:{names.token}:doc:{index:06d}",
        ).first()
        if projection is None:
            raise CommandError("seeded accepted-knowledge document is missing")
        return projection.id

    def _read_context(self, organization) -> KnowledgeRequestContext:
        existing = BrainPage.all_objects.filter(
            organization_id=organization.id, status=BrainPage.Status.ACCEPTED
        ).first()
        if existing is None:
            raise CommandError("no accepted page is readable after seeding")
        return KnowledgeRequestContext.from_system_principal(
            organization=organization,
            actor_id="system:brain-scale-fixture-verify",
            permission_scope=(READ_PERMISSION,),
            purpose="local Brain scale fixture verification",
            request_id=f"brain-scale:verify:{existing.slug}",
            system_actor_reason="verify the seeded corpus is readable",
        )

    @staticmethod
    def _totals(organization, names: scale_fixture.CorpusNames) -> dict[str, int]:
        prefix = names.prefix
        pages = BrainPage.all_objects.filter(
            organization_id=organization.id, slug__startswith=prefix
        )
        return {
            "pages": pages.count(),
            "claims": BrainClaim.all_objects.filter(
                organization_id=organization.id, page__slug__startswith=prefix
            ).count(),
            "documents": AcceptedKnowledgeProjection.all_objects.filter(
                organization_id=organization.id,
                publisher_key=scale_fixture.PUBLISHER_KEY,
                status=AcceptedKnowledgeProjection.Status.ACTIVE,
            ).count(),
        }

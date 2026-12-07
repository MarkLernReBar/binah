"""The catalog identity key of one accepted revision, computed once and stored.

``entity:<kind>:<leaf>`` names the page a claim belongs to. The key reads the claim's
payload and, when the payload names no subject, the PROJECTION's identity through a
subquery, so Postgres cannot index the expression (``cannot use subquery in index
expression``) and the revision table is append-only by trigger, so the key cannot be
stored on it. It is stored in ``AcceptedKnowledgeIdentityKey`` instead: one insert-only
row per revision, written by ``AcceptedKnowledgeRevision.save`` when the revision is
inserted and backfilled for older revisions by migration 0023.

Catalog reads use it two ways. The next key after a cursor is two plain statements
(``next_indexed_identity``): candidates from the key index alone, then eligibility for
exactly those revision ids by primary key; a single statement joining both was planned
as a Nested Loop that materialised every eligible revision (4-8 s on 120k) because the
planner underestimates the correlated eligibility filters. The population batch
(``indexed_identity_keys``) reads the same two shapes for a window of keys, because
``SELECT DISTINCT identity_key`` over the eligible claim rows cannot stop at N keys and
planned a join filter over the whole identity-key table (4.0 s at 17,876 keys on the
deployed cell). The members of one key join the table with an ``organization_id``
predicate (INNER, never the ORM's default LEFT JOIN, which planned a 491 s scan), which
is an equality lookup the planner estimates well.

One expression builds the key for the writer, the self-heal below and the equivalence
tests; migration 0023 carries a frozen SQL copy, pinned to this builder by a test.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

from django.db import router
from django.db.models import (
    Case,
    CharField,
    Exists,
    F,
    Func,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Concat

if TYPE_CHECKING:
    from .models import AcceptedKnowledgeRevision

logger = logging.getLogger(__name__)

IDENTITY_WHITESPACE = "".join(chr(value) for value in range(0x3100) if chr(value).isspace())
# Index eligibility only. Semantic identities remain complete TEXT at every length.
INDEXED_IDENTITY_KEY_BYTES = 2000
# The self-heal writes at most this many keys in one request. A library missing more
# than this has not been backfilled and must say so, not answer a partial listing.
SELF_HEAL_LIMIT = 50_000
SELF_HEAL_BATCH = 2_000


def _point_value(rows: QuerySet, field: str) -> Subquery:
    return Subquery(rows.order_by().values(field)[:1])


def _json_kind(expression):
    return Func(expression, function="jsonb_typeof", output_field=CharField())


def _stripped(expression):
    return Func(expression, Value(IDENTITY_WHITESPACE), function="btrim", output_field=CharField())


def annotate_identity(rows: QuerySet, projection: QuerySet, *, key: str = "_key") -> QuerySet:
    """Annotate revision ``rows`` with ``_kind``, ``_leaf``, ``_normalized`` and the key.

    ``projection`` is the projection queryset filtered to ``id=OuterRef("projection_id")``.
    The key is ``entity:`` + kind + ``:`` + the leaf without any repeated
    ``entity:<kind>:`` prefix, where a payload that names both ``subject_type`` and
    ``subject_id`` as non-blank strings supplies kind and leaf, and otherwise the
    projection's ``object_type`` and ``subject_ref`` do.
    """
    rows = rows.alias(
        _object_type=_point_value(projection, "object_type"),
        _subject=_point_value(projection, "subject_ref"),
    ).annotate(
        _type_json=_json_kind(KeyTransform("subject_type", "payload")),
        _id_json=_json_kind(KeyTransform("subject_id", "payload")),
        _type_text=_stripped(KeyTextTransform("subject_type", "payload")),
        _id_text=_stripped(KeyTextTransform("subject_id", "payload")),
    )
    named = Q(_type_json="string", _id_json="string") & ~Q(_type_text="") & ~Q(_id_text="")
    rows = rows.annotate(
        _kind=Case(When(named, then=F("_type_text")), default=_stripped(F("_object_type"))),
        _leaf=Case(When(named, then=F("_id_text")), default=_stripped(F("_subject"))),
    ).annotate(
        _normalized=Func(
            F("_leaf"),
            Value(r"^(entity:[^:]+:)+"),
            Value(""),
            function="regexp_replace",
            output_field=CharField(),
        )
    )
    return rows.annotate(
        **{key: Concat(Value("entity:"), F("_kind"), Value(":"), F("_normalized"))}
    )


def _projection_rows(organization_id: uuid.UUID, using: str) -> QuerySet:
    from .models import AcceptedKnowledgeProjection

    return AcceptedKnowledgeProjection.objects.using(using).filter(
        organization_id=organization_id, id=OuterRef("projection_id")
    )


def _revision_rows(organization_id: uuid.UUID, using: str) -> QuerySet:
    from .models import AcceptedKnowledgeRevision

    return AcceptedKnowledgeRevision.objects.using(using).filter(organization_id=organization_id)


def identity_key_of(revision: AcceptedKnowledgeRevision, *, using: str) -> str:
    """The key of one stored revision, computed by the database from its own rows."""
    rows = _revision_rows(revision.organization_id, using).filter(pk=revision.pk)
    annotated = annotate_identity(rows, _projection_rows(revision.organization_id, using))
    return annotated.values_list("_key", flat=True).get()


def record_identity_key(revision: AcceptedKnowledgeRevision, *, using: str) -> None:
    """Insert the key row of a revision that was just inserted, in the same transaction."""
    from .models import AcceptedKnowledgeIdentityKey

    key = identity_key_of(revision, using=using)
    AcceptedKnowledgeIdentityKey.objects.using(using).create(
        revision_id=revision.pk, organization_id=revision.organization_id, identity_key=key
    )


def missing_identity_keys(organization_id: uuid.UUID, *, using: str) -> QuerySet:
    from .models import AcceptedKnowledgeIdentityKey

    stored = AcceptedKnowledgeIdentityKey.objects.using(using).filter(
        organization_id=organization_id,
        revision_id=OuterRef("pk"),
    )
    return _revision_rows(organization_id, using).order_by().filter(~Exists(stored))


def ensure_identity_keys(organization_id: uuid.UUID, *, using: str) -> int:
    """Write the key rows a catalog read would otherwise silently omit.

    Revisions inserted by a release that predates the key table (the rollout window
    between migration 0023 and the new code) or by any path that bypasses ``save``
    have no key row, and a read that joins the key table would drop them without a
    sound. Each read checks the live transaction: process state cannot represent
    completion across old-code inserts or a transaction rollback. The attempt bound
    only refuses when an actual missing row remains after the final batch.
    """
    from .models import AcceptedKnowledgeIdentityKey
    from .services import KnowledgeServiceError

    written = 0
    while written < SELF_HEAL_LIMIT:
        # The completeness check is an anti-join on the primary key (4 ms measured
        # on a 5,000-revision organization), while annotating the missing set costs
        # seconds: ``annotate_identity`` adds the projection expression and its
        # correlated subplans to every candidate row, and a LIMIT applied afterwards
        # cannot prune them. Ask the cheap question first, and pay for the identity
        # expression only when there is a row to write. This does not weaken the
        # guarantee: the check still reads the live transaction on every call, so an
        # old-code insert or a rollback is still seen.
        if not missing_identity_keys(organization_id, using=using).exists():
            if written:
                logger.warning(
                    "identity keys backfilled by a catalog read organization=%s rows=%d",
                    organization_id,
                    written,
                )
            return written
        batch_limit = min(SELF_HEAL_BATCH, SELF_HEAL_LIMIT - written)
        batch_ids = list(
            missing_identity_keys(organization_id, using=using)
            .order_by("id")
            .values_list("id", flat=True)[:batch_limit]
        )
        if not batch_ids:
            if written:
                logger.warning(
                    "identity keys backfilled by a catalog read organization=%s rows=%d",
                    organization_id,
                    written,
                )
            return written
        rows = annotate_identity(
            _revision_rows(organization_id, using).filter(id__in=batch_ids).order_by("id"),
            _projection_rows(organization_id, using),
        )
        pairs = list(rows.values_list("id", "_key"))
        if not pairs:
            if written:
                logger.warning(
                    "identity keys backfilled by a catalog read organization=%s rows=%d",
                    organization_id,
                    written,
                )
            return written
        AcceptedKnowledgeIdentityKey.objects.using(using).bulk_create(
            [
                AcceptedKnowledgeIdentityKey(
                    revision_id=revision_id, organization_id=organization_id, identity_key=key
                )
                for revision_id, key in pairs
            ],
            ignore_conflicts=True,
        )
        written += len(pairs)
    # The final full batch may have exhausted the missing set exactly. INSERT row
    # counts (including concurrent conflicts) never establish remaining work.
    if not missing_identity_keys(organization_id, using=using).exists():
        return written
    raise KnowledgeServiceError(
        f"{written} accepted revisions had no catalog identity key and more remain; "
        "migration 0023 (backfill_accepted_identity_key) has not completed for this organization"
    )


def using_for_write(revision: AcceptedKnowledgeRevision) -> str:
    return revision._state.db or router.db_for_write(type(revision), instance=revision)

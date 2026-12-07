"""Labelled local fixture corpus and measurement support for Brain scale reads.

This module exists so a *scale* question can be answered with numbers instead of
an argument: "is the Brain fast enough once a tenant has thousands of documents?"
It is fixture tooling, not product code. It is imported only by
``seed_brain_scale_fixture``, ``measure_brain_reads`` and their tests, and it
changes no read path.

TWO POPULATIONS, BOTH LABELLED FIXTURE
--------------------------------------
A real tenant's library holds two populations that the catalog scans separately,
and a scale measurement that seeds only one of them measures the wrong thing:

* **Accepted-knowledge documents** — rows in the intake/accepted lifecycle
  (``KnowledgeObject`` -> ``KnowledgeRevision`` -> ``KnowledgeCandidate`` ->
  ``AcceptedKnowledgeProjection`` + ``AcceptedKnowledgeRevision``). These are
  what the catalog's identity phase and the library-version guard walk.
* **Native Brain pages** — ``BrainPage`` + ``BrainClaim`` + ``BrainPageRevision``
  + ``BrainReviewDecision``. These are the pages a person opens, lists and reads
  the history of; a source-backed page has no readable history, so a corpus of
  projections alone cannot measure ``Read history`` at all.

Both are written through the existing service layer for a small calibration
sample (``--service-sample``), so the row shapes below are copied from rows the
real lifecycle produced, not invented. The bulk of the corpus is inserted with
``bulk_create`` because the service layer costs about 1.4 s per document on this
host (publish 292 ms + compile 124 ms + accept 215 ms; propose 191 ms + preview
55 ms + accept 512 ms). At 5,000 documents that is roughly two hours, which is
not a fixture anyone re-runs. Every bulk row is marked as a fixture:

* document rows carry ``provider_key = fixture_brain_scale`` and
  ``metadata = {"fixture": "brain_scale", "seed_token": ...}``;
* pages carry the slug prefix ``fixture-scale-<seed token>-`` and
  ``author_ref = fixture:brain_scale``.

``verify_corpus`` re-reads a sample through the product read paths and fails the
seed command when a bulk row is invisible or malformed. A fixture that silently
disappears from the read path would make every later measurement a lie, so that
check is part of seeding rather than an optional extra.
"""

from __future__ import annotations

import hashlib
import math
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Iterable, Sequence

from django.conf import settings

# The corpus identity. Distinct from ``fixture_corpus`` (the Alpha proof corpus):
# a change here can never be mistaken for an ingested source, and the Alpha
# acceptance check that identifies its own corpus by provider key is unaffected.
PROVIDER_KEY = "fixture_brain_scale"
OBJECT_TYPE = "fixture_document"
CLAIM_TYPE = "fixture_scale_document_state"
AUTHORITY_KEY = "fixture_scale_policy"
PUBLISHER_KEY = "fixture_scale_publisher"
COMPILER_KEY = "fixture_scale_compiler"

SLUG_PREFIX = "fixture-scale-"
AUTHOR_REF = "fixture:brain_scale"
ACTOR_PREFIX = "user:"

#: Host names that can only be a database on this machine.
_LOCAL_HOSTS = frozenset({"", "localhost", "127.0.0.1", "::1", "0.0.0.0"})


class ScaleFixtureRefused(ValueError):
    """The command refuses to touch this database or organization."""


def scale_token(seed: int) -> str:
    """Short, stable corpus token. One ``--seed`` names exactly one corpus."""

    return hashlib.sha256(f"brain-scale:{int(seed)}".encode("utf-8")).hexdigest()[:8]


def slug_prefix(seed: int) -> str:
    return f"{SLUG_PREFIX}{scale_token(seed)}-"


@dataclass(frozen=True)
class CorpusNames:
    """Every name the corpus derives from one ``--seed``, resolved once."""

    seed: int
    token: str
    prefix: str

    @classmethod
    def for_seed(cls, seed: int) -> "CorpusNames":
        token = scale_token(seed)
        return cls(seed=int(seed), token=token, prefix=f"{SLUG_PREFIX}{token}-")

    def document_slug(self, index: int) -> str:
        return f"{self.prefix}doc-{index:06d}"

    def page_slug(self, index: int) -> str:
        return f"{self.prefix}page-{index:06d}"

    def document_source_ref(self, index: int) -> str:
        return f"fixture-scale:{self.token}:doc:{index:06d}"


@dataclass(frozen=True)
class ScaleEntry:
    """One document and the page that carries it, both at a fixed index."""

    index: int
    document_slug: str
    page_slug: str


def corpus_entries(names: CorpusNames, count: int) -> list[ScaleEntry]:
    return [
        ScaleEntry(
            index=index,
            document_slug=names.document_slug(index),
            page_slug=names.page_slug(index),
        )
        for index in range(int(count))
    ]


def database_host() -> str:
    """The configured database host, or the socket directory for a unix socket."""

    databases = getattr(settings, "DATABASES", {}) or {}
    default = databases.get("default") or {}
    host = str(default.get("HOST") or "").strip()
    if host:
        return host
    name = str(default.get("NAME") or "")
    return "localhost" if not name.startswith("/") else f"unix-socket:{name}"


def assert_local_database(*, force: bool) -> str:
    """Refuse anything that is not a database on this machine unless forced.

    Deliberately a host check, not a ``DEBUG`` check: staging runs ``DEBUG=True``
    and a host label never resolves a staging tenant, so "debug is on" says
    nothing about which database is about to receive 5,000 rows.
    """

    host = database_host()
    normalized = host.lower()
    if normalized in _LOCAL_HOSTS or normalized.startswith("unix-socket:"):
        return host
    if force:
        return f"{host} (forced)"
    raise ScaleFixtureRefused(
        f"refusing to seed {host!r}: not a local database. "
        "Pass --force only for a throwaway database you own."
    )


def environment_note() -> str:
    """What this process thinks its environment is, for the receipt."""

    return (
        f"environment={getattr(settings, 'ENVIRONMENT', '') or os.environ.get('ENVIRONMENT', '') or 'unknown'} "
        f"debug={bool(getattr(settings, 'DEBUG', False))} host={database_host()}"
    )


# ---------------------------------------------------------------------------
# Measurement maths
# ---------------------------------------------------------------------------


def percentile(samples: Sequence[float], fraction: float) -> float:
    """Nearest-rank percentile over a small sample; never interpolates.

    Nearest rank is the honest choice here: with five samples a p90 *is* the
    slowest observation, and an interpolated p90 would invent a duration that
    no request took.
    """

    if not samples:
        raise ValueError("percentile of an empty sample")
    if not 0 < fraction <= 1:
        raise ValueError("fraction must be in (0, 1]")
    ordered = sorted(float(value) for value in samples)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def summarize(phase: str, samples: Sequence[float]) -> dict[str, object]:
    return {
        "phase": phase,
        "samples_ms": [round(float(value), 1) for value in samples],
        "count": len(samples),
        "p50_ms": round(percentile(samples, 0.5), 1),
        "p90_ms": round(percentile(samples, 0.9), 1),
        "max_ms": round(max(samples), 1),
    }


# ---------------------------------------------------------------------------
# Corpus bookkeeping
# ---------------------------------------------------------------------------


def deterministic_uuid(kind: str, token: str, index: int, ordinal: int = 0) -> uuid.UUID:
    """Stable identity for a bulk fixture row, so a re-run collides instead of doubling."""

    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"fixture:brain_scale:{token}:{kind}:{index:06d}:{ordinal}",
    )


def hash64(kind: str, token: str, index: int, ordinal: int = 0) -> str:
    return hashlib.sha256(
        f"fixture:brain_scale:{token}:{kind}:{index:06d}:{ordinal}".encode("utf-8")
    ).hexdigest()


def fixture_metadata(token: str) -> dict[str, str]:
    return {"fixture": "brain_scale", "seed_token": token}


def observed_at() -> datetime:
    """One fixed observation instant: a fixture is not allowed to drift with the clock."""

    return datetime(2026, 1, 1, tzinfo=UTC)


def existing_page_slugs(organization_id, prefix: str) -> set[str]:
    """Slugs already present for this seed. The only idempotency key that matters."""

    from organization_knowledge.models import BrainPage

    return set(
        BrainPage.all_objects.filter(
            organization_id=organization_id,
            slug__startswith=prefix,
        ).values_list("slug", flat=True)
    )


def missing_indexes(entries: Iterable[ScaleEntry], present: set[str]) -> list[ScaleEntry]:
    return [entry for entry in entries if entry.page_slug not in present]


def resolve_organization(slug: str):
    from users.models import Organization

    organization = Organization.objects.filter(slug=slug, is_active=True).first()
    if organization is None:
        active = sorted(Organization.objects.filter(is_active=True).values_list("slug", flat=True))
        raise ScaleFixtureRefused(
            f"active organization {slug!r} does not exist; active slugs: {', '.join(active) or 'none'}"
        )
    return organization


def resolve_admin_actor(organization, *, username: str = ""):
    """A person with an administrator role, because only a person may accept a proposal.

    ``brain_review`` refuses every ``system:``/``agent:``/``aria:`` actor by design,
    so the calibration sample cannot pretend to be a system task.
    """

    from users.access_roles import TENANT_ADMIN_ROLES, resolve_actor_platform_roles
    from users.models import UserProfile

    profiles = UserProfile.objects.select_related("user").filter(
        organization=organization,
        is_active=True,
    )
    if username:
        profiles = profiles.filter(user__username=username)
    # The linked Membership is authoritative, so the role is resolved through the
    # publishsed resolver rather than read off the profile mirror.
    roles = resolve_actor_platform_roles(profiles=profiles)
    for profile in profiles.order_by("user__username"):
        if roles.get(profile.pk) in TENANT_ADMIN_ROLES and profile.user.is_active:
            return profile.user
    raise ScaleFixtureRefused(
        f"no active administrator user in organization {organization.slug!r}; "
        "run `manage.py create_test_users` (local) or pass --actor <username>"
    )


def actor_id(user) -> str:
    return f"{ACTOR_PREFIX}{user.id}"

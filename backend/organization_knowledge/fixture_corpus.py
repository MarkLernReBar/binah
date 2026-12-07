"""Canonical identity of the labelled local accepted-knowledge fixture corpus.

``seed_alpha_local_knowledge_fixture`` writes this corpus through the real
accepted-knowledge lifecycle, and ``served_citation_acceptance`` identifies it
again on the served read path. Both import these names so the corpus identity
has exactly one definition: a change to the label here can never leave the
writer and the acceptance check disagreeing about what the corpus is.

The corpus is a *labelled fixture*, not ingested organizational knowledge. It
is published under its own provider, object type, claim type and payload schema
precisely so a reader of a served claim can tell the two apart, and so a claim
from this corpus can never be mistaken for a real source.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping

#: How every acceptance receipt names this corpus. Never silent, never implied.
FIXTURE_CORPUS_KIND = "labelled_fixture"

FIXTURE_PROVIDER_KEY = "alpha_local_fixture"
FIXTURE_OBJECT_TYPE = "agent_context_fixture"
FIXTURE_CLAIM_TYPE = "alpha_fixture_context"
FIXTURE_AUTHORITY_KEY = "alpha_fixture_policy"
FIXTURE_PUBLISHER_KEY = "alpha_fixture_publisher"
FIXTURE_COMPILER_KEY = "alpha_fixture_compiler"

#: The payload schema every claim in this corpus declares.
FIXTURE_PAYLOAD_SCHEMA_VERSION = "alpha_local_knowledge_fixture.v1"

#: The claim wording every claim in this corpus carries. The acceptance check
#: defaults its read query to this text, so the writer and the reader cannot
#: drift: a change here that broke the match would fail the acceptance test that
#: runs the command with no --query, rather than silently reading an empty corpus.
FIXTURE_CLAIM_TEXT = "Localhost accepted organization knowledge proof fixture"

#: Accepted projections are addressed by ``<prefix><fixture run hash>``.
FIXTURE_SUBJECT_REF_PREFIX = "alpha-local-proof:"

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def fixture_run_hash(fixture_run_id: str) -> str:
    """Return the stable hash of one explicit fixture run identifier."""

    if not _RUN_ID_RE.fullmatch(str(fixture_run_id or "")):
        raise ValueError("fixture run ID must be an explicit safe identifier")
    return hashlib.sha256(str(fixture_run_id).encode("utf-8")).hexdigest()


def fixture_subject_ref(fixture_run_id: str) -> str:
    """Return the accepted projection subject reference for one fixture run."""

    return f"{FIXTURE_SUBJECT_REF_PREFIX}{fixture_run_hash(fixture_run_id)}"


def is_fixture_payload(payload: Any) -> bool:
    """True when a served payload declares this corpus's schema."""

    return (
        isinstance(payload, Mapping)
        and payload.get("schema_version") == FIXTURE_PAYLOAD_SCHEMA_VERSION
    )


def is_fixture_claim(claim: Mapping[str, Any], *, subject_ref: str) -> bool:
    """True when one served claim belongs to this labelled fixture corpus."""

    return (
        str(claim.get("object_type") or "") == FIXTURE_OBJECT_TYPE
        and str(claim.get("subject_ref") or "") == subject_ref
    )

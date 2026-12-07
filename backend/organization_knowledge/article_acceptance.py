"""Article acceptance flow for the living wiki. Acceptance is atomic at publish.

Mark's ruling is that the operator and Aria edit the same knowledge, like
Obsidian: type the body, save, it is the article. There is no review queue and
no two-phase accept -- ``publish()`` advances
``KnowledgeObject.current_revision_id`` at insert, so the revision written here
IS the accepted article.

``ACCEPTED`` HERE IS WIKI-LOCAL AND BY TYPE. It means "is the current revision of
a wiki-article object". It does **not** mean ``AcceptedKnowledgeProjection``,
``AcceptedKnowledgeRevision`` or ``AcceptedKnowledgeRelationship``, and articles
never enter those tables. That exclusion is structural, not a read-time filter:

* ``AcceptedKnowledgeRevision.candidate`` is NOT NULL, so projecting an article
  would force fabricating claim, evidence and derivation hashes for evidence-free
  wiki text;
* ``AcceptedKnowledgeRelationship`` lineage drops any edge lacking citable
  accepted evidence, so a wiki link would either be silently dropped or someone
  would fabricate an ``evidence_revision`` to force it in.

Wiki links carry no external evidence. They are authored assertions and belong
outside the accepted claim graph entirely.

HONEST EVIDENCE: the ``KnowledgeEvidence`` row minted per revision by the save
path is an intake artifact, NOT citable evidence for the authored text.

SLICE 2 WRITES THROUGH :func:`accept_article`. Both the operator's editor and
Aria call the same function -- :func:`accept_article_for_aria` is the same call
under a second name -- so "you and Aria edit the same knowledge" is true by
construction rather than by convention.

IDENTITY. The URL ``subject_key`` is the page name (``article:<slug>`` and the
bare ``<slug>`` address one page); the title is display text and there is no
implicit rename. ``[[Target]]`` resolves through the same canonical slug rule,
so ``[[Foo Bar|alias]]`` never leaks its alias into any identity.

DELETE IS NOT IMPLEMENTED. ``publish()`` rejects tombstoned sources permanently
and the tombstone identity includes the pinned ``provider_key``, so deleting an
article retires its slug forever. That is not Obsidian-style delete-and-recreate.
A later slice may add delete only if it accepts permanent slug retirement.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .services import KnowledgeRequestContext
from .wiki_articles import (
    ARTICLE_OBJECT_TYPE,
    ARTICLE_PROVIDER_KEY,
    MAX_ARTICLE_BODY_BYTES,
    MAX_ARTICLE_TITLE_CHARS,
    ArticleValidationError,
    page_slug,
    parse_wiki_links,
    save_article,
)

#: Actor recorded when Aria writes an article. Kept distinct from an operator's
#: actor id so provenance of the edit survives even though the response carries
#: no intake identity.
ARIA_ACTOR_PREFIX = "aria:"

#: The one operation name for accepting an article. A second operation name for
#: the same save would force a public seam in ``services._create_receipt``, which
#: dedups by ``request_id`` and raises on an operation mismatch -- so the receipt
#: for an accept is the receipt ``publish()`` already writes.
ACCEPT_OPERATION = "accept_article"


def accept_article(
    context: KnowledgeRequestContext,
    *,
    subject_key: str,
    title: str,
    body: str,
    idempotency_key: str,
    observed_at: datetime,
    expect_missing: bool = False,
    expected_receipt_id: str = "",
) -> dict[str, Any]:
    """Accept one article revision. Atomic at publish; output-side safe.

    Upsert keyed by ``subject_key`` (create-if-missing): the accepted article is
    the current revision of the pinned wiki-article identity at
    ``page_slug(subject_key)``. Saving always targets that URL key -- changing
    the title never renames the page. Optimistic concurrency (``never
    overwrite``) is forwarded to ``save_article``: ``expect_missing`` refuses to
    clobber an existing page and ``expected_receipt_id`` refuses to overwrite a
    revision the caller has not seen.

    Returns the ``wiki_article`` page envelope -- exactly the shape the read
    surface returns post-save -- carrying the serialized subject key, the title,
    the markdown body, the derived links and a ``_receipt_ref``. It never returns
    ``knowledge_object_id``, ``revision_id`` or ``current_revision_id``: those
    are ``knowledge.publish.v1`` intake identities and cannot appear in resolved
    context or in any stored ``result_payload``.

    Raises :class:`ArticleValidationError` on an unusable title or body,
    :class:`ArticleConflictError` when an expectation is not met, and leaves a
    not-yet-existing target link as a displayed link with ``exists: False``
    rather than failing the save -- the wiki loop is "link first, write later".
    """
    return save_article(
        context,
        subject_key=subject_key,
        title=_require_title(title),
        body=_require_body(body),
        idempotency_key=idempotency_key,
        observed_at=observed_at,
        expect_missing=expect_missing,
        expected_receipt_id=expected_receipt_id,
    )


def accept_article_for_aria(
    context: KnowledgeRequestContext,
    *,
    subject_key: str,
    title: str,
    body: str,
    idempotency_key: str,
    observed_at: datetime,
    expect_missing: bool = False,
    expected_receipt_id: str = "",
) -> dict[str, Any]:
    """Aria's entry point. Identical to :func:`accept_article` by design.

    Kept as its own name so the "you and Aria edit the same knowledge" guarantee
    has one call site to audit. If the two ever diverge, that is the bug.
    """
    return accept_article(
        context,
        subject_key=subject_key,
        title=title,
        body=body,
        idempotency_key=idempotency_key,
        observed_at=observed_at,
        expect_missing=expect_missing,
        expected_receipt_id=expected_receipt_id,
    )


def preview_links(subject_key: str, body: str) -> list[dict[str, Any]]:
    """Parse-only preview of a body's ``[[links]]`` before any save.

    Slug-identical to the parse the read boundary uses (subject-key forms pass
    through; other targets point at their future ``article:<slug>``). Live
    ``exists`` resolution needs org state and is not done here. Self-links are
    already dropped and an alias never leaks into a link identity.
    """
    self_slug = page_slug(subject_key)
    rows: list[dict[str, Any]] = []
    for link in parse_wiki_links(body, self_slug=self_slug):
        text = link.target_title.strip().lower()
        if text.startswith("article:"):
            key = f"article:{page_slug(link.target_title)}"
        elif any(
            text.startswith(prefix)
            for prefix in ("claim_type:", "object_type:", "entity:", "playbook:", "motion_brief:")
        ):
            key = link.target_title.strip()
        else:
            key = f"article:{link.target_slug}"
        rows.append({"subject_key": key, "display_name": link.target_title})
    return rows


def _require_title(title: str) -> str:
    cleaned = str(title or "").strip()
    if not cleaned:
        raise ArticleValidationError("title must contain a non-whitespace value")
    if len(cleaned) > MAX_ARTICLE_TITLE_CHARS:
        raise ArticleValidationError(
            f"title must be at most {MAX_ARTICLE_TITLE_CHARS} characters"
        )
    return cleaned


def _require_body(body: str) -> str:
    text = str(body or "")
    if not text.strip():
        raise ArticleValidationError("body must contain a non-whitespace value")
    if len(text.encode("utf-8")) > MAX_ARTICLE_BODY_BYTES:
        raise ArticleValidationError(
            f"body must be at most {MAX_ARTICLE_BODY_BYTES} bytes"
        )
    return text


__all__ = [
    "ACCEPT_OPERATION",
    "ARIA_ACTOR_PREFIX",
    "ARTICLE_OBJECT_TYPE",
    "ARTICLE_PROVIDER_KEY",
    "accept_article",
    "accept_article_for_aria",
    "preview_links",
]
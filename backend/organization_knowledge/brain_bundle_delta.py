"""The second load, stage 1: what a revised bundle changed about a Brain that already holds one.

WHY THIS EXISTS
---------------
:mod:`organization_knowledge.brain_bundle` loads a bundle into an organization that does not
have it yet, and refuses rather than edit a page a person may have decided. That refusal is
correct and it is also a wall: a client whose Brain already carries one bundle can never take
a corrected one. This module is the second half of that lane. It diffs the packaged bundle
against the organization's live Brain and writes the part of the difference that belongs to the
machine: pages nobody has decided yet, and links.

STAGE 1 WRITES DRAFTS AND LINKS; STAGE 2 PROPOSES CHANGES TO A PERSON'S PAGE
---------------------------------------------------------------------------
The spec's run rule is the whole design (``Brain-Baseline-Spec-rev37.md``, "Safe re-runs"):
*a re-run updates drafts; it never overwrites an approved page; it proposes a new draft
instead.* This command writes four classes and refuses the rest:

* a **new page** — proposed, by the loader's own writer, for a slug the organization lacks;
* an **undecided draft this lane authored** (``author_ref`` starts
  ``brain-bundle:<client>:``) whose content the bundle changed — rewritten **in place**, and
  its missing claims proposed on it;
* an **undecided draft this lane authored** that the bundle dropped — withdrawn **in place**
  (``status="open"`` with ``retired_reason`` and ``retired_by``), never deleted;
* a **bundle link** the organization lacks — inserted, never updated, using the loader's own
  identity ``(source_page, target_page, anchor_text)``.

Everything else needs a person: an accepted page whose content the bundle changed, a page the
bundle dropped that a person accepted, a page this Brain retired that the bundle still carries,
and a draft that carries any review decision, any revision, or another writer's ``author_ref``.
Those are reported as ``requires_stage2`` and ``--apply`` **refuses the whole run** before
writing anything, naming every such page and its reason. A governed change to a person's
knowledge is a proposal a person decides; refusing loudly is how this stage stays honest
instead of half-applying. (A page the bundle dropped *and* this Brain already retired is not a
disagreement: it is ``already_retired``, which is what a second run over a completed delta
says.)

A draft is the machine's opinion, not knowledge, so rewriting it loses no decision — but a
person can accept the page concurrently, so the write takes the row lock and re-checks status,
decisions and authorship inside it. If the page moved under the run, the whole apply refuses
rather than writing the rest.

NOTHING HERE ACCEPTS, DISMISSES OR DELETES ANYTHING
---------------------------------------------------
Every page write is either a proposal (a new page, a claim) or a change to a draft nobody has
decided. No accepted page is touched. Claims the bundle no longer carries are never deleted;
they are counted in the receipt so the number is honest.

WHAT THE BUNDLE MUST TELL US
----------------------------
``provenance.dropped_pages`` says which slug left and why (a page that left with no recorded
reason is reported, never withdrawn: that is a person's question) and
``provenance.supersessions`` says which page carries a retired page's subject now. The
supersessions are carried in the dry-run receipt and in the ``diff_hash`` the reviewer approves;
this stage writes no ``replaces`` link for them.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from django.db import transaction

from tenancy.connection_manager import current_tenant_db_alias

from . import brain_bundle, brain_review
from ._wiki_catalog_queries import scoped
from .brain_bundle import (
    BundleLink,
    BundlePage,
    BrainBundle,
    BrainBundleConflict,
    BrainBundleHashMismatch,
    _bundle_projection,
    _conflict_projection,
    _jsonable,
    _row_projection,
    _system_context,
    _write_page_state,
)
from .models import (
    BrainClaim,
    BrainPage,
    BrainPageRevision,
    BrainReviewDecision,
)
from .services import KnowledgeRequestContext, _bind_database_scope, _validate_context

DELTA_SCHEMA = "brain-bundle-delta.v1"

#: What a slug needs, in the order the receipt lists it.
ACTION_NEW_PAGE = "new_page"
ACTION_DRAFT_UPDATE = "draft_update"
ACTION_DRAFT_RETYPE = "draft_retype"
ACTION_DRAFT_WITHDRAW = "draft_withdraw"
ACTION_LINK = "link"
ACTIONS: tuple[str, ...] = (
    ACTION_NEW_PAGE,
    ACTION_DRAFT_UPDATE,
    ACTION_DRAFT_RETYPE,
    ACTION_DRAFT_WITHDRAW,
    ACTION_LINK,
)

#: What a slug already has, or what this stage will not decide. Reported, never written.
STATE_IDENTICAL = "identical"
STATE_ALREADY_RETIRED = "already_retired"
#: A page a person already owns: accepted, decided, revised, or written by someone else.
#: ``--apply`` refuses the whole run while one exists, and the reason travels with the slug.
STATE_REQUIRES_STAGE2 = "requires_stage2"
STATES: tuple[str, ...] = (
    STATE_IDENTICAL,
    STATE_ALREADY_RETIRED,
    STATE_REQUIRES_STAGE2,
)

#: The prefix :attr:`BrainBundle.actor_ref` writes for one client, without its per-digest
#: suffix: a later bundle revision of the same client has a different suffix and is still this
#: lane's draft, while another client's bundle lane is NOT (its pages are a person's question
#: here, not this lane's to rewrite).
def _author_prefix(client: str) -> str:
    return f"{brain_bundle.BUNDLE_CLIENT_NAMESPACE}:{client}:"

#: Page fields compared besides claims. ``folder`` is excluded: filing is a person's act.
_COMPARED_FIELDS: tuple[str, ...] = (
    "page_type",
    "title",
    "body",
    "as_of",
    "page_group",
    "confidence",
    "visibility",
    "review_ttl",
    "last_verified",
    "source_refs",
    "facets",
)


@dataclass(frozen=True)
class DeltaRow:
    """One thing the bundle needs from one slug: an action, or a state it is already in."""

    slug: str
    kind: str
    status: str = ""
    page_type_from: str = ""
    page_type_to: str = ""
    fields: tuple[str, ...] = ()
    reason: str = ""
    claims_in: int = 0
    #: A link row's other endpoint and the anchor that identifies it.
    target: str = ""
    anchor: str = ""
    predicate: str = ""

    @property
    def actionable(self) -> bool:
        return self.kind in ACTIONS

    def as_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {"slug": self.slug, "action": self.kind, "status": self.status}
        if self.page_type_from or self.page_type_to:
            row["page_type_from"] = self.page_type_from
            row["page_type_to"] = self.page_type_to
        if self.fields:
            row["fields"] = list(self.fields)
        if self.reason:
            row["reason"] = self.reason
        if self.claims_in:
            row["claims_in"] = self.claims_in
        if self.kind == ACTION_LINK:
            row["target"] = self.target
            row["anchor"] = self.anchor
            row["predicate"] = self.predicate
        return row


@dataclass(frozen=True)
class BundleDeltaPlan:
    """What one delta run would do, and the hash a reviewer must pass back to do it."""

    client: str
    digest: str
    actor_ref: str
    rows: tuple[DeltaRow, ...]
    supersessions: Mapping[str, tuple[str, ...]]
    retire_unnamed: tuple[str, ...]
    claims_not_in_bundle: int
    link_conflicts: tuple[str, ...]
    diff_hash: str

    @property
    def counts(self) -> dict[str, int]:
        counts = {kind: 0 for kind in (*ACTIONS, *STATES)}
        for row in self.rows:
            counts[row.kind] = counts.get(row.kind, 0) + 1
        return counts

    @property
    def stage2(self) -> tuple[DeltaRow, ...]:
        return tuple(row for row in self.rows if row.kind == STATE_REQUIRES_STAGE2)

    @property
    def next_step_line(self) -> str:
        if self.link_conflicts:
            return (
                f"{len(self.link_conflicts)} link(s) already exist with a different predicate "
                f"({'; '.join(self.link_conflicts[:3])}) -- --apply refuses; nothing was written."
            )
        if self.stage2:
            named = "; ".join(f"{row.slug}: {row.reason}" for row in self.stage2[:5])
            more = "" if len(self.stage2) <= 5 else f"; … {len(self.stage2) - 5} more"
            return (
                f"{len(self.stage2)} page(s) need a decision this command does not make "
                f"({named}{more}) -- --apply refuses until none is left; nothing was written."
            )
        writes = sum(self.counts[kind] for kind in ACTIONS)
        if not writes:
            return "nothing in the bundle differs from this Brain; nothing was written"
        return (
            f"{writes} change(s) will be written as drafts, new pages and links "
            "(Manage > Review > Review Brain proposals; a draft change needs no decision)."
        )


def plan_delta(bundle: BrainBundle, *, organization: Any) -> BundleDeltaPlan:
    """Compare the bundle with one organization's Brain. Writes nothing."""

    context = _system_context(
        organization,
        actor_id=f"system:{bundle.actor_ref}",
        purpose="brain-bundle-delta-plan",
        request_id=f"brain-bundle-delta-plan:{bundle.client}:{bundle.digest.split(':', 1)[-1][:12]}",
        write=False,
    )
    alias = current_tenant_db_alias()
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        return _plan(context, bundle)


def apply_delta(
    bundle: BrainBundle, *, organization: Any, expected_diff_hash: str
) -> dict[str, Any]:
    """Write the stage-1 delta: new pages, draft changes and links.

    The reviewed ``diff_hash`` is re-derived inside the transaction, so a state change
    between the dry run and the apply refuses the write instead of landing on it. Any page
    that needs a person's decision refuses the whole run before anything is written.
    """

    reviewed = str(expected_diff_hash or "").strip()
    if not reviewed:
        raise BrainBundleHashMismatch(
            "apply requires the diff_hash the dry run printed; nothing was written"
        )
    context = _system_context(
        organization,
        actor_id=f"system:{bundle.actor_ref}",
        purpose="brain-bundle-delta-apply",
        request_id=f"brain-bundle-delta-apply:{bundle.client}:{bundle.digest.split(':', 1)[-1][:12]}",
        write=True,
    )
    _validate_context(context, write=True)
    alias = current_tenant_db_alias()
    counts = {
        "pages_proposed": 0,
        "drafts_updated": 0,
        "drafts_withdrawn": 0,
        "claims_proposed": 0,
        "links_created": 0,
    }
    with transaction.atomic(using=alias):
        _bind_database_scope(context, using=alias)
        plan = _plan(context, bundle)
        if plan.diff_hash != reviewed:
            raise BrainBundleHashMismatch(
                "the organization's Brain changed since the reviewed dry run; "
                f"reviewed={reviewed} current={plan.diff_hash}; nothing was written"
            )
        if plan.stage2:
            named = "; ".join(f"{row.slug}: {row.reason}" for row in plan.stage2[:10])
            more = "" if len(plan.stage2) <= 10 else f"; … {len(plan.stage2) - 10} more"
            raise BrainBundleConflict(
                f"{len(plan.stage2)} page(s) need a decision this command does not make "
                f"({named}{more}); nothing was written"
            )
        if plan.link_conflicts:
            raise BrainBundleConflict(
                f"{len(plan.link_conflicts)} link(s) already exist with a different predicate: "
                + "; ".join(plan.link_conflicts[:5])
                + "; nothing was written"
            )
        by_slug = bundle.by_slug
        for row in plan.rows:
            if not row.actionable or row.kind == ACTION_LINK:
                continue
            if row.kind == ACTION_NEW_PAGE:
                spec = by_slug[row.slug]
                brain_review.propose_page(
                    context,
                    page_type=spec.page_type,
                    title=spec.title,
                    slug=spec.slug,
                    body=spec.body,
                    as_of=datetime.fromisoformat(spec.as_of),
                    author_kind=BrainPage.AuthorKind.SYSTEM,
                    author_ref=bundle.actor_ref,
                    folder=spec.folder,
                    claims=spec.claims_payload(),
                )
                page = scoped(BrainPage, context).get(slug=spec.slug)
                _write_page_state(page, spec)
                counts["pages_proposed"] += 1
            elif row.kind in (ACTION_DRAFT_UPDATE, ACTION_DRAFT_RETYPE):
                counts["claims_proposed"] += _update_draft(
                    context,
                    by_slug[row.slug],
                    client=bundle.client,
                    alias=alias,
                    rewrite=bool(row.fields),
                )
                counts["drafts_updated"] += 1
            elif row.kind == ACTION_DRAFT_WITHDRAW:
                _withdraw_draft(
                    context, by_slug=row.slug, client=bundle.client, row=row, alias=alias
                )
                counts["drafts_withdrawn"] += 1
        counts["links_created"] = _write_links(
            context,
            rows=[row for row in plan.rows if row.kind == ACTION_LINK],
        )
    return {
        "client": bundle.client,
        "digest": bundle.digest,
        "actor_ref": bundle.actor_ref,
        "organization_id": str(context.organization_id),
        "diff_hash": plan.diff_hash,
        **counts,
        "next_step": plan.next_step_line,
    }


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------


def _plan(context: KnowledgeRequestContext, bundle: BrainBundle) -> BundleDeltaPlan:
    slugs = sorted(page.slug for page in bundle.pages)
    org_pages = {
        page.slug: page for page in scoped(BrainPage, context).order_by("slug")
    }
    claims_by_slug: dict[str, list[BrainClaim]] = {}
    for claim in (
        scoped(BrainClaim, context)
        .exclude(status=BrainClaim.Status.RETIRED)
        .select_related("page")
        .order_by("observed_at", "text", "source_ref", "confidence", "id")
    ):
        claims_by_slug.setdefault(claim.page.slug, []).append(claim)
    decided_pages = set(
        BrainReviewDecision.objects.for_organization(context.organization_id)
        .filter(claim__isnull=True)
        .values_list("page_id", flat=True)
    )
    proposed_ids = [
        page.id for page in org_pages.values() if page.status == BrainPage.Status.PROPOSED
    ]
    revised_pages = (
        set(
            BrainPageRevision.objects.for_organization(context.organization_id)
            .filter(page_id__in=proposed_ids)
            .values_list("page_id", flat=True)
        )
        if proposed_ids
        else set()
    )
    provenance = dict(bundle.provenance or {})
    dropped = dict(provenance.get("dropped_pages") or {})
    supersessions = {
        str(new): tuple(str(old) for old in olds)
        for new, olds in dict(provenance.get("supersessions") or {}).items()
    }

    rows: list[DeltaRow] = []
    claims_not_in_bundle = 0
    for spec in bundle.pages:
        page = org_pages.get(spec.slug)
        if page is None:
            rows.append(DeltaRow(slug=spec.slug, kind=ACTION_NEW_PAGE, page_type_to=spec.page_type))
            continue
        claims = claims_by_slug.get(spec.slug, ())
        bundled = {claim.text for claim in spec.claims}
        claims_not_in_bundle += len([claim for claim in claims if claim.text not in bundled])
        fields = _changed_fields(spec, page, claims)
        missing = _missing_claims_in_page(spec, claims)
        if page.status == BrainPage.Status.OPEN:
            # The bundle still carries a page this Brain retired. Re-admitting a retired page
            # is a person's decision (the loader refuses one too), so it is never silent.
            rows.append(
                DeltaRow(
                    slug=spec.slug,
                    kind=STATE_REQUIRES_STAGE2,
                    status=page.status,
                    reason=(
                        "this Brain retired this page and the bundle still carries it; "
                        "re-admitting a retired page is a stage-2 decision"
                    ),
                )
            )
            continue
        if page.status == BrainPage.Status.PROPOSED:
            reason = _draft_stage2_reason(
                page,
                client=bundle.client,
                decided=page.id in decided_pages,
                revised=page.id in revised_pages,
            )
            if reason:
                rows.append(
                    DeltaRow(
                        slug=spec.slug,
                        kind=STATE_REQUIRES_STAGE2,
                        status=page.status,
                        reason=reason,
                    )
                )
            elif fields or missing:
                rows.append(_draft_row(spec, page, fields, claims_in=len(missing)))
            else:
                rows.append(DeltaRow(slug=spec.slug, kind=STATE_IDENTICAL, status=page.status))
            continue
        # Accepted (or any other decided state): only a person's proposal may change it.
        if fields or missing:
            rows.append(
                DeltaRow(
                    slug=spec.slug,
                    kind=STATE_REQUIRES_STAGE2,
                    status=page.status,
                    reason=_accepted_stage2_reason(fields, missing),
                )
            )
        else:
            rows.append(DeltaRow(slug=spec.slug, kind=STATE_IDENTICAL, status=page.status))

    # Withdrawals: a slug the organization still holds and the bundle no longer carries.
    bundle_slugs = set(slugs)
    retire_unnamed: list[str] = []
    for slug, page in sorted(org_pages.items()):
        if slug in bundle_slugs:
            continue
        if page.status == BrainPage.Status.OPEN:
            rows.append(DeltaRow(slug=slug, kind=STATE_ALREADY_RETIRED, status=page.status))
            continue
        recorded = dropped.get(slug)
        if not recorded:
            retire_unnamed.append(slug)
            continue
        reason = _drop_reason(slug, recorded)
        if page.status == BrainPage.Status.PROPOSED:
            stage2 = _draft_stage2_reason(
                page,
                client=bundle.client,
                decided=page.id in decided_pages,
                revised=page.id in revised_pages,
            )
            if stage2:
                rows.append(
                    DeltaRow(
                        slug=slug,
                        kind=STATE_REQUIRES_STAGE2,
                        status=page.status,
                        reason=stage2,
                    )
                )
            else:
                rows.append(
                    DeltaRow(
                        slug=slug,
                        kind=ACTION_DRAFT_WITHDRAW,
                        status=page.status,
                        reason=reason,
                    )
                )
            continue
        rows.append(
            DeltaRow(
                slug=slug,
                kind=STATE_REQUIRES_STAGE2,
                status=page.status,
                reason=(
                    "the bundle dropped it and a person accepted it; retiring it is a stage-2 "
                    "proposal"
                ),
            )
        )

    # Links: the loader's identity, insert-only, so a decided link keeps its status and a
    # retracted one is never revived.
    existing_links = {
        (source, target, anchor): predicate
        for (source, target, anchor, predicate) in brain_bundle._existing_links(
            context, sorted(bundle_slugs | set(org_pages))
        )
    }
    link_conflicts: list[str] = []
    for link in sorted(bundle.links, key=lambda item: (item.source, item.target, item.anchor, item.predicate or "")):
        identity = (link.source, link.target, link.anchor)
        if identity in existing_links:
            stored = existing_links[identity]
            if stored != link.predicate:
                link_conflicts.append(
                    f"{link.source} -> {link.target} is stored as {stored!r}, not "
                    f"{link.predicate!r}"
                )
            continue
        rows.append(
            DeltaRow(
                slug=link.source,
                kind=ACTION_LINK,
                target=link.target,
                anchor=link.anchor,
                predicate=link.predicate or "",
            )
        )

    return BundleDeltaPlan(
        client=bundle.client,
        digest=bundle.digest,
        actor_ref=bundle.actor_ref,
        rows=tuple(rows),
        supersessions=supersessions,
        retire_unnamed=tuple(retire_unnamed),
        claims_not_in_bundle=claims_not_in_bundle,
        link_conflicts=tuple(sorted(link_conflicts)),
        diff_hash=_diff_hash(bundle, rows, supersessions),
    )


def _draft_row(
    spec: BundlePage, page: BrainPage, fields: Sequence[str], *, claims_in: int
) -> DeltaRow:
    """The one row a changed draft needs: a retype, a rewrite, or claims only."""

    text_fields = tuple(name for name in fields if name in _COMPARED_FIELDS)
    if "page_type" in text_fields:
        return DeltaRow(
            slug=spec.slug,
            kind=ACTION_DRAFT_RETYPE,
            status=page.status,
            page_type_from=page.page_type,
            page_type_to=spec.page_type,
            fields=text_fields,
            claims_in=claims_in,
        )
    return DeltaRow(
        slug=spec.slug,
        kind=ACTION_DRAFT_UPDATE,
        status=page.status,
        fields=text_fields,
        claims_in=claims_in,
    )


def _draft_stage2_reason(
    page: BrainPage, *, client: str, decided: bool, revised: bool
) -> str:
    """Why this draft is not this stage's to write, or "" when it is."""

    if decided:
        return "a person decided this draft; changing it is a stage-2 proposal"
    if revised:
        return "this draft carries revisions; changing it is a stage-2 proposal"
    if not _ours(page, client=client):
        return (
            f"author_ref {page.author_ref!r} is not this client's bundle lane "
            f"({_author_prefix(client)}…); changing it is a stage-2 proposal"
        )
    return ""


def _accepted_stage2_reason(fields: Sequence[str], missing: Sequence[Any]) -> str:
    differing = ", ".join(fields)
    if missing:
        differing = f"{differing}, claims" if differing else "claims"
    return (
        f"a person accepted this page and the bundle differs in {differing}; "
        "changing it is a stage-2 proposal"
    )


def _changed_fields(
    spec: BundlePage, page: BrainPage, claims: Sequence[BrainClaim]
) -> tuple[str, ...]:
    wanted = _conflict_projection(_bundle_projection(spec))
    have = _conflict_projection(_row_projection(page, claims))
    return tuple(
        name for name in _COMPARED_FIELDS if wanted.get(name) != have.get(name)
    )


def _diff_hash(
    bundle: BrainBundle,
    rows: Sequence[DeltaRow],
    supersessions: Mapping[str, Sequence[str]],
) -> str:
    lines = [
        f"schema|{DELTA_SCHEMA}",
        f"client|{bundle.client}",
        f"bundle|{bundle.digest}",
    ]
    for row in sorted(rows, key=lambda item: (item.slug, item.kind, item.target, item.anchor)):
        lines.append(
            "row|{}|{}|{}|{}|{}|{}|{}|{}|{}|{}".format(
                row.slug,
                row.kind,
                row.status,
                row.page_type_to,
                ",".join(row.fields),
                row.reason,
                row.claims_in,
                row.target,
                row.anchor,
                row.predicate,
            )
        )
    for new, olds in sorted(supersessions.items()):
        for old in sorted(olds):
            lines.append(f"supersession|{new}|{old}")
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# writing
# ---------------------------------------------------------------------------


def _update_draft(
    context: KnowledgeRequestContext,
    spec: BundlePage,
    *,
    client: str,
    alias: str,
    rewrite: bool,
) -> int:
    """Rewrite an undecided draft this lane authored, under the row lock.

    Returns the number of claims proposed (a claim nobody has decided is the machine's too).
    """

    page = _locked_draft(context, spec.slug, client=client, alias=alias)
    if rewrite:
        page.page_type = spec.page_type
        page.title = spec.title
        page.body = spec.body
        page.as_of = datetime.fromisoformat(spec.as_of)
        page.save(
            update_fields=["page_type", "title", "body", "as_of", "page_group", "updated_at"]
        )
        _write_page_state(page, spec)
    proposed = 0
    for claim in _missing_claims_in_page(spec, _claims_of(page)):
        brain_review.propose_claim(
            context,
            slug=page.slug,
            text=claim.text,
            source_ref=claim.source_ref,
            observed_at=datetime.fromisoformat(claim.observed_at),
            confidence=claim.confidence,
        )
        proposed += 1
    return proposed


def _withdraw_draft(
    context: KnowledgeRequestContext, *, by_slug: str, client: str, row: DeltaRow, alias: str
) -> None:
    """Withdraw an undecided draft this lane authored: never a delete, never a decision."""

    page = _locked_draft(context, by_slug, client=client, alias=alias)
    page.status = BrainPage.Status.OPEN
    page.retired_reason = row.reason
    page.retired_by = context.actor_id
    page.save(update_fields=["status", "retired_reason", "retired_by", "updated_at"])


def _locked_draft(
    context: KnowledgeRequestContext, slug: str, *, client: str, alias: str
) -> BrainPage:
    """The page, locked, re-checked as an undecided draft this lane wrote."""

    page = (
        scoped(BrainPage, context)
        .select_for_update()
        .filter(slug=slug)
        .first()
    )
    if page is None:
        raise BrainBundleConflict(
            f"page {slug!r} disappeared between the plan and the write; nothing else was written"
        )
    if page.status != BrainPage.Status.PROPOSED or BrainReviewDecision.objects.for_organization(
        context.organization_id
    ).filter(page=page, claim__isnull=True).exists():
        raise BrainBundleConflict(
            f"page {slug!r} was accepted or decided while this run was writing; nothing else "
            "was written — run the dry run again"
        )
    if not _ours(page, client=client):
        raise BrainBundleConflict(
            f"page {slug!r} was not written by this client's bundle lane; "
            "nothing else was written"
        )
    if BrainPageRevision.objects.for_organization(context.organization_id).filter(
        page=page
    ).exists():
        # The planner refuses a revised draft; re-check it inside the lock, because a
        # revision can be written between the plan and this write.
        raise BrainBundleConflict(
            f"page {slug!r} gained a revision while this run was writing; nothing else was "
            "written — run the dry run again"
        )
    return page


def _write_links(context: KnowledgeRequestContext, *, rows: Sequence[DeltaRow]) -> int:
    """The delta's links: the loader's ONE writer, over this run's missing identities."""

    if not rows:
        return 0
    return brain_bundle.write_missing_links(
        context,
        links=[
            BundleLink(
                source=row.slug,
                target=row.target,
                anchor=row.anchor,
                predicate=row.predicate or None,
            )
            for row in rows
        ],
        slugs=sorted({row.slug for row in rows} | {row.target for row in rows}),
    )


# ---------------------------------------------------------------------------
# small readers
# ---------------------------------------------------------------------------


def _claims_of(page: BrainPage) -> list[BrainClaim]:
    return [
        claim
        for claim in page.claims.all()
        if claim.status != BrainClaim.Status.RETIRED
    ]


def _missing_claims_in_page(spec: BundlePage, claims: Sequence[BrainClaim]) -> list[Any]:
    present = {claim.text for claim in claims}
    return [claim for claim in spec.claims if claim.text not in present]


def _ours(page: BrainPage, *, client: str) -> bool:
    return str(page.author_ref or "").startswith(_author_prefix(client))


def _drop_reason(slug: str, recorded: Any) -> str:
    entry = recorded if isinstance(recorded, Mapping) else {}
    reason = str(entry.get("reason") or "").strip()
    return reason or f"the curated bundle dropped {slug!r}"


__all__ = [
    "ACTIONS",
    "ACTION_DRAFT_RETYPE",
    "ACTION_DRAFT_UPDATE",
    "ACTION_DRAFT_WITHDRAW",
    "ACTION_LINK",
    "ACTION_NEW_PAGE",
    "BundleDeltaPlan",
    "DELTA_SCHEMA",
    "DeltaRow",
    "STATES",
    "STATE_ALREADY_RETIRED",
    "STATE_IDENTICAL",
    "STATE_REQUIRES_STAGE2",
    "apply_delta",
    "plan_delta",
]

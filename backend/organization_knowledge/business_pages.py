"""Versioned business document schemas on existing native Brain records."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import TYPE_CHECKING, Literal, TypedDict, cast
from uuid import UUID

from django.utils import timezone
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .models import BRAIN_PAGE_TYPES
from .services import KnowledgeRequestContext, KnowledgeServiceError

if TYPE_CHECKING:
    from ._wiki_catalog_sources import Budget


class BusinessMetadataPayload(TypedDict):
    schema_version: Literal[1]
    type: Literal["voice-and-rules"]
    owner: str
    sources: list[str]
    confidence: Literal["human-stated", "agent-inferred", "unverified"]
    last_verified: str | None
    review_ttl: int | None
    visibility: Literal["org"]
    supersedes: None


PAGE_CATALOG: dict[str, tuple[str, str]] = {
    **{
        key: ("Company", "evergreen")
        for key in (
            "company-description",
            "org-hierarchy",
            "user",
            "product",
            "pricing",
        )
    },
    **{
        key: ("Market", "evergreen")
        for key in ("icp", "persona", "segment", "competitor", "customer-proof")
    },
    **{
        key: ("Story", "evergreen")
        for key in (
            "positioning",
            "messaging",
            "battle-card",
            "objection",
            "voice-and-rules",
            "glossary",
        )
    },
    **{
        key: ("Motion", "learned")
        for key in ("gtm-motion", "talk-track", "sequence-pattern")
    },
    "decision": ("Memory", "log"),
    "preference": ("Memory", "evergreen"),
    "open-question": ("Support", "log"),
    "conflict": ("Support", "log"),
    **{
        key: ("Support", "evergreen")
        for key in ("goal-metric", "buying-signal", "guardrail", "tech-stack")
    },
}


#: The label a reader sees for each page type, keyed by the type the catalog carries.
#: It is ``models.BRAIN_PAGE_TYPES``, not a second copy: two label maps is how "ICP"
#: became "Icp" in the library search.
BRAIN_PAGE_LABELS: dict[str, str] = dict(BRAIN_PAGE_TYPES)

#: The six groups a typed page belongs to, in reading order. The wire key is the
#: lower-case form of the group word :data:`PAGE_CATALOG` declares, so the table above
#: stays the one place a page's group is written down.
PAGE_GROUPS_ON_WIRE: tuple[str, ...] = tuple(
    dict.fromkeys(group.lower() for group, _behaviour in PAGE_CATALOG.values())
)

#: The three behaviours a typed page has, in the order a reader meets them.
PAGE_BEHAVIOURS: tuple[str, ...] = ("evergreen", "learned", "log")

#: Every declared page type, in the order the one table above declares it.
PAGE_TYPE_KEYS: tuple[str, ...] = tuple(PAGE_CATALOG)

#: The order a reader meets the typed pages: the six groups in
#: :data:`PAGE_GROUPS_ON_WIRE` order, then the order :data:`PAGE_CATALOG` declares the
#: type inside its group. Derived, never written down a second time, and a page whose
#: type the catalog does not declare has no rank at all.
PAGE_TYPE_ORDER: tuple[str, ...] = tuple(
    sorted(
        PAGE_TYPE_KEYS,
        key=lambda key: (
            PAGE_GROUPS_ON_WIRE.index(PAGE_CATALOG[key][0].lower()),
            PAGE_TYPE_KEYS.index(key),
        ),
    )
)

#: A declared type's place in that order.
PAGE_TYPE_RANK: dict[str, int] = {key: rank for rank, key in enumerate(PAGE_TYPE_ORDER)}


class BrainTypePayload(TypedDict):
    """One typed Brain page on the wire: its own type, its label and where it belongs."""

    key: str
    label: str
    group: str
    behaviour: str


def page_group(page_type: str | None) -> str | None:
    """The wire group of one native Brain page type, or ``None`` for an untyped page."""

    entry = PAGE_CATALOG.get(str(page_type or "").strip())
    return entry[0].lower() if entry is not None else None


def brain_type_for(page_type: str | None) -> BrainTypePayload | None:
    """The typed page a native Brain page declares, derived from the one catalog.

    ``None`` is an answer, not a failure: ten ``BRAIN_PAGE_TYPES`` keys (``index``,
    ``outcome`` and the eight provider-facing types) are pages without a business type,
    and a read that invented a group for them would file a page where nobody put it.
    """

    key = str(page_type or "").strip()
    entry = PAGE_CATALOG.get(key)
    if entry is None:
        return None
    group, behaviour = entry
    label = BRAIN_PAGE_LABELS.get(key)
    if label is None:
        raise ValueError(f"Brain page type {key!r} declares no label")
    return {"key": key, "label": label, "group": group.lower(), "behaviour": behaviour}


class BusinessMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1]
    type: Literal["voice-and-rules"]
    owner: str = Field(min_length=1, max_length=200)
    sources: list[str] = Field(max_length=10)
    confidence: Literal["human-stated", "agent-inferred", "unverified"]
    last_verified: str | None
    review_ttl: int | None = Field(ge=1, le=3650)
    visibility: Literal["org"]
    supersedes: str | None

    @field_validator("owner")
    @classmethod
    def named_owner(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError("owner must name one accountable person")
        return value

    @field_validator("last_verified")
    @classmethod
    def verified_date(cls, value: str | None) -> str | None:
        if value is not None:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value or parsed > timezone.now().date():
                raise ValueError("last_verified must be a real date not in the future")
        return value

    @field_validator("sources")
    @classmethod
    def exact_sources(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("sources must be unique accepted revision ids")
        for value in values:
            if str(UUID(value)) != value:
                raise ValueError("sources must be canonical revision ids")
        return values

    @field_validator("supersedes")
    @classmethod
    def no_supersession_yet(cls, value: str | None) -> str | None:
        if value is not None:
            raise ValueError(
                "page supersession is not supported by this schema version"
            )
        return value

    @model_validator(mode="after")
    def explicit_gaps(self) -> BusinessMetadata:
        if not self.sources and (
            self.confidence != "unverified" or self.last_verified is not None
        ):
            raise ValueError(
                "missing sources require unverified confidence and no verification date"
            )
        return self


def parse_metadata(value: object) -> BusinessMetadata | None:
    if value is None:
        return None
    try:
        return BusinessMetadata.model_validate(value)
    except ValidationError as exc:
        raise KnowledgeServiceError(f"Invalid business metadata: {exc}") from exc


def authorize_sources(
    context: KnowledgeRequestContext,
    value: object,
    *,
    historical: bool,
    budget: Budget | None = None,
    evidence_by_revision: Mapping[UUID, list[UUID] | None] | None = None,
) -> BusinessMetadata | None:
    from ._wiki_catalog_sources import (
        BATCH,
        Budget,
        ClaimProgress,
        claim_metadata,
        require_fresh,
        verify_claim,
    )
    from .services import KnowledgeAuthorizationError

    metadata = parse_metadata(value)
    if metadata is None:
        return None
    from .services import _validate_context

    if metadata.sources:
        _validate_context(context, write=False)
    remaining = budget if budget is not None else Budget()
    for source in metadata.sources:
        uid = UUID(source)
        evidence_override: list[UUID] | None = None
        if evidence_by_revision is not None and remaining.rows > 1:
            meta = claim_metadata(context, uid, historical=historical)
            if meta is not None:
                preloaded = evidence_by_revision.get(meta.source_revision_id)
                if isinstance(preloaded, list) and len(preloaded) < min(
                    BATCH, remaining.rows - 1
                ):
                    remaining.take(len(preloaded))
                    evidence_override = preloaded
        visible, expiry = verify_claim(
            context,
            ClaimProgress(revision_id=uid, historical=historical),
            remaining,
            evidence=evidence_override,
        )
        if visible is not True:
            raise KnowledgeAuthorizationError(
                "A cited source is unavailable or could not be completely verified."
            )
        require_fresh(expiry)
    return metadata


def metadata_payload(value: object) -> BusinessMetadataPayload | None:
    parsed = parse_metadata(value)
    return (
        cast(BusinessMetadataPayload, parsed.model_dump(mode="json"))
        if parsed
        else None
    )


class DecisionContextSpec(BaseModel):
    """Structured decision rationale ('the why') stored under BrainPage.facets['decision_context']."""

    model_config = ConfigDict(extra="forbid", strict=True)
    rationale: str = Field(min_length=1, max_length=4000)
    alternatives_considered: list[str] = Field(default_factory=list, max_length=20)
    outcome_refs: list[str] = Field(default_factory=list, max_length=20)
    playbook_refs: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("rationale")
    @classmethod
    def nonempty_rationale(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("rationale must not be blank")
        return text

    @field_validator("alternatives_considered", "outcome_refs", "playbook_refs")
    @classmethod
    def clean_list_items(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in values:
            text = item.strip()
            if not text or len(text) > 500:
                raise ValueError("list items must be non-blank strings of at most 500 chars")
            cleaned.append(text)
        return cleaned


class CatalogPageProposal(BaseModel):
    """Typed proposal specification for all 27 PAGE_CATALOG types mapped to live BrainPage columns."""

    model_config = ConfigDict(extra="forbid", strict=True)
    page_type: str = Field(min_length=1, max_length=60)
    confidence: Literal["human-stated", "agent-inferred", "unverified"] = "unverified"
    last_verified: str | None = None
    review_ttl: int | None = Field(default=None, ge=1, le=3650)
    visibility: Literal["org", "team", "role"] = "org"
    visibility_team_key: str = Field(default="", max_length=100)
    visibility_roles: list[str] | None = None
    supersedes: str | None = None
    source_refs: list[str] = Field(default_factory=list, max_length=10)
    decision_context: DecisionContextSpec | None = None

    @field_validator("page_type")
    @classmethod
    def catalog_page_type(cls, value: str) -> str:
        key = value.strip()
        if key not in PAGE_CATALOG:
            raise ValueError(f"page_type must be one of the 27 declared PAGE_CATALOG types, got {value!r}")
        return key

    @field_validator("last_verified")
    @classmethod
    def verified_date(cls, value: str | None) -> str | None:
        if value is not None:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value or parsed > timezone.now().date():
                raise ValueError("last_verified must be a real date not in the future")
        return value

    @field_validator("source_refs")
    @classmethod
    def exact_source_refs(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("source_refs must be unique accepted revision ids")
        for value in values:
            if str(UUID(value)) != value:
                raise ValueError("source_refs must be canonical revision ids")
        return values

    @field_validator("supersedes")
    @classmethod
    def canonical_supersedes(cls, value: str | None) -> str | None:
        if value is not None:
            if str(UUID(value)) != value:
                raise ValueError("supersedes must be a canonical UUID")
        return value

    @model_validator(mode="after")
    def explicit_gaps_and_visibility(self) -> CatalogPageProposal:
        if not self.source_refs and (
            self.confidence != "unverified" or self.last_verified is not None
        ):
            raise ValueError(
                "missing source_refs require unverified confidence and no verification date"
            )
        if self.visibility == "team" and not self.visibility_team_key.strip():
            raise ValueError("team visibility requires a non-blank visibility_team_key")
        if self.visibility == "role" and not self.visibility_roles:
            raise ValueError("role visibility requires at least one role in visibility_roles")
        return self

    def live_page_fields(self, existing_facets: dict[str, object] | None = None) -> dict[str, object]:
        """Return the validated live-page column dictionary for BrainPage creation."""
        group_entry = PAGE_CATALOG[self.page_type]
        facets = dict(existing_facets or {})
        if self.decision_context is not None:
            facets["decision_context"] = self.decision_context.model_dump(mode="json")
        return {
            "page_type": self.page_type,
            "page_group": group_entry[0].lower(),
            "confidence": self.confidence,
            "last_verified": date.fromisoformat(self.last_verified) if self.last_verified else None,
            "review_ttl": self.review_ttl,
            "visibility": self.visibility,
            "visibility_team_key": self.visibility_team_key.strip(),
            "visibility_roles": list(self.visibility_roles) if self.visibility_roles is not None else None,
            "supersedes": self.supersedes or "",
            "source_refs": list(self.source_refs) if self.source_refs else None,
            "facets": facets if facets else None,
        }


def parse_catalog_proposal(value: object) -> CatalogPageProposal | None:
    if value is None:
        return None
    if isinstance(value, CatalogPageProposal):
        return value
    try:
        return CatalogPageProposal.model_validate(value)
    except ValidationError as exc:
        raise KnowledgeServiceError(f"Invalid catalog page proposal: {exc}") from exc


def authorize_catalog_proposal(
    context: KnowledgeRequestContext,
    value: object,
    *,
    historical: bool = False,
    budget: Budget | None = None,
) -> CatalogPageProposal | None:
    """Validate a CatalogPageProposal and authorize its source_refs through verify_claim/require_fresh."""
    from ._wiki_catalog_sources import (
        Budget,
        ClaimProgress,
        require_fresh,
        verify_claim,
    )
    from .services import KnowledgeAuthorizationError, _validate_context

    proposal = parse_catalog_proposal(value)
    if proposal is None:
        return None
    if proposal.source_refs:
        _validate_context(context, write=False)
    remaining = budget if budget is not None else Budget()
    for source in proposal.source_refs:
        visible, expiry = verify_claim(
            context,
            ClaimProgress(revision_id=UUID(source), historical=historical),
            remaining,
        )
        if visible is not True:
            raise KnowledgeAuthorizationError(
                "A cited source is unavailable or could not be completely verified."
            )
        require_fresh(expiry)
    return proposal


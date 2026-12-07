"""Playbooks and governed motion briefs: the pinned Phase 3 knowledge documents.

A ``Playbook`` row is one immutable revision of a motion framework document
identified by ``(organization, slug)``; edits mint a new revision row and
running briefs hold immutable revision pointers (PRD A3), so a pinned revision
can never change under a brief. ``Brief`` rows are immutable revisions of one
motion-brief document identified by ``brief_ref``. This is the same
append-only discipline as the accepted-knowledge history around it.

``ChainStage`` is the embedded JSON stage type carried on ``Playbook.chain``.

Save-time rules (PRD A2): a required slot must carry a source-role binding or
an explicit operator-authored ``default_rule``; an unbound required slot
refuses the document save (``create_playbook_revision`` validates before any
row is written, so a refusal writes nothing).

No provider, module, engine, or agent imports belong here.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connections, models, transaction
from django.db.models import Q

from tenancy.connection_manager import current_tenant_db_alias

from .models import ImmutableKnowledgeRecord

#: Playbook document folder grouping (PRD A1) is rendered from this prefix in
#: the wiki subject namespace: ``playbook:<slug>``.
PLAYBOOK_SUBJECT_PREFIX = "playbook:"
BRIEF_SUBJECT_PREFIX = "motion_brief:"

_SLOT_KEY_TOKEN = re.compile(r"^[a-z0-9][a-z0-9_]{0,119}$")
_SLUG_TOKEN = re.compile(r"^[a-z0-9][a-z0-9-]{0,254}$")
_SELECTOR_TOKEN = re.compile(r"^[^.\s][^.\n]{0,511}(\.[^.\s][^.\n]{0,511})*$")

#: Chain-stage transition triggers (PRD E2 recipient states plus the E2-lite
#: manual advance).
CHAIN_TRIGGERS: tuple[str, ...] = (
    "manual",
    "rsvp",
    "attended",
    "no_show",
    "demo_booked",
    "demo_no_show",
)

MAX_CHAIN_STAGES = 24
MAX_SLOTS = 64
MAX_EXEMPLARS = 50
MAX_BRIEF_APPROVALS = 50
MAX_BRIEF_ADJUSTMENTS = 50


@dataclass(frozen=True, slots=True)
class ChainStage:
    """One stage of a playbook-prescribed play chain (embedded on ``chain``)."""

    name: str
    trigger: str
    sequence_ref: str | None = None
    sequence_spec: Mapping[str, Any] | None = None
    exit: str | None = None
    wait_window: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, index: int = 0) -> "ChainStage":
        if not isinstance(raw, Mapping):
            raise ValidationError({f"chain[{index}]": "must be an object"})
        name = str(raw.get("name") or "").strip()
        trigger = str(raw.get("trigger") or "").strip()
        sequence_ref = raw.get("sequence_ref")
        sequence_spec = raw.get("sequence_spec")
        exit_state = raw.get("exit")
        wait_window = raw.get("wait_window")
        errors: dict[str, str] = {}
        if not name or len(name) > 120:
            errors["name"] = "must be 1-120 characters"
        if trigger not in CHAIN_TRIGGERS:
            errors["trigger"] = f"must be one of {', '.join(CHAIN_TRIGGERS)}"
        if sequence_ref is not None:
            sequence_ref = str(sequence_ref).strip()
            if not sequence_ref or len(sequence_ref) > 512:
                errors["sequence_ref"] = "must be null or 1-512 characters"
        if sequence_spec is not None and not isinstance(sequence_spec, Mapping):
            errors["sequence_spec"] = "must be null or an object"
        if exit_state is not None:
            exit_state = str(exit_state).strip()
            if not exit_state or len(exit_state) > 120:
                errors["exit"] = "must be null or 1-120 characters"
        if wait_window is not None:
            wait_window = str(wait_window).strip()
            if not wait_window or len(wait_window) > 64:
                errors["wait_window"] = "must be null or 1-64 characters"
        if errors:
            raise ValidationError({f"chain[{index}].{key}": value for key, value in errors.items()})
        return cls(
            name=name,
            trigger=trigger,
            sequence_ref=sequence_ref or None,
            sequence_spec=dict(sequence_spec) if sequence_spec is not None else None,
            exit=exit_state or None,
            wait_window=wait_window or None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "sequence_ref": self.sequence_ref,
            "sequence_spec": dict(self.sequence_spec) if self.sequence_spec is not None else None,
            "trigger": self.trigger,
            "exit": self.exit,
            "wait_window": self.wait_window,
        }


def parse_chain(value: Any) -> list[dict[str, Any]]:
    """Validate an embedded chain payload and return its normalized rows."""

    if not value:
        return []
    if not isinstance(value, (list, tuple)) or len(value) > MAX_CHAIN_STAGES:
        raise ValidationError(
            {"chain": f"must be a list of at most {MAX_CHAIN_STAGES} stages"}
        )
    return [ChainStage.from_dict(row, index=index).to_dict() for index, row in enumerate(value)]


def normalize_slot_key(value: Any, *, field_name: str = "key") -> str:
    key = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    if not _SLOT_KEY_TOKEN.fullmatch(key):
        raise ValidationError({field_name: "must be a lowercase slot key token"})
    return key


def normalize_slug(value: Any) -> str:
    slug = str(value or "").strip().lower().replace(" ", "-").replace("_", "-")
    if not _SLUG_TOKEN.fullmatch(slug):
        raise ValidationError({"slug": "must be a lowercase slug token"})
    return slug


def validate_required_slots(slots: Sequence[Mapping[str, Any]], bindings: Sequence[Mapping[str, Any]]) -> None:
    """A2: refuse a document whose required slot has no binding and no default."""

    binding_keys: set[str] = set()
    for raw in bindings:
        key = normalize_slot_key(raw.get("slot_key"), field_name="slot_key")
        if key in binding_keys:
            raise ValidationError({"source_bindings": f"slot {key} is bound more than once"})
        binding_keys.add(key)
    declared_keys: set[str] = set()
    for raw in slots:
        key = normalize_slot_key(raw.get("key"))
        if key in declared_keys:
            raise ValidationError({"slots": f"slot {key} is declared more than once"})
        declared_keys.add(key)
    for raw in bindings:
        key = normalize_slot_key(raw.get("slot_key"), field_name="slot_key")
        if key not in declared_keys:
            raise ValidationError({"source_bindings": f"slot {key} is bound but not declared"})
    for raw in slots:
        key = normalize_slot_key(raw.get("key"))
        if raw.get("required") and key not in binding_keys and not raw.get("default_rule"):
            raise ValidationError(
                {
                    "slots": (
                        f"required slot {key} has no source-role binding and no "
                        "explicit operator default"
                    )
                }
            )


class Playbook(ImmutableKnowledgeRecord):
    """One immutable revision of a governed motion playbook document."""

    all_objects = models.Manager()

    class MotionType(models.TextChoices):
        EVENT_INVITE = "event_invite", "Event invite"
        EVENT_REMINDER = "event_reminder", "Event reminder"
        POST_EVENT_FOLLOWUP = "post_event_followup", "Post-event follow-up"
        DEMO_ATTENDANCE = "demo_attendance", "Demo attendance"
        ABM_OUTBOUND = "abm_outbound", "ABM outbound"
        CUSTOM = "custom", "Custom"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        RETIRED = "retired", "Retired"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_playbook_revisions",
    )
    slug = models.SlugField(max_length=255)
    title = models.CharField(max_length=255)
    motion_type = models.CharField(max_length=40, choices=MotionType.choices)
    revision = models.PositiveIntegerField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    chain = models.JSONField(default=list, blank=True)
    exemplars = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "organization_knowledge_playbook"
        ordering = ["-revision", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "slug", "revision"],
                name="ok_playbook_revision_uniq",
            ),
            models.CheckConstraint(
                condition=Q(revision__gte=1),
                name="ok_playbook_revision_positive",
            ),
            models.CheckConstraint(
                condition=~Q(slug="") & ~Q(title=""),
                name="ok_playbook_slug_title_nonempty",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "slug", "-revision"],
                name="ok_playbook_slug_idx",
            ),
        ]

    def clean(self):
        errors: dict[str, str] = {}
        try:
            self.slug = normalize_slug(self.slug)
        except ValidationError as exc:
            errors.update(exc.message_dict)
        if not str(self.title or "").strip():
            errors["title"] = "must contain a non-whitespace value"
        try:
            self.chain = parse_chain(self.chain)
        except ValidationError as exc:
            errors.update(exc.message_dict)
        exemplars = self.exemplars if self.exemplars is not None else []
        if not isinstance(exemplars, list) or len(exemplars) > MAX_EXEMPLARS:
            errors["exemplars"] = f"must be a list of at most {MAX_EXEMPLARS} entries"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.title = str(self.title or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)


class PlaybookSlot(ImmutableKnowledgeRecord):
    """One declared slot on one playbook revision."""

    all_objects = models.Manager()

    class SlotType(models.TextChoices):
        TEXT = "text", "Text"
        DATE = "date", "Date"
        ENUM = "enum", "Enum"
        LIST = "list", "List"

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_playbook_slots",
    )
    playbook = models.ForeignKey(
        Playbook,
        on_delete=models.CASCADE,
        related_name="slots",
    )
    key = models.CharField(max_length=120)
    slot_type = models.CharField(max_length=20, choices=SlotType.choices)
    required = models.BooleanField(default=False)
    default_rule = models.TextField(null=True, blank=True)
    human_description = models.TextField()

    class Meta:
        db_table = "organization_knowledge_playbook_slot"
        ordering = ["key", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["playbook", "key"],
                name="ok_playbook_slot_key_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(human_description=""),
                name="ok_playbook_slot_description_nonempty",
            ),
        ]

    def clean(self):
        errors: dict[str, str] = {}
        if self.playbook_id and self.organization_id:
            if self.playbook.organization_id != self.organization_id:
                errors["playbook"] = "playbook and slot organizations must match"
        try:
            self.key = normalize_slot_key(self.key)
        except ValidationError as exc:
            errors.update(exc.message_dict)
        if self.default_rule is not None and not str(self.default_rule).strip():
            errors["default_rule"] = "must be null or a non-whitespace value"
        if not str(self.human_description or "").strip():
            errors["human_description"] = "must contain a non-whitespace value"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.default_rule = (
            str(self.default_rule).strip() if self.default_rule is not None else None
        )
        self.human_description = str(self.human_description or "").strip()
        self.full_clean()
        return super().save(*args, **kwargs)


class PlaybookSourceBinding(ImmutableKnowledgeRecord):
    """Deterministic source-role binding: one slot, one source, one selector."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_playbook_source_bindings",
    )
    playbook = models.ForeignKey(
        Playbook,
        on_delete=models.CASCADE,
        related_name="source_bindings",
    )
    slot_key = models.CharField(max_length=120)
    source_ref = models.CharField(max_length=512)
    selector = models.CharField(max_length=512)
    freshness_min = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "organization_knowledge_playbook_source_binding"
        ordering = ["slot_key", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["playbook", "slot_key"],
                name="ok_playbook_binding_slot_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(source_ref=""),
                name="ok_playbook_binding_source_nonempty",
            ),
            models.CheckConstraint(
                condition=~Q(selector=""),
                name="ok_playbook_binding_selector_nonempty",
            ),
        ]

    def clean(self):
        errors: dict[str, str] = {}
        if self.playbook_id and self.organization_id:
            if self.playbook.organization_id != self.organization_id:
                errors["playbook"] = "playbook and binding organizations must match"
        try:
            self.slot_key = normalize_slot_key(self.slot_key, field_name="slot_key")
        except ValidationError as exc:
            errors.update(exc.message_dict)
        self.source_ref = str(self.source_ref or "").strip()
        self.selector = str(self.selector or "").strip()
        if not self.source_ref or len(self.source_ref) > 512:
            errors["source_ref"] = "must be 1-512 characters"
        if not self.selector or not _SELECTOR_TOKEN.fullmatch(self.selector):
            errors["selector"] = "must be a dot-path field/excerpt selector"
        if self.freshness_min is not None and not isinstance(self.freshness_min, datetime):
            errors["freshness_min"] = "must be a timestamp or null"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class Brief(ImmutableKnowledgeRecord):
    """One immutable revision of a governed motion brief (the build instance)."""

    all_objects = models.Manager()

    organization = models.ForeignKey(
        "users.Organization",
        on_delete=models.CASCADE,
        related_name="knowledge_motion_briefs",
    )
    brief_ref = models.UUIDField(default=uuid.uuid4)
    playbook = models.ForeignKey(
        Playbook,
        on_delete=models.PROTECT,
        related_name="briefs",
    )
    playbook_revision_ref = models.PositiveIntegerField()
    bindings_resolved = models.JSONField(default=dict, blank=True)
    adjustments = models.JSONField(default=list, blank=True)
    approvals = models.JSONField(default=list, blank=True)
    revision = models.PositiveIntegerField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="knowledge_motion_briefs",
    )

    class Meta:
        db_table = "organization_knowledge_motion_brief"
        ordering = ["-revision", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "brief_ref", "revision"],
                name="ok_motion_brief_revision_uniq",
            ),
            models.CheckConstraint(
                condition=Q(revision__gte=1),
                name="ok_motion_brief_revision_positive",
            ),
            models.CheckConstraint(
                condition=Q(playbook_revision_ref__gte=1),
                name="ok_motion_brief_playbook_revision_positive",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "brief_ref", "-revision"],
                name="ok_motion_brief_ref_idx",
            ),
            models.Index(
                fields=["organization", "playbook"],
                name="ok_motion_brief_playbook_idx",
            ),
        ]

    def clean(self):
        errors: dict[str, str] = {}
        if self.playbook_id and self.organization_id:
            if self.playbook.organization_id != self.organization_id:
                errors["playbook"] = "playbook and brief organizations must match"
            elif self.playbook_revision_ref and self.playbook.revision != self.playbook_revision_ref:
                errors["playbook_revision_ref"] = "must equal the pinned playbook revision"
        if not isinstance(self.bindings_resolved, dict):
            errors["bindings_resolved"] = "must be an object of resolved slot values"
        if not isinstance(self.adjustments, list) or len(self.adjustments) > MAX_BRIEF_ADJUSTMENTS:
            errors["adjustments"] = f"must be a list of at most {MAX_BRIEF_ADJUSTMENTS} items"
        if not isinstance(self.approvals, list) or len(self.approvals) > MAX_BRIEF_APPROVALS:
            errors["approvals"] = f"must be a list of at most {MAX_BRIEF_APPROVALS} items"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


#: Display names are stored in CharField(255) snapshot columns.
BRIEF_DISPLAY_NAME_LIMIT = 255


def brief_display_name(brief: "Brief") -> str:
    """Human display name for a motion brief — never a bare ``brief_ref`` UUID.

    ``Brief`` carries no title of its own, so the honest name is composed from
    the pinned playbook. Fallback chain: playbook title -> playbook slug ->
    a generic label; a bare identifier is never emitted.
    """
    playbook = brief.playbook
    title = (getattr(playbook, "title", "") or "").strip()
    if not title:
        title = (getattr(playbook, "slug", "") or "").strip()
    if not title:
        return "Motion brief"
    return f"Motion brief — {title}"[:BRIEF_DISPLAY_NAME_LIMIT]


def create_playbook_revision(
    *,
    organization,
    slug: str,
    title: str,
    motion_type: str,
    slots: Sequence[Mapping[str, Any]],
    source_bindings: Sequence[Mapping[str, Any]],
    chain: Any = (),
    exemplars: Any = (),
    status: str = Playbook.Status.DRAFT,
) -> Playbook:
    """Write one playbook revision with its slots and bindings, or refuse (A2).

    Everything is validated (including binding source_ref/selector shape) before
    any row is written, and the mint is transactional -- a refusal writes
    nothing, so a revision is complete or absent. Revision selection and the
    mint run under a per-document advisory lock, so concurrent mints serialize
    into consecutive revisions. Each call mints the next revision number for
    ``(organization, normalized slug)``; existing revisions are never touched
    (A3).
    """

    slot_specs = _slot_specs(slots)
    binding_specs = _binding_specs(source_bindings)
    validate_required_slots(slot_specs, binding_specs)
    normalized_chain = parse_chain(chain)
    normalized_exemplars = list(exemplars or ())
    if len(normalized_exemplars) > MAX_EXEMPLARS:
        raise ValidationError({"exemplars": f"must be at most {MAX_EXEMPLARS} entries"})
    normalized_slug = normalize_slug(slug)
    playbook = Playbook(
        organization=organization,
        slug=normalized_slug,
        title=title,
        motion_type=motion_type,
        revision=1,
        status=status,
        chain=normalized_chain,
        exemplars=normalized_exemplars,
    )
    db_alias = current_tenant_db_alias()
    with transaction.atomic(using=db_alias):
        _advisory_lock_document(
            db_alias, f"playbook:{organization.pk}:{normalized_slug}"
        )
        existing = (
            Playbook.objects.using(db_alias)
            .filter(organization=organization, slug=normalized_slug)
            .order_by("-revision")
            .values_list("revision", flat=True)
            .first()
        )
        playbook.revision = int(existing or 0) + 1
        playbook.save(using=db_alias)
        for spec in slot_specs:
            PlaybookSlot(
                organization=organization,
                playbook=playbook,
                key=spec["key"],
                slot_type=spec["slot_type"],
                required=spec["required"],
                default_rule=spec["default_rule"],
                human_description=spec["human_description"],
            ).save(using=db_alias)
        for spec in binding_specs:
            PlaybookSourceBinding(
                organization=organization,
                playbook=playbook,
                slot_key=spec["slot_key"],
                source_ref=spec["source_ref"],
                selector=spec["selector"],
                freshness_min=spec["freshness_min"],
            ).save(using=db_alias)
    return playbook


def create_brief_revision(
    *,
    organization,
    playbook: Playbook,
    bindings_resolved: Mapping[str, Any],
    adjustments: Sequence[Any] = (),
    approvals: Sequence[Any] = (),
    brief_ref: uuid.UUID | str | None = None,
    created_by=None,
) -> Brief:
    """Write one motion-brief revision pinned to an immutable playbook revision.

    ``approvals`` is append-only: a successor revision must keep every
    previously recorded approval as a prefix (A3/B3).
    """

    if not isinstance(bindings_resolved, Mapping):
        raise ValidationError({"bindings_resolved": "must be an object of resolved slot values"})
    adjustments_list = list(adjustments or ())
    approvals_list = list(approvals or ())
    if len(adjustments_list) > MAX_BRIEF_ADJUSTMENTS:
        raise ValidationError({"adjustments": f"must be at most {MAX_BRIEF_ADJUSTMENTS} items"})
    if len(approvals_list) > MAX_BRIEF_APPROVALS:
        raise ValidationError({"approvals": f"must be at most {MAX_BRIEF_APPROVALS} items"})
    resolved_ref = uuid.UUID(str(brief_ref)) if brief_ref is not None else uuid.uuid4()
    db_alias = current_tenant_db_alias()
    with transaction.atomic(using=db_alias):
        _advisory_lock_document(db_alias, f"brief:{organization.pk}:{resolved_ref}")
        previous = (
            Brief.objects.using(db_alias)
            .filter(organization=organization, brief_ref=resolved_ref)
            .order_by("-revision")
            .first()
        )
        if previous is not None:
            prior_approvals = previous.approvals or []
            if approvals_list[: len(prior_approvals)] != prior_approvals:
                raise ValidationError(
                    {
                        "approvals": (
                            "approvals are append-only; recorded approvals cannot change"
                        )
                    }
                )
        brief = Brief(
            organization=organization,
            brief_ref=resolved_ref,
            playbook=playbook,
            playbook_revision_ref=playbook.revision,
            bindings_resolved=dict(bindings_resolved),
            adjustments=adjustments_list,
            approvals=approvals_list,
            revision=int(previous.revision) + 1 if previous is not None else 1,
            created_by=created_by,
        )
        brief.save(using=db_alias)
    return brief


def _advisory_lock_document(using: str, key: str) -> None:
    """Serialize concurrent revision mints per document identity.

    A per-document Postgres transaction-scoped advisory lock held from before
    the latest-revision read until commit, so two concurrent mints of one
    document produce consecutive immutable revisions instead of colliding on
    the (organization, slug, revision) unique constraint. Non-Postgres vendors
    keep the unique constraint as their only (fail-loud) backstop.
    """

    connection = connections[using]
    if connection.vendor != "postgresql":
        return
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    lock_id = int.from_bytes(digest[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])


def _slot_specs(slots: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    for raw in slots:
        if not isinstance(raw, Mapping):
            raise ValidationError({"slots": "each slot must be an object"})
        default_rule = raw.get("default_rule")
        if default_rule is not None:
            default_rule = str(default_rule).strip()
            if not default_rule:
                raise ValidationError({"slots": "default_rule must be null or non-whitespace"})
        specs.append(
            {
                "key": normalize_slot_key(raw.get("key")),
                "slot_type": str(raw.get("slot_type") or "").strip(),
                "required": bool(raw.get("required")),
                "default_rule": default_rule,
                "human_description": str(raw.get("human_description") or "").strip(),
            }
        )
    if len(specs) > MAX_SLOTS:
        raise ValidationError({"slots": f"must be at most {MAX_SLOTS} slots"})
    for spec in specs:
        if spec["slot_type"] not in PlaybookSlot.SlotType.values:
            raise ValidationError({"slots": f"slot {spec['key']} has an unknown slot_type"})
        if not spec["human_description"]:
            raise ValidationError({"slots": f"slot {spec['key']} needs a human_description"})
    return specs


def _binding_specs(bindings: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    for raw in bindings:
        if not isinstance(raw, Mapping):
            raise ValidationError({"source_bindings": "each binding must be an object"})
        freshness_min = raw.get("freshness_min")
        if freshness_min is not None and not isinstance(freshness_min, datetime):
            raise ValidationError({"source_bindings": "freshness_min must be a timestamp or null"})
        source_ref = str(raw.get("source_ref") or "").strip()
        selector = str(raw.get("selector") or "").strip()
        if not source_ref or len(source_ref) > 512:
            raise ValidationError(
                {"source_bindings": "source_ref must be 1-512 characters"}
            )
        if not selector or not _SELECTOR_TOKEN.fullmatch(selector):
            raise ValidationError(
                {
                    "source_bindings": (
                        "selector must be a dot-path field/excerpt selector"
                    )
                }
            )
        specs.append(
            {
                "slot_key": normalize_slot_key(raw.get("slot_key"), field_name="slot_key"),
                "source_ref": source_ref,
                "selector": selector,
                "freshness_min": freshness_min,
            }
        )
    return specs


__all__ = [
    "BRIEF_SUBJECT_PREFIX",
    "CHAIN_TRIGGERS",
    "Brief",
    "ChainStage",
    "MAX_CHAIN_STAGES",
    "MAX_EXEMPLARS",
    "MAX_SLOTS",
    "PLAYBOOK_SUBJECT_PREFIX",
    "Playbook",
    "PlaybookSlot",
    "PlaybookSourceBinding",
    "create_brief_revision",
    "create_playbook_revision",
    "brief_display_name",
    "normalize_slot_key",
    "normalize_slug",
    "parse_chain",
    "validate_required_slots",
]

"""Provision (or re-confirm) an organization's default Context Profile.

This is production tenant onboarding, the step that follows organization
creation. It creates at most one row in ``context_profiles_contextprofile`` per
organization using the ordinary application database credential; no DDL is
issued and no migration is run.

WHY THE SELECTABLE LINE IS THE OUTPUT
-------------------------------------
A readback that proves a row exists proves nothing an operator needs. The
runtime does not ask "is there a profile?" — it calls
``selectors.require_context_profile(organization=..., engine_key=..., surface_key=...)``
and fails closed on anything that selector rejects: inactive, engine mismatch,
surface mismatch, ambiguous, unreadable launch contract. A row can exist and be
rejected by every one of those, so a row-existence readback reproduces the
original outage silently.

So after writing, this command calls that exact selector and prints the verdict
as ``CONTEXT_PROFILE_SELECTABLE``. That line is the artifact. When it is
``false`` the typed ``reason_code`` is printed beside it, because a bare
``false`` tells an operator nothing about which of the five refusals fired.

ONE PROBE IS NOT A VERDICT
--------------------------
``--verify-surface`` and ``--verify-engine`` are repeatable and are zipped
positionally into ``(engine, surface)`` probe pairs, each of which gets its own
independent ``require_context_profile`` call and its own
``CONTEXT_PROFILE_VERDICT`` line.

The reason is that the baseline row binds four surfaces
(``provisioning.DEFAULT_APPLIES_TO_SURFACES``) and ``_validate_profile`` raises
``context_profile_surface_mismatch`` per surface, so a ``true`` on the default
pair — ``sequence_builder`` / ``outbound_engine`` — is SILENT about the other
three. ``research_engine`` is the one that matters: a baseline that is not
selectable there fails every agent-backed Research stage identically, which is
exactly the outage this command exists to detect. The four pairs an onboarding
caller should pass are the four real caller pairs of the product surface --
sequence building, content generation, the platform assistant, and the research
engine. The engine modules that own those call sites live in sibling slices;
the pair names are the contract they must agree on.

``CONTEXT_PROFILE_SELECTABLE`` stays the headline and is true only when EVERY
pair passed, so its meaning does not weaken as pairs are added. With no flags
the single default pair is probed and the output is unchanged.

THE JSON RECEIPT
----------------
``CONTEXT_PROFILE_RECEIPT_JSON`` carries the whole run as one line of compact
JSON, emitted ALONGSIDE the line-oriented block rather than replacing it. The
block is for a human reading a noisy RunTask log; the receipt is for a calling
command that must not parse prose.

It exists because ``provision_tenant`` composes this command across a surface
boundary — ``backend/tenancy/**`` may not import ``backend/context_profiles/**``
— so the only contract between them is this process's stdout, and a
``KEY=value`` block scraped across that boundary is an untyped contract that
breaks silently. The receipt is emitted BEFORE any ``CommandError`` is raised,
so a refused run still hands the caller a parsable verdict instead of only a
traceback. Its shape is versioned by ``schema_version``.

IDEMPOTENCY
-----------
A one-off ECS RunTask can be retried, so re-running with identical arguments is
a no-op that reports ``exists`` and re-prints the same ``CONTEXT_PROFILE_ID``
and an unchanged ``CONTEXT_PROFILE_CONTRACT_VERSION``. The unchanged
``contract_version`` is the proof no write happened: it rides into the resolved
knowledge-context binding checksum and into knowledge access receipts, so
bumping it on a re-run would invalidate replay evidence for runs that had not
changed.

FAIL-CLOSED BEHAVIOUR
---------------------
* an ``--org-id`` or ``--org-slug`` that resolves to nothing         -> error
* an ``--org-id`` and ``--org-slug`` naming different organizations  -> error
* ``--all-orgs`` combined with an explicit selector                  -> error
* ``--plan`` combined with ``--apply``                               -> error
* mismatched ``--verify-surface``/``--verify-engine`` counts         -> error
* an organization whose existing profile state must not be repaired  -> error

Nothing here creates an ``Organization``. Organization selection is resolution
only, from arguments or from an ordered ``Organization.objects`` scan.

``--plan`` IS THE NON-WRITING SINGLE-ORG PATH
----------------------------------------------
``--plan`` reports without writing for ANY selection, including an explicit
``--org-slug``/``--org-id``. It is additive: the default for an explicit
selection still writes, so no existing invocation changes behaviour.

It exists because the two flags previously meant different things.
``--all-orgs`` has always been a dry run unless ``--apply`` is given, but an
explicit selection ALWAYS wrote — omitting ``--apply`` was not a plan. A caller
whose own contract is "``--plan`` is the default and ``--apply`` gates every
write" therefore had no way to inspect one organization without provisioning it,
and ``--all-orgs`` is not a substitute: it reports every tenant on the cell into
what is supposed to be one tenant's receipt.

``--plan`` ALSO PREDICTS THE REFUSALS
--------------------------------------
A plan that cannot predict its own apply is the failure class this command
exists to remove, so ``--plan`` evaluates the two states
``ensure_default_context_profile`` refuses — a non-normalized launch contract on
the existing default, and the reserved slug held by a non-default row — and
reports ``refused`` with the same ``reason_code`` the applied run would raise,
having written nothing. ``test_plan_predicts_the_refusal_an_apply_would_raise``
pins that equivalence, which is what keeps the prediction from drifting away
from ``provisioning``.

This prediction is deliberately scoped to an explicit ``--plan``. The legacy
``--all-orgs`` dry run keeps its existing never-raises behaviour, because a
fleet report that starts aborting on one tenant's drift is a behaviour change to
a mode that already has callers.

``--all-orgs`` IS A DRY RUN BY DEFAULT
--------------------------------------
A fleet-wide write is not something to perform by typo, so ``--all-orgs``
reports what it would do and requires an explicit ``--apply`` to write. The scan
is ordered by primary key, so a batch interrupted part-way resumes on a re-run
without re-deciding the organizations it already handled — every per-organization
decision is create-if-absent, so a resumed run is a no-op over the prefix it
already wrote.

Usage::

    python manage.py create_context_profile --org-slug acme
    python manage.py create_context_profile --org-slug acme --plan
    python manage.py create_context_profile --org-id 82bbb46b-...-78ccb6c4d879
    python manage.py create_context_profile --all-orgs
    python manage.py create_context_profile --all-orgs --apply
    python manage.py create_context_profile --org-slug acme --plan \
        --verify-engine outbound_engine  --verify-surface sequence_builder \
        --verify-engine outbound_engine  --verify-surface content_generation \
        --verify-engine global_assistant --verify-surface aria_platform \
        --verify-engine research_engine  --verify-surface research_engine
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from context_profiles.models import ContextProfile
from context_profiles.launch_contracts import (
    ContextProfileWriteAdmissionError,
    collaborative_authoring_enabled,
)
from context_profiles.baseline_rollout import (
    RECEIPT_KEY as ROLLOUT_RECEIPT_KEY,
    apply_platform_baseline_activation,
    plan_platform_baseline_activation,
    refused_rollout,
)
from context_profiles.provisioning import (
    DEFAULT_PROFILE_SLUG,
    AUTHORING_PROFILE_SLUG,
    DefaultContextProfileConflict,
    default_context_profiles,
    ensure_default_context_profile,
)
from context_profiles.selectors import (
    ContextProfileSelectionError,
    context_profile_requirements,
    require_context_profile,
)
from users.models import Organization

# Defaults for the readback's selector probe. These name the surface and engine
# whose strict-profile runs this command exists to unblock; both are overridable
# and repeatable so the same readback can prove any set of bindings.
DEFAULT_VERIFY_SURFACE = "sequence_builder"
DEFAULT_VERIFY_ENGINE = "outbound_engine"

# ``created``/``exists`` are the applied-run vocabulary. ``absent`` occurs only
# in a non-writing run, where no row exists and none was written — the one case
# where neither applied value would be true.
STATUS_CREATED = "created"
STATUS_EXISTS = "exists"
STATUS_ABSENT = "absent"
STATUS_REFUSED = "refused"

MODE_PLAN = "plan"
MODE_APPLY = "apply"

# Bump only for a breaking change to the receipt. Consumers pin on this, so an
# additive field must NOT bump it and a removed or retyped field MUST.
RECEIPT_SCHEMA_VERSION = "context_profile_receipt.v1"
RECEIPT_KEY = "CONTEXT_PROFILE_RECEIPT_JSON"


def _unscoped_profiles():
    """Unscoped manager access, mirroring ``selectors._manager``.

    ``ContextProfile.objects`` is an ``OrganizationScopedManager``: with
    ``TENANT_SCOPED_MANAGERS_ENABLED`` on and no ambient tenant context it
    returns an empty queryset, so a management command reading through it
    concludes a populated organization has no profiles. Every read here is
    explicitly filtered by ``organization=`` instead.
    """

    return getattr(ContextProfile, "all_objects", ContextProfile._base_manager)


class Command(BaseCommand):
    help = (
        "Provision an organization's default Context Profile (idempotent) and "
        "print whether the runtime selector actually accepts it. The "
        "CONTEXT_PROFILE_SELECTABLE line is the output; CONTEXT_PROFILE_RECEIPT_JSON "
        "is the machine-readable receipt. --plan reports without writing."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--operation", choices=["provision", "activate-platform-baseline"], default="provision"
        )
        parser.add_argument("--expected-plan-sha256", default=None)
        parser.add_argument(
            "--org-id",
            action="append",
            default=[],
            dest="org_ids",
            help="Organization UUID. Repeatable.",
        )
        parser.add_argument(
            "--org-slug",
            action="append",
            default=[],
            dest="org_slugs",
            help="Organization slug. Repeatable.",
        )
        parser.add_argument(
            "--all-orgs",
            action="store_true",
            help=(
                "Every organization, ordered by primary key. Reports only unless "
                "--apply is also given."
            ),
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help=(
                "Required for --all-orgs to write. Redundant for an explicit "
                "--org-id/--org-slug selection, which always writes."
            ),
        )
        parser.add_argument(
            "--plan",
            action="store_true",
            help=(
                "Report without writing, for any selection including an explicit "
                "--org-id/--org-slug. Also predicts the refusals an applied run "
                "would raise. Cannot be combined with --apply."
            ),
        )
        parser.add_argument(
            "--verify-surface",
            action="append",
            default=[],
            dest="verify_surfaces",
            help=(
                "Surface key passed to require_context_profile. Repeatable; zipped "
                "positionally with --verify-engine into probe pairs. Default: "
                f"{DEFAULT_VERIFY_SURFACE}."
            ),
        )
        parser.add_argument(
            "--verify-engine",
            action="append",
            default=[],
            dest="verify_engines",
            help=(
                "Engine key passed to require_context_profile. Repeatable; zipped "
                "positionally with --verify-surface into probe pairs. Default: "
                f"{DEFAULT_VERIFY_ENGINE}."
            ),
        )

    def handle(self, *args, **options):
        if options.get("operation") == "activate-platform-baseline":
            return self._activate_baseline(options)
        if options.get("operation", "provision") != "provision":
            raise CommandError("invalid_mode")
        if options.get("expected_plan_sha256") is not None:
            raise CommandError("--expected-plan-sha256 is only valid for activation apply.")
        all_orgs = bool(options.get("all_orgs"))
        apply_flag = bool(options.get("apply"))
        plan_flag = bool(options.get("plan"))
        if plan_flag and apply_flag:
            raise CommandError(
                "--plan and --apply are contradictory. --plan reports without "
                "writing; --apply authorises writes. Pass exactly one."
            )

        org_ids = self._clean_org_ids(self._repeatable(options.get("org_ids")))
        org_slugs = self._clean_org_slugs(self._repeatable(options.get("org_slugs")))
        verify_pairs = self._resolve_verify_pairs(
            surfaces=self._repeatable(options.get("verify_surfaces")),
            engines=self._repeatable(options.get("verify_engines")),
        )

        organizations = self._resolve_organizations(
            all_orgs=all_orgs,
            org_ids=org_ids,
            org_slugs=org_slugs,
        )
        # Two independent reasons not to write, kept separate on purpose.
        # --plan suppresses writes for ANY selection. --all-orgs additionally
        # keeps its own gate: a fleet write must be asked for twice, while an
        # explicit selection is already an explicit intent.
        dry_run = plan_flag or (all_orgs and not apply_flag)
        # Refusal prediction is scoped to an explicit --plan so the legacy
        # --all-orgs dry run keeps its never-raises behaviour.
        predict_refusals = plan_flag

        counts = {
            STATUS_CREATED: 0,
            STATUS_EXISTS: 0,
            STATUS_ABSENT: 0,
            STATUS_REFUSED: 0,
        }
        selectable_true = 0
        refusals: list[str] = []
        entries: list[dict[str, Any]] = []

        for organization in organizations:
            entry = self._process(
                organization,
                dry_run=dry_run,
                predict_refusals=predict_refusals,
                verify_pairs=verify_pairs,
            )
            entries.append(entry)
            status = entry["status"]
            counts[status] = counts.get(status, 0) + 1
            if status == STATUS_REFUSED:
                refusals.append(entry["refusal_reason"])
            elif entry["selectable"]:
                selectable_true += 1

        self._summary(
            counts=counts,
            total=len(organizations),
            selectable_true=selectable_true,
            dry_run=dry_run,
        )
        # Emitted before the raise below: a refused run must still hand a
        # composing caller a parsable receipt, not only a traceback.
        self._emit_receipt(
            entries=entries,
            mode=MODE_PLAN if dry_run else MODE_APPLY,
            verify_pairs=verify_pairs,
            counts=counts,
            total=len(organizations),
            selectable_true=selectable_true,
        )

        if refusals:
            # Raised after every organization has been processed so a batch is
            # never abandoned half-way by one refusal: the operator gets the
            # full picture and a resumable tree.
            raise CommandError(
                f"{len(refusals)} organization(s) refused: {', '.join(sorted(set(refusals)))}. "
                "Nothing was repaired — resolve each refusal deliberately and re-run."
            )

    def _activate_baseline(self, options):
        if options.get("all_orgs"):
            raise CommandError("invalid_selection: activation requires one explicit organization.")
        org_ids = self._clean_org_ids(self._repeatable(options.get("org_ids")))
        org_slugs = self._clean_org_slugs(self._repeatable(options.get("org_slugs")))
        if len(org_ids) > 1 or len(org_slugs) > 1 or not (org_ids or org_slugs):
            raise CommandError("invalid_selection: activation requires one explicit organization.")
        organizations = self._resolve_organizations(
            all_orgs=False, org_ids=org_ids, org_slugs=org_slugs
        )
        if len(organizations) != 1:
            raise CommandError("invalid_selection")
        organization = organizations[0]
        apply = bool(options.get("apply"))
        mode = "apply" if apply else "plan"
        expected = options.get("expected_plan_sha256")
        # Resolve a real org first so a mode refusal can still emit a truthful
        # bounded receipt. No invented UUID for unresolvable parser selections.
        if (apply and options.get("plan")) or (not apply and expected is not None):
            receipt = refused_rollout(organization=organization, mode=mode, reason="invalid_mode")
        elif apply:
            receipt = apply_platform_baseline_activation(
                organization=organization,
                expected_plan_sha256=expected,
            )
        else:
            receipt = plan_platform_baseline_activation(organization=organization)
        self.stdout.write(f"{ROLLOUT_RECEIPT_KEY}=" + receipt.model_dump_json())
        if receipt.status == "refused":
            raise CommandError(receipt.reason_code)

    # -- argument validation ---------------------------------------------

    def _repeatable(self, raw: Any) -> list[Any]:
        """Normalize a repeatable flag's value to a list.

        A repeatable argument is reachable two ways and they do NOT agree.
        From the CLI, argparse's ``action="append"`` always produces a list.
        From ``call_command``, Django merges the caller's kwarg straight over
        the parsed default — ``defaults = dict(defaults._get_kwargs(),
        **arg_options)`` in ``django/core/management/__init__.py`` — without
        marshalling it, and it only routes a value through ``parse_args`` when
        the argument is ``required``. These are not.

        So ``call_command("create_context_profile", org_slug="acme")`` — the
        obvious spelling, and the one a composing command reaches for — lands a
        bare ``str`` on a dest the rest of this method iterates. Iterating it
        yields ``['a','c','m','e']``, four single-character slugs that resolve
        to nothing, and the operator gets a bewildering "No organization exists
        for --org-slug a, c, m, e".

        That matters more than a bad message here: ``provision_tenant`` composes
        this command across a surface boundary where the JSON receipt on stdout
        is the entire contract, so the failure would surface to it as "no
        parsable receipt" and point the operator at THIS command rather than at
        the call. Accepting a bare scalar is the fix; the CLI path is unchanged
        because it already passes a list.
        """

        if raw is None:
            return []
        if isinstance(raw, (str, bytes)):
            return [raw]
        if isinstance(raw, (list, tuple)):
            return list(raw)
        # A single uuid.UUID from a kwarg caller is a scalar too.
        return [raw]

    def _clean_org_ids(self, raw_values: list[str]) -> list[uuid.UUID]:
        cleaned: list[uuid.UUID] = []
        for raw in raw_values:
            candidate = str(raw or "").strip()
            if not candidate:
                raise CommandError("--org-id must not be empty when provided.")
            try:
                parsed = uuid.UUID(candidate)
            except (ValueError, AttributeError, TypeError):
                raise CommandError(
                    f"--org-id {raw!r} is not a well-formed UUID. Organization "
                    "identity is never guessed here."
                ) from None
            if parsed not in cleaned:
                cleaned.append(parsed)
        return cleaned

    def _clean_org_slugs(self, raw_values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in raw_values:
            candidate = str(raw or "").strip().lower()
            if not candidate:
                raise CommandError("--org-slug must not be empty when provided.")
            if candidate not in cleaned:
                cleaned.append(candidate)
        return cleaned

    def _clean_key(self, raw: Any, *, flag: str) -> str:
        key = str(raw or "").strip()
        if not key:
            raise CommandError(f"{flag} must not be empty.")
        return key

    def _resolve_verify_pairs(
        self,
        *,
        surfaces: list[str],
        engines: list[str],
    ) -> list[tuple[str, str]]:
        """Zip the repeatable verify flags into ordered ``(engine, surface)`` pairs.

        Omitting one flag entirely fills it with its default for every entry,
        which is what preserves the previous single-flag behaviour exactly.
        Supplying both with DIFFERENT counts is refused rather than zipped: a
        silent ``zip`` drops the unmatched tail and would report fewer verdicts
        than the operator asked for, which is the failure mode this whole matrix
        exists to prevent.
        """

        clean_surfaces = [self._clean_key(value, flag="--verify-surface") for value in surfaces]
        clean_engines = [self._clean_key(value, flag="--verify-engine") for value in engines]

        if not clean_surfaces and not clean_engines:
            return [(DEFAULT_VERIFY_ENGINE, DEFAULT_VERIFY_SURFACE)]
        if not clean_surfaces:
            clean_surfaces = [DEFAULT_VERIFY_SURFACE] * len(clean_engines)
        elif not clean_engines:
            clean_engines = [DEFAULT_VERIFY_ENGINE] * len(clean_surfaces)
        elif len(clean_surfaces) != len(clean_engines):
            raise CommandError(
                f"--verify-surface was given {len(clean_surfaces)} time(s) and "
                f"--verify-engine {len(clean_engines)} time(s). They are zipped "
                "positionally into (engine, surface) probe pairs, so the counts "
                "must match or one must be omitted entirely to take its default."
            )

        pairs: list[tuple[str, str]] = []
        for engine, surface in zip(clean_engines, clean_surfaces):
            pair = (engine, surface)
            # A repeated pair cannot produce a different verdict, and emitting it
            # twice would double-count it in the receipt.
            if pair not in pairs:
                pairs.append(pair)
        return pairs

    # -- organization resolution -----------------------------------------

    def _resolve_organizations(
        self,
        *,
        all_orgs: bool,
        org_ids: list[uuid.UUID],
        org_slugs: list[str],
    ) -> list[Organization]:
        if all_orgs and (org_ids or org_slugs):
            raise CommandError(
                "--all-orgs cannot be combined with --org-id/--org-slug. Choose a "
                "fleet run or an explicit selection, not both."
            )
        if all_orgs:
            # Deterministic order so an interrupted batch resumes over the same
            # sequence instead of re-deciding an arbitrary slice of it.
            return list(Organization.objects.order_by("id"))
        if not org_ids and not org_slugs:
            raise CommandError(
                "At least one --org-id or --org-slug is required, or --all-orgs "
                "for every organization."
            )

        by_id = self._resolve_by_ids(org_ids)
        by_slug = self._resolve_by_slugs(org_slugs)
        if org_ids and org_slugs:
            id_keys = {organization.id for organization in by_id}
            slug_keys = {organization.id for organization in by_slug}
            if id_keys != slug_keys:
                # The mismatched copy-paste case. Adopting the union would
                # provision an organization the operator never named.
                raise CommandError(
                    "--org-id and --org-slug name different organizations "
                    f"({len(id_keys - slug_keys)} selected only by id, "
                    f"{len(slug_keys - id_keys)} only by slug). Refusing to "
                    "guess which selection was meant; pass one or make them agree."
                )

        resolved: list[Organization] = []
        seen: set[Any] = set()
        for organization in [*by_id, *by_slug]:
            if organization.id in seen:
                continue
            seen.add(organization.id)
            resolved.append(organization)
        return resolved

    def _resolve_by_ids(self, org_ids: list[uuid.UUID]) -> list[Organization]:
        found = {
            organization.id: organization
            for organization in Organization.objects.filter(id__in=org_ids)
        }
        missing = [str(value) for value in org_ids if value not in found]
        if missing:
            # Fail closed. This command resolves organizations; it never creates
            # one, so an unknown id is an operator error, not a provisioning step.
            raise CommandError(
                f"No organization exists for --org-id {', '.join(missing)}. "
                "This command never creates an organization — run "
                "create_organization first."
            )
        return [found[value] for value in org_ids]

    def _resolve_by_slugs(self, org_slugs: list[str]) -> list[Organization]:
        found = {
            organization.slug: organization
            for organization in Organization.objects.filter(slug__in=org_slugs)
        }
        missing = [value for value in org_slugs if value not in found]
        if missing:
            raise CommandError(
                f"No organization exists for --org-slug {', '.join(missing)}. "
                "This command never creates an organization — run "
                "create_organization first."
            )
        return [found[value] for value in org_slugs]

    # -- per-organization work -------------------------------------------

    def _default_slugs(self, organization) -> set[str]:
        return set(default_context_profiles(organization).values_list("slug", flat=True))

    def _process(
        self,
        organization,
        *,
        dry_run: bool,
        predict_refusals: bool,
        verify_pairs: list[tuple[str, str]],
    ) -> dict[str, Any]:
        if dry_run:
            return self._report_dry_run(
                organization,
                predict_refusals=predict_refusals,
                verify_pairs=verify_pairs,
            )

        # Snapshot the defaults so a demotion can be reported rather than
        # inferred. ensure_default_context_profile only ever writes when the
        # organization holds no default, so a non-empty diff here means a
        # concurrent writer inserted one between the check and the insert.
        defaults_before = self._default_slugs(organization)
        try:
            profile, created = ensure_default_context_profile(organization=organization)
        except (DefaultContextProfileConflict, ContextProfileWriteAdmissionError) as exc:
            self._report_refusal(organization, reason_code=exc.reason_code)
            return self._entry(
                organization,
                status=STATUS_REFUSED,
                profile=None,
                verdicts=[],
                refusal_reason=exc.reason_code,
            )

        demoted = sorted(defaults_before - self._default_slugs(organization)) if created else []
        verdicts = self._selector_verdicts(organization, verify_pairs=verify_pairs)
        status = STATUS_CREATED if created else STATUS_EXISTS
        self._report_block(
            organization,
            profile=profile,
            status=status,
            verdicts=verdicts,
            demoted=demoted,
            dry_run=False,
        )
        return self._entry(
            organization,
            status=status,
            profile=profile,
            verdicts=verdicts,
            demoted=demoted,
        )

    def _report_dry_run(
        self,
        organization,
        *,
        predict_refusals: bool,
        verify_pairs: list[tuple[str, str]],
    ) -> dict[str, Any]:
        existing = default_context_profiles(organization).first()

        if predict_refusals:
            predicted = self._predicted_refusal(organization, existing)
            if predicted is not None:
                self._report_refusal(organization, reason_code=predicted)
                return self._entry(
                    organization,
                    status=STATUS_REFUSED,
                    profile=None,
                    verdicts=[],
                    refusal_reason=predicted,
                )

        # The selector is asked in both branches, including the absent one.
        # Hardcoding ``context_profile_missing`` for an absent row would be a
        # second implementation of a verdict the selector already owns, free to
        # drift away from it.
        verdicts = self._selector_verdicts(organization, verify_pairs=verify_pairs)
        status = STATUS_ABSENT if existing is None else STATUS_EXISTS
        self._report_block(
            organization,
            profile=existing,
            status=status,
            verdicts=verdicts,
            demoted=[],
            dry_run=True,
        )
        return self._entry(
            organization,
            status=status,
            profile=existing,
            verdicts=verdicts,
        )

    def _predicted_refusal(self, organization, existing) -> str | None:
        """The ``reason_code`` an applied run would raise, without writing.

        Mirrors ``provisioning.ensure_default_context_profile``'s two refusals in
        the same order it evaluates them. The equivalence is pinned by
        ``test_plan_predicts_the_refusal_an_apply_would_raise``, which is what
        keeps this from drifting away from the provisioner.
        """

        if existing is not None:
            try:
                normalized = context_profile_requirements(existing)
            except ContextProfileSelectionError:
                return "default_launch_contract_unreadable"
            if normalized != existing.launch_requirements:
                return "default_launch_contract_not_normalized"
            return None

        try:
            slug = (
                AUTHORING_PROFILE_SLUG
                if collaborative_authoring_enabled()
                else DEFAULT_PROFILE_SLUG
            )
        except ContextProfileWriteAdmissionError as exc:
            return exc.reason_code
        reserved = _unscoped_profiles().filter(organization=organization, slug=slug).first()
        if reserved is not None:
            # The reserved slug is occupied by a non-default row; the create path
            # refuses to promote it.
            return "default_slug_held_by_non_default"
        return None

    def _selector_verdicts(
        self,
        organization,
        *,
        verify_pairs: list[tuple[str, str]],
    ) -> list[dict[str, Any]]:
        """Ask the runtime selector once per pair, not the database.

        This is the whole point of the readback: ``require_context_profile`` is
        the function the Sequence Builder, content generation, global Aria and
        the Research leaf runner actually call, so its verdict is the only
        evidence that a provisioned row will be used. Each pair is independent —
        one binding can be selectable while another is not — so each gets its own
        call and its own reason code.
        """

        verdicts: list[dict[str, Any]] = []
        for engine_key, surface_key in verify_pairs:
            try:
                require_context_profile(
                    organization=organization,
                    engine_key=engine_key,
                    surface_key=surface_key,
                )
            except ContextProfileSelectionError as exc:
                verdicts.append(
                    {
                        "engine_key": engine_key,
                        "surface_key": surface_key,
                        "selectable": False,
                        "reason_code": exc.reason_code,
                    }
                )
                continue
            verdicts.append(
                {
                    "engine_key": engine_key,
                    "surface_key": surface_key,
                    "selectable": True,
                    "reason_code": "",
                }
            )
        return verdicts

    # -- receipt ----------------------------------------------------------

    def _entry(
        self,
        organization,
        *,
        status: str,
        profile,
        verdicts: list[dict[str, Any]],
        demoted: list[str] | None = None,
        refusal_reason: str = "",
    ) -> dict[str, Any]:
        return {
            "organization_id": str(organization.id),
            "organization_slug": organization.slug,
            "status": status,
            # True only when EVERY probed pair passed. An empty verdict list —
            # which only happens on a refusal, where nothing was probed — is
            # never selectable, so this can't read as a vacuous pass.
            "selectable": bool(verdicts) and all(item["selectable"] for item in verdicts),
            "refusal_reason": refusal_reason,
            "demoted_sibling_slugs": list(demoted or []),
            "profile": self._profile_payload(profile),
            "verdicts": verdicts,
        }

    def _profile_payload(self, profile) -> dict[str, Any] | None:
        if profile is None:
            return None
        return {
            "id": str(profile.id),
            "slug": profile.slug,
            "name": profile.name,
            "is_default": bool(profile.is_default),
            "is_active": bool(profile.is_active),
            "contract_version": int(profile.contract_version),
            "launch_schema_version": self._launch_schema(profile),
            # Carried because the reason code alone cannot distinguish "no
            # default at all" from "a default that is not bound to this
            # surface": on the default-selection path applies_to_surfaces is a
            # CANDIDATE FILTER (selectors.py:294-301), so both states raise
            # context_profile_missing. status plus this list is what separates
            # them, and a caller that may not import this app has no legal way
            # to make the second query itself.
            "applies_to_surfaces": list(profile.applies_to_surfaces or []),
            "applies_to_engines": list(profile.applies_to_engines or []),
        }

    def _emit_receipt(
        self,
        *,
        entries: list[dict[str, Any]],
        mode: str,
        verify_pairs: list[tuple[str, str]],
        counts: dict[str, int],
        total: int,
        selectable_true: int,
    ) -> None:
        receipt = {
            "schema_version": RECEIPT_SCHEMA_VERSION,
            "command": "create_context_profile",
            "mode": mode,
            "verify_pairs": [
                {"engine_key": engine, "surface_key": surface} for engine, surface in verify_pairs
            ],
            "organizations": entries,
            "summary": {
                "organizations": total,
                STATUS_CREATED: counts.get(STATUS_CREATED, 0),
                STATUS_EXISTS: counts.get(STATUS_EXISTS, 0),
                STATUS_ABSENT: counts.get(STATUS_ABSENT, 0),
                STATUS_REFUSED: counts.get(STATUS_REFUSED, 0),
                "selectable": selectable_true,
            },
        }
        # One line, compact, no embedded newline: the receipt has to survive
        # being grepped out of an interleaved log the same way every other
        # CONTEXT_PROFILE_ line does.
        self.stdout.write(
            f"{RECEIPT_KEY}="
            + json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        )

    # -- reporting -------------------------------------------------------

    def _report_block(
        self,
        organization,
        *,
        profile,
        status: str,
        verdicts: list[dict[str, Any]],
        demoted: list[str],
        dry_run: bool,
    ) -> None:
        rule = "=" * 68
        if status == STATUS_CREATED:
            style = self.style.SUCCESS
            headline = "CONTEXT PROFILE CREATED"
        elif status == STATUS_EXISTS:
            style = self.style.WARNING
            headline = "CONTEXT PROFILE ALREADY EXISTS"
        else:
            style = self.style.WARNING
            headline = "CONTEXT PROFILE ABSENT (dry run)"

        selectable = bool(verdicts) and all(item["selectable"] for item in verdicts)
        # The headline reason is the FIRST failing pair's, in probe order, so the
        # single pinned SELECTABLE_REASON line stays deterministic as pairs grow.
        reason_code = next(
            (item["reason_code"] for item in verdicts if not item["selectable"]),
            "",
        )

        self.stdout.write("")
        self.stdout.write(rule)
        self.stdout.write(style(headline))
        self.stdout.write(rule)
        # Machine-parsable block: one key per line, grep-able out of noisy
        # RunTask logs. CONTEXT_PROFILE_SELECTABLE is the line that matters.
        self.stdout.write(f"CONTEXT_PROFILE_ORGANIZATION_ID={organization.id}")
        self.stdout.write(f"CONTEXT_PROFILE_ORGANIZATION_SLUG={organization.slug}")
        if dry_run:
            self.stdout.write("CONTEXT_PROFILE_DRY_RUN=true")
        if profile is not None:
            self.stdout.write(f"CONTEXT_PROFILE_ID={profile.id}")
            self.stdout.write(f"CONTEXT_PROFILE_SLUG={profile.slug}")
            self.stdout.write(f"CONTEXT_PROFILE_NAME={profile.name}")
            self.stdout.write(f"CONTEXT_PROFILE_IS_DEFAULT={profile.is_default}")
            self.stdout.write(f"CONTEXT_PROFILE_IS_ACTIVE={profile.is_active}")
            self.stdout.write(f"CONTEXT_PROFILE_CONTRACT_VERSION={profile.contract_version}")
            self.stdout.write(f"CONTEXT_PROFILE_LAUNCH_SCHEMA={self._launch_schema(profile)}")
        # Repeatable, like CONTEXT_PROFILE_DEMOTED_SIBLING below: one line per
        # probed pair, engine:surface:selectable:reason with '-' for no reason,
        # so a four-pair run is four independently readable verdicts.
        for item in verdicts:
            self.stdout.write(
                "CONTEXT_PROFILE_VERDICT="
                f"{item['engine_key']}:{item['surface_key']}:"
                f"{'true' if item['selectable'] else 'false'}:"
                f"{item['reason_code'] or '-'}"
            )
        self.stdout.write(f"CONTEXT_PROFILE_SELECTABLE={'true' if selectable else 'false'}")
        if not selectable and reason_code:
            # Present only when there is a negative to report. A bare `false`
            # cannot say which of the selector's five refusals fired.
            self.stdout.write(f"CONTEXT_PROFILE_SELECTABLE_REASON={reason_code}")
        for slug in demoted:
            self.stdout.write(f"CONTEXT_PROFILE_DEMOTED_SIBLING={slug}")
        self.stdout.write(f"CONTEXT_PROFILE_STATUS={status}")
        self.stdout.write(rule)

    def _report_refusal(self, organization, *, reason_code: str) -> None:
        rule = "=" * 68
        self.stdout.write("")
        self.stdout.write(rule)
        self.stdout.write(self.style.ERROR("CONTEXT PROFILE REFUSED"))
        self.stdout.write(rule)
        self.stdout.write(f"CONTEXT_PROFILE_ORGANIZATION_ID={organization.id}")
        self.stdout.write(f"CONTEXT_PROFILE_ORGANIZATION_SLUG={organization.slug}")
        self.stdout.write("CONTEXT_PROFILE_SELECTABLE=false")
        self.stdout.write(f"CONTEXT_PROFILE_REFUSAL_REASON={reason_code}")
        self.stdout.write(f"CONTEXT_PROFILE_STATUS={STATUS_REFUSED}")
        self.stdout.write(rule)
        self.stdout.write(
            self.style.WARNING(
                "  note: nothing was written or repaired for this organization. "
                f"Reserved slug is {DEFAULT_PROFILE_SLUG!r}; promoting or "
                "rewriting an existing row is a deliberate operator action."
            )
        )

    def _launch_schema(self, profile) -> str:
        raw = getattr(profile, "launch_requirements", None)
        if not isinstance(raw, dict):
            return ""
        schema_version = raw.get("schema_version")
        return schema_version if isinstance(schema_version, str) else ""

    def _summary(
        self,
        *,
        counts: dict[str, int],
        total: int,
        selectable_true: int,
        dry_run: bool,
    ) -> None:
        rule = "=" * 68
        self.stdout.write("")
        self.stdout.write(rule)
        self.stdout.write(self.style.MIGRATE_HEADING("CONTEXT PROFILE SUMMARY"))
        self.stdout.write(rule)
        self.stdout.write(f"CONTEXT_PROFILE_SUMMARY_ORGANIZATIONS={total}")
        self.stdout.write(f"CONTEXT_PROFILE_SUMMARY_DRY_RUN={'true' if dry_run else 'false'}")
        self.stdout.write(f"CONTEXT_PROFILE_SUMMARY_CREATED={counts.get(STATUS_CREATED, 0)}")
        self.stdout.write(f"CONTEXT_PROFILE_SUMMARY_EXISTS={counts.get(STATUS_EXISTS, 0)}")
        self.stdout.write(f"CONTEXT_PROFILE_SUMMARY_ABSENT={counts.get(STATUS_ABSENT, 0)}")
        self.stdout.write(f"CONTEXT_PROFILE_SUMMARY_REFUSED={counts.get(STATUS_REFUSED, 0)}")
        self.stdout.write(f"CONTEXT_PROFILE_SUMMARY_SELECTABLE={selectable_true}")
        self.stdout.write(rule)
        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    "  note: dry run — nothing was written. Re-run with --apply to "
                    "provision the organizations reported as absent."
                )
            )
        self.stdout.write("")

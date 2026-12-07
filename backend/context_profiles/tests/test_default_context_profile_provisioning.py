"""Contract tests for default Context Profile provisioning.

The properties under test are the ones that decide whether a freshly
provisioned organization can run at all, and whether a second run can damage an
organization that already works:

* the provisioned launch contract is the model field default, byte for byte —
  never a hand-authored copy;
* the rendered context-profile block carries no platform-invented prose;
* re-running writes nothing and does not bump ``contract_version``;
* an operator's own default is never touched, demoted, or duplicated;
* the provisioned row is selectable on every surface whose caller fetches
  Organization Knowledge, including the global Aria platform surface and the
  Research engine surface.
"""

from __future__ import annotations

import json
from copy import deepcopy
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

import pytest

from context_profiles.models import ContextProfile, default_launch_requirements
from context_profiles.provisioning import DEFAULT_PROFILE_SLUG, ensure_default_context_profile
from context_profiles.selectors import (
    ContextProfileSelectionError,
    context_profile_requirements,
    require_context_profile,
)
from users.models import Organization


def _rows(organization):
    return ContextProfile.all_objects.filter(organization=organization).order_by("id")


def _snapshot(profile: ContextProfile) -> dict:
    """Every concrete field on the row, deep-copied.

    Deliberately NOT limited to ``ContextProfile.CONTRACT_FIELDS``. ``name`` is
    absent from that tuple, so a contract-field-only snapshot cannot see a
    rename, and ``contract_version`` does not advance for a non-contract field
    either — a writer that renamed an operator's profile would pass such a
    check silently. ``updated_at`` is ``auto_now``, so including it makes this a
    general "nothing was saved" probe rather than a list of guessed fields.

    Deep-copied because JSONField values are mutable containers: a shallow
    snapshot would compare a list against itself and pass regardless.
    """

    return {
        field.attname: deepcopy(getattr(profile, field.attname))
        for field in ContextProfile._meta.concrete_fields
    }


def _run_command(*args) -> str:
    out = StringIO()
    call_command("create_context_profile", *args, stdout=out, stderr=out)
    return out.getvalue()


def _parse(output: str) -> dict[str, str]:
    """Pull the machine-parsable CONTEXT_PROFILE_* block out of the log noise."""

    fields: dict[str, str] = {}
    for line in output.splitlines():
        if line.startswith("CONTEXT_PROFILE_") and "=" in line:
            key, _, value = line.partition("=")
            fields[key] = value
    return fields


@pytest.mark.django_db
def test_provisioned_contract_is_the_field_default_fixed_point(organization):
    """The launch contract must be the model default, asserted directly.

    Not asserted through the rendered pack: ``_render_context_profile`` is blind
    to ``launch_requirements`` and to ``slug``, so a rendered-output freeze
    cannot see this regression at all. Both assertions have to exist.
    """

    profile, created = ensure_default_context_profile(organization=organization)

    assert created is True
    assert profile.slug == DEFAULT_PROFILE_SLUG
    assert profile.slug == "organization-default"
    assert profile.name == "Organization Default"

    # The stored value is the field default itself, not a transcription of it.
    assert profile.launch_requirements == default_launch_requirements()
    # And the field default is a normalization fixed point: the runtime
    # normalizer returns it unchanged, so nothing rewrites it underneath a run.
    assert context_profile_requirements(profile) == default_launch_requirements()
    # The provisioner must never restate the contract; the model field default
    # is the single source. If this identity check fails, someone replaced the
    # callable default and the two assertions above became a copy of a copy.
    assert ContextProfile._meta.get_field("launch_requirements").default is (
        default_launch_requirements
    )

    # Survives a database round trip, so this is not an in-memory artefact.
    reloaded = ContextProfile.all_objects.get(pk=profile.pk)
    assert reloaded.launch_requirements == default_launch_requirements()
    assert reloaded.slug == "organization-default"

    # Fields the provisioner must leave to the model default.
    assert reloaded.description == ""
    assert reloaded.instructions == ""
    assert reloaded.constraints == {}
    assert reloaded.source_overrides == {}
    assert reloaded.profile_type == "general"
    assert reloaded.is_active is True
    assert reloaded.applies_to_surfaces == [
        "sequence_builder",
        "content_generation",
        "aria_platform",
        "research_engine",
    ]
    assert reloaded.applies_to_engines == []
    # The rationale lives here because metadata is carried but never rendered.
    assert reloaded.metadata["provisioned_by"].endswith("ensure_default_context_profile")


@pytest.mark.django_db
def test_provisioned_source_carries_no_authored_prompt_content(organization):
    """Nothing the platform invented may reach the model prompt.

    The source asserted this through ``ai_agents.context_pack``'s renderer,
    which this tree does not carry. The renderer's input is this app's
    ``to_context_pack_source()``, so the half that belongs to this app is
    asserted here: the provisioned row authors no description, instructions,
    constraints or overrides, and the lens it publishes is the model default.
    The renderer half travels with the agent slice when that slice lands.
    """

    profile, _ = ensure_default_context_profile(organization=organization)

    source = profile.to_context_pack_source()

    for prose_field in ("description", "instructions"):
        assert source[prose_field] == "", f"{prose_field} carries platform prose"
    assert source["constraints"] == {}
    assert source["source_overrides"] == {}
    assert source["dimension_filters"] == {
        "include": {},
        "exclude": {},
        "inherit_unscoped": True,
    }
    assert source["source_rules"] == {
        "eligible": [],
        "required": [],
        "suppressed": [],
        "weights": {},
    }
    assert source["conflict_policy"] == {
        "on_unresolved": "return_partial",
        "precedence": ["freshness", "weight"],
    }


@pytest.mark.django_db
def test_provisioning_is_idempotent_and_does_not_bump_contract_version(organization):
    """A second run must be a true no-op.

    An unchanged ``contract_version`` is the proof: it rides into the resolved
    knowledge-binding checksum and into knowledge access receipts, so a bump on
    a re-run silently invalidates replay evidence for runs that never changed.
    """

    first, first_created = ensure_default_context_profile(organization=organization)
    assert first_created is True
    assert first.contract_version == 1
    before = _snapshot(ContextProfile.all_objects.get(pk=first.pk))

    second, second_created = ensure_default_context_profile(organization=organization)

    assert second_created is False
    assert second.pk == first.pk
    assert _rows(organization).count() == 1
    reloaded = ContextProfile.all_objects.get(pk=first.pk)
    assert reloaded.contract_version == 1
    assert _snapshot(reloaded) == before


@pytest.mark.django_db
def test_provisioning_never_touches_an_existing_operator_default(organization):
    """An operator's chosen default survives byte-identically.

    ``ContextProfile.save()`` demotes siblings unconditionally on any save where
    ``is_default`` is True, so an update-shaped writer here would strip this row's
    default flag. Nothing may be written at all.
    """

    operator_default = ContextProfile.all_objects.create(
        organization=organization,
        name="Operator Chosen Motion",
        slug="operator-chosen-motion",
        profile_type="motion",
        instructions="Operator-authored guidance that must survive untouched.",
        applies_to_surfaces=["sequence_builder"],
        applies_to_engines=["outbound_engine"],
        is_default=True,
    )
    # Snapshot from a fresh read so the baseline is the stored row, not the
    # in-memory instance the writer happens to hold.
    before = _snapshot(ContextProfile.all_objects.get(pk=operator_default.pk))

    returned, created = ensure_default_context_profile(organization=organization)

    assert created is False
    assert returned.pk == operator_default.pk
    assert _rows(organization).count() == 1
    reloaded = ContextProfile.all_objects.get(pk=operator_default.pk)
    assert reloaded.is_default is True
    assert _snapshot(reloaded) == before
    assert reloaded.contract_version == before["contract_version"]
    # And no row was created at the reserved slug either.
    assert not ContextProfile.all_objects.filter(
        organization=organization, slug=DEFAULT_PROFILE_SLUG
    ).exists()


@pytest.mark.django_db
def test_provisioning_declines_when_another_default_exists_under_any_slug(organization):
    """The slug is irrelevant; the ``is_default`` flag is the whole test.

    This pins the interaction with a tenant-brain configuration command, which
    creates its own default under its own slug. Provisioning must decline
    against ANY existing default, not just one occupying the reserved slug,
    because creating a second default would either demote the operator's row or
    make the selector ambiguous.
    """

    unrelated_default = ContextProfile.all_objects.create(
        organization=organization,
        name="Unrelated Default",
        slug="an-unrelated-slug",
        profile_type="offering",
        applies_to_surfaces=["content_generation"],
        is_default=True,
    )
    before = _snapshot(ContextProfile.all_objects.get(pk=unrelated_default.pk))

    returned, created = ensure_default_context_profile(organization=organization)

    assert created is False
    assert returned.pk == unrelated_default.pk
    assert _rows(organization).count() == 1
    reloaded = ContextProfile.all_objects.get(pk=unrelated_default.pk)
    assert _snapshot(reloaded) == before
    assert reloaded.contract_version == before["contract_version"]
    assert reloaded.is_default is True


@pytest.mark.django_db
def test_provisioned_default_is_never_ambiguous(organization):
    """The row the runtime selector actually resolves.

    A row that exists but is rejected by ``require_context_profile`` reproduces
    the original outage silently, so existence is asserted through the selector.
    """

    profile, _ = ensure_default_context_profile(organization=organization)

    selected = require_context_profile(
        organization=organization,
        engine_key="outbound_engine",
        surface_key="sequence_builder",
    )

    assert selected.pk == profile.pk

    # Ambiguity is not merely absent now; provisioning cannot introduce it,
    # because a second call creates nothing.
    ensure_default_context_profile(organization=organization)
    again = require_context_profile(
        organization=organization,
        engine_key="outbound_engine",
        surface_key="sequence_builder",
    )
    assert again.pk == profile.pk


@pytest.mark.django_db
def test_provisioned_default_is_selected_on_the_aria_platform_surface(organization):
    """Global Aria resolves the same tenant-owned accepted-knowledge contract."""

    profile, _ = ensure_default_context_profile(organization=organization)

    selected = require_context_profile(
        organization=organization,
        engine_key="global_assistant",
        surface_key="aria_platform",
    )

    assert selected.pk == profile.pk


@pytest.mark.django_db
def test_provisioned_default_is_selected_on_the_research_engine_surface(organization):
    """Every agent-backed Research stage resolves the same baseline row.

    ``ai_agents.research_stage_agent_port._run`` loads accepted Organization
    Knowledge on ``surface_key="research_engine"`` before every leaf model call,
    and all four agent-backed stages route through it. A baseline that is not
    selectable here fails ``research_plan``, ``fact_extract``, ``gap_plan`` and
    ``contact_research`` identically, for every organization.

    The engine key is asserted as the runtime passes it rather than as a
    convenient stand-in: the leaf port sends ``research_engine`` for both, and a
    baseline that resolved only under some other engine key would pass a laxer
    test while the production path still failed.
    """

    profile, _ = ensure_default_context_profile(organization=organization)

    selected = require_context_profile(
        organization=organization,
        engine_key="research_engine",
        surface_key="research_engine",
    )

    assert selected.pk == profile.pk


@pytest.mark.django_db
def test_provisioning_is_organization_scoped(organization, organization_two):
    profile, created = ensure_default_context_profile(organization=organization)

    assert created is True
    assert _rows(organization).count() == 1
    assert _rows(organization_two).count() == 0
    assert profile.organization_id == organization.id

    with pytest.raises(ContextProfileSelectionError) as exc_info:
        require_context_profile(
            organization=organization_two,
            engine_key="outbound_engine",
            surface_key="sequence_builder",
        )
    assert exc_info.value.reason_code == "context_profile_missing"


@pytest.mark.django_db
@override_settings(TENANT_SCOPED_MANAGERS_ENABLED=True)
def test_command_works_with_scoped_managers_enabled_and_no_tenant_context(organization):
    """The trap this command must not fall into.

    In this tree ``ContextProfile.objects`` is an ``OrganizationScopedManager``
    (``tenancy.scoping`` replaces it at composition time): with scoped managers
    enabled and no ambient tenant context it returns ``.none()``, so a reader
    using it concludes a populated organization has no profiles and a writer
    using it re-creates rows. ``all_objects`` is the unscoped manager.
    Provisioning and the readback must go through ``all_objects`` with an
    explicit ``organization=`` filter.
    """

    # Precondition: the scoped manager really is blind here, so this test is
    # exercising the hazard and not a no-op.
    ContextProfile.all_objects.create(
        organization=organization,
        name="Scoped Manager Probe",
        slug="scoped-manager-probe",
    )
    assert ContextProfile.objects.filter(organization=organization).count() == 0
    assert ContextProfile.all_objects.filter(organization=organization).count() == 1

    fields = _parse(_run_command("--org-slug", organization.slug))

    assert fields["CONTEXT_PROFILE_STATUS"] == "created"
    assert fields["CONTEXT_PROFILE_SELECTABLE"] == "true"
    assert fields["CONTEXT_PROFILE_SLUG"] == DEFAULT_PROFILE_SLUG
    assert _rows(organization).count() == 2

    # And a re-run under the same conditions still sees the row it just wrote.
    rerun = _parse(_run_command("--org-slug", organization.slug))
    assert rerun["CONTEXT_PROFILE_STATUS"] == "exists"
    assert rerun["CONTEXT_PROFILE_ID"] == fields["CONTEXT_PROFILE_ID"]
    assert rerun["CONTEXT_PROFILE_CONTRACT_VERSION"] == (fields["CONTEXT_PROFILE_CONTRACT_VERSION"])
    assert _rows(organization).count() == 2


@pytest.mark.django_db
def test_readback_block_is_line_oriented(organization):
    """Every readback key must be parsable from one line on its own.

    Mirrors the ``ORGANIZATION_*`` block contract: automation greps these lines
    out of noisy task logs, so a key whose value wraps or shares a line is
    unreadable.
    """

    output = _run_command("--org-slug", organization.slug)
    fields = _parse(output)

    expected_keys = {
        "CONTEXT_PROFILE_ORGANIZATION_ID",
        "CONTEXT_PROFILE_ORGANIZATION_SLUG",
        "CONTEXT_PROFILE_ID",
        "CONTEXT_PROFILE_SLUG",
        "CONTEXT_PROFILE_NAME",
        "CONTEXT_PROFILE_IS_DEFAULT",
        "CONTEXT_PROFILE_IS_ACTIVE",
        "CONTEXT_PROFILE_CONTRACT_VERSION",
        "CONTEXT_PROFILE_LAUNCH_SCHEMA",
        "CONTEXT_PROFILE_SELECTABLE",
        "CONTEXT_PROFILE_STATUS",
    }
    assert expected_keys <= set(fields)

    # One key per line, exactly once each.
    block_lines = [
        line for line in output.splitlines() if line.startswith("CONTEXT_PROFILE_") and "=" in line
    ]
    emitted_keys = [line.partition("=")[0] for line in block_lines]
    for key in expected_keys:
        assert emitted_keys.count(key) == 1, f"{key} is not emitted exactly once"

    profile = ContextProfile.all_objects.get(organization=organization, slug=DEFAULT_PROFILE_SLUG)
    assert fields["CONTEXT_PROFILE_ORGANIZATION_ID"] == str(organization.id)
    assert fields["CONTEXT_PROFILE_ORGANIZATION_SLUG"] == organization.slug
    assert fields["CONTEXT_PROFILE_ID"] == str(profile.id)
    assert fields["CONTEXT_PROFILE_SLUG"] == DEFAULT_PROFILE_SLUG
    assert fields["CONTEXT_PROFILE_NAME"] == profile.name
    assert fields["CONTEXT_PROFILE_IS_DEFAULT"] == "True"
    assert fields["CONTEXT_PROFILE_IS_ACTIVE"] == "True"
    assert fields["CONTEXT_PROFILE_CONTRACT_VERSION"] == "1"
    assert fields["CONTEXT_PROFILE_LAUNCH_SCHEMA"] == "context-profile-launch.v2"
    assert fields["CONTEXT_PROFILE_STATUS"] == "created"
    # The line that matters: a row exists AND the runtime selector accepts it.
    assert fields["CONTEXT_PROFILE_SELECTABLE"] == "true"
    # No demotion happened, so the optional line must be absent entirely.
    assert "CONTEXT_PROFILE_DEMOTED_SIBLING" not in fields


@pytest.mark.django_db
def test_unknown_org_fails_closed_without_creating_an_organization(
    organization,
    organization_two,
):
    """Resolution only. This command never onboards a tenant."""

    org_count = Organization.objects.count()
    profile_count = ContextProfile.all_objects.count()

    with pytest.raises(CommandError):
        _run_command("--org-slug", "no-such-organization")
    with pytest.raises(CommandError):
        _run_command("--org-id", "8f14e45f-ea1c-4c3b-9f1d-6a2e3b4c5d6e")
    with pytest.raises(CommandError):
        _run_command("--org-id", "not-a-uuid")
    # Neither selector supplied and no --all-orgs.
    with pytest.raises(CommandError):
        _run_command()
    # An id and a slug naming DIFFERENT organizations is a refusal, not a union:
    # adopting both would provision an organization the operator never named.
    with pytest.raises(CommandError):
        _run_command("--org-slug", organization.slug, "--org-id", str(organization_two.id))
    # --all-orgs cannot be combined with an explicit selector.
    with pytest.raises(CommandError):
        _run_command("--all-orgs", "--org-slug", organization.slug)

    assert Organization.objects.count() == org_count
    assert ContextProfile.all_objects.count() == profile_count

    # The consistent-but-redundant pairing is accepted and provisions once.
    fields = _parse(_run_command("--org-slug", organization.slug, "--org-id", str(organization.id)))
    assert fields["CONTEXT_PROFILE_STATUS"] == "created"
    assert _rows(organization).count() == 1


# ---------------------------------------------------------------------------
# --plan, the four-verdict probe matrix, and the JSON receipt.
#
# These exist because ``provision_tenant`` composes this command across a
# surface boundary: ``backend/tenancy/**`` may not import
# ``backend/context_profiles/**``, so ``call_command`` plus this process's
# stdout is the entire contract between them.
# ---------------------------------------------------------------------------

# The four real caller pairs in the tree, in probe order. Asserted as the
# runtime passes them rather than as convenient stand-ins:
#   (outbound_engine, sequence_builder)   sequences.context_binding:86
#   (outbound_engine, content_generation) ai_agents.content_generator:5044
#   (global_assistant, aria_platform)     ai_agents.platform_chat_service:1366
#   (research_engine, research_engine)    ai_agents.research_stage_agent_port:293
FOUR_CALLER_PAIRS = (
    ("outbound_engine", "sequence_builder"),
    ("outbound_engine", "content_generation"),
    ("global_assistant", "aria_platform"),
    ("research_engine", "research_engine"),
)


def _pair_args(pairs=FOUR_CALLER_PAIRS) -> list[str]:
    args: list[str] = []
    for engine, surface in pairs:
        args.extend(["--verify-engine", engine, "--verify-surface", surface])
    return args


def _run_command_expecting_refusal(*args) -> str:
    """Run a command that must raise, and still return what it printed.

    The output matters as much as the exception: a refused run has to hand a
    composing caller a parsable receipt rather than only a traceback.
    """

    out = StringIO()
    with pytest.raises(CommandError):
        call_command("create_context_profile", *args, stdout=out, stderr=out)
    return out.getvalue()


def _receipt(output: str) -> dict:
    lines = [
        line for line in output.splitlines() if line.startswith("CONTEXT_PROFILE_RECEIPT_JSON=")
    ]
    assert len(lines) == 1, f"expected exactly one receipt line, got {len(lines)}"
    return json.loads(lines[0].partition("=")[2])


def _verdicts(output: str) -> dict[str, tuple[str, str]]:
    """Every ``CONTEXT_PROFILE_VERDICT`` line, keyed by ``engine:surface``.

    ``_parse`` cannot be used here: it is last-wins on a repeated key, and this
    key is deliberately repeatable — one line per probed pair, exactly like
    ``CONTEXT_PROFILE_DEMOTED_SIBLING``.
    """

    found: dict[str, tuple[str, str]] = {}
    for line in output.splitlines():
        if not line.startswith("CONTEXT_PROFILE_VERDICT="):
            continue
        engine, surface, selectable, reason = line.partition("=")[2].split(":")
        found[f"{engine}:{surface}"] = (selectable, reason)
    return found


@pytest.mark.django_db
def test_plan_reports_an_absent_profile_for_one_org_and_writes_nothing(organization):
    """The gap that made this surface a direct owner of the provisioning slice.

    ``--all-orgs`` was the only non-writing mode, and an explicit single-org
    selection ALWAYS wrote, so omitting ``--apply`` was not a plan. A caller
    whose own contract is "--plan is the default and --apply gates every write"
    had no way to inspect one organization without provisioning it.
    """

    output = _run_command("--org-slug", organization.slug, "--plan")
    fields = _parse(output)

    assert _rows(organization).count() == 0
    assert fields["CONTEXT_PROFILE_STATUS"] == "absent"
    assert fields["CONTEXT_PROFILE_DRY_RUN"] == "true"
    assert fields["CONTEXT_PROFILE_SELECTABLE"] == "false"
    # Not a hardcoded string: the reason comes from the selector itself, so it
    # cannot drift away from what the runtime would report.
    assert fields["CONTEXT_PROFILE_SELECTABLE_REASON"] == "context_profile_missing"

    # Additive, not a redefinition: the same selection without --plan still
    # writes, so no existing invocation changes behaviour.
    assert _parse(_run_command("--org-slug", organization.slug))["CONTEXT_PROFILE_STATUS"] == (
        "created"
    )
    assert _rows(organization).count() == 1


@pytest.mark.django_db
def test_plan_reports_an_existing_profile_without_touching_the_row(organization):
    profile, created = ensure_default_context_profile(organization=organization)
    assert created is True
    before = _snapshot(profile)

    fields = _parse(_run_command("--org-slug", organization.slug, "--plan"))

    assert fields["CONTEXT_PROFILE_STATUS"] == "exists"
    assert fields["CONTEXT_PROFILE_SELECTABLE"] == "true"
    assert fields["CONTEXT_PROFILE_ID"] == str(profile.id)

    profile.refresh_from_db()
    assert _snapshot(profile) == before
    assert _rows(organization).count() == 1


@pytest.mark.django_db
def test_plan_and_apply_together_are_refused(organization):
    """Contradictory intent is never resolved by precedence."""

    with pytest.raises(CommandError):
        _run_command("--org-slug", organization.slug, "--plan", "--apply")
    assert _rows(organization).count() == 0


@pytest.mark.django_db
def test_every_caller_pair_gets_its_own_independent_verdict(organization):
    """One probe is not a verdict.

    The default pair is ``sequence_builder``/``outbound_engine``, and the
    baseline binds four surfaces, so a single ``true`` is SILENT about the other
    three — ``research_engine`` above all, where a non-selectable baseline fails
    every agent-backed Research stage identically.
    """

    ensure_default_context_profile(organization=organization)

    output = _run_command("--org-slug", organization.slug, "--plan", *_pair_args())
    verdicts = _verdicts(output)

    assert set(verdicts) == {f"{engine}:{surface}" for engine, surface in FOUR_CALLER_PAIRS}
    for key, (selectable, reason) in verdicts.items():
        assert selectable == "true", f"{key} is not selectable"
        assert reason == "-"
    assert _parse(output)["CONTEXT_PROFILE_SELECTABLE"] == "true"


@pytest.mark.django_db
def test_a_narrowly_bound_default_reports_missing_not_surface_mismatch(organization):
    """The drifted-default case, and the reason code it ACTUALLY produces.

    An operator default bound to one surface is selectable there and rejected
    everywhere else, so a single-pair readback would call this tenant healthy
    while Research fails closed on every run. That much is the point of the
    matrix.

    The reason code is the trap. On the default-selection path — the one this
    command and every runtime caller uses — ``applies_to_surfaces`` is a
    CANDIDATE FILTER (``selectors.py:294-301``), so a non-matching binding
    yields zero candidates and raises ``context_profile_missing``.
    ``context_profile_surface_mismatch`` comes from ``_validate_profile``
    (``selectors.py:257-259``), which on this path only ever sees a candidate
    that already matched, and is therefore reachable ONLY through the
    ``requested=`` branch at ``selectors.py:292``, which nothing here passes.

    So the reason code alone cannot tell "this org has no default" from "this
    org has a default that is not bound here" — two states whose remediation is
    completely different. What separates them is the receipt: ``status`` and
    ``profile.applies_to_surfaces``. That is why the surface list is carried.
    """

    ContextProfile.all_objects.create(
        organization=organization,
        name="Sequence Only",
        slug="sequence-only",
        applies_to_surfaces=["sequence_builder"],
        is_default=True,
    )

    output = _run_command("--org-slug", organization.slug, "--plan", *_pair_args())
    verdicts = _verdicts(output)
    fields = _parse(output)

    assert verdicts["outbound_engine:sequence_builder"] == ("true", "-")
    for engine, surface in FOUR_CALLER_PAIRS[1:]:
        assert verdicts[f"{engine}:{surface}"] == ("false", "context_profile_missing")

    # The headline aggregates: true only when EVERY pair passed, so its meaning
    # does not weaken as pairs are added.
    assert fields["CONTEXT_PROFILE_SELECTABLE"] == "false"
    # ...and the single pinned reason line is the FIRST failing pair's, in probe
    # order, so it stays deterministic.
    assert fields["CONTEXT_PROFILE_SELECTABLE_REASON"] == "context_profile_missing"

    # The disambiguation the reason code cannot give, and the reason the
    # receipt carries the surface list: a caller that may not import this app
    # can still tell a binding gap from an absent row.
    entry = _receipt(output)["organizations"][0]
    assert entry["status"] == "exists"
    assert entry["profile"]["applies_to_surfaces"] == ["sequence_builder"]

    absent_entry = _receipt(_run_command("--org-slug", organization.slug, "--plan"))[
        "organizations"
    ][0]
    assert absent_entry["status"] == "exists"

    # The genuinely-absent org reports the SAME reason code and a null profile,
    # which is the whole distinction.
    other = Organization.objects.create(name="No Profile", slug="no-profile-org")
    other_entry = _receipt(_run_command("--org-slug", other.slug, "--plan"))["organizations"][0]
    assert other_entry["status"] == "absent"
    assert other_entry["profile"] is None
    assert other_entry["verdicts"][0]["reason_code"] == "context_profile_missing"


@pytest.mark.django_db
def test_mismatched_verify_flag_counts_are_refused_rather_than_zipped(organization):
    """A silent ``zip`` would drop the unmatched tail and under-report."""

    ensure_default_context_profile(organization=organization)

    with pytest.raises(CommandError):
        _run_command(
            "--org-slug",
            organization.slug,
            "--plan",
            "--verify-engine",
            "outbound_engine",
            "--verify-surface",
            "sequence_builder",
            "--verify-surface",
            "research_engine",
        )

    # Omitting one flag ENTIRELY is not a mismatch — it takes its default for
    # every entry, which is what preserves the previous single-flag behaviour.
    verdicts = _verdicts(
        _run_command(
            "--org-slug",
            organization.slug,
            "--plan",
            "--verify-surface",
            "aria_platform",
        )
    )
    assert set(verdicts) == {"outbound_engine:aria_platform"}


@pytest.mark.django_db
def test_receipt_is_one_parsable_json_line_carrying_every_verdict(organization):
    """The typed half of the contract with ``provision_tenant``.

    A ``KEY=value`` block scraped across a surface boundary is an untyped
    contract that breaks silently, so the receipt is what the caller reads. It
    is emitted ALONGSIDE the human block, never instead of it.
    """

    output = _run_command("--org-slug", organization.slug, *_pair_args())
    receipt = _receipt(output)

    # Pinned as a literal, not imported: a schema bump must break this test and
    # force a deliberate edit, because a consumer codes against this string.
    assert receipt["schema_version"] == "context_profile_receipt.v1"
    assert receipt["command"] == "create_context_profile"
    assert receipt["mode"] == "apply"
    assert receipt["verify_pairs"] == [
        {"engine_key": engine, "surface_key": surface} for engine, surface in FOUR_CALLER_PAIRS
    ]

    assert len(receipt["organizations"]) == 1
    entry = receipt["organizations"][0]
    assert entry["organization_id"] == str(organization.id)
    assert entry["organization_slug"] == organization.slug
    assert entry["status"] == "created"
    assert entry["selectable"] is True
    assert entry["refusal_reason"] == ""
    assert entry["demoted_sibling_slugs"] == []
    assert [(item["engine_key"], item["surface_key"]) for item in entry["verdicts"]] == list(
        FOUR_CALLER_PAIRS
    )
    assert all(item["selectable"] is True for item in entry["verdicts"])

    profile = ContextProfile.all_objects.get(organization=organization, slug=DEFAULT_PROFILE_SLUG)
    assert entry["profile"]["id"] == str(profile.id)
    assert entry["profile"]["slug"] == DEFAULT_PROFILE_SLUG
    assert entry["profile"]["contract_version"] == 1
    assert entry["profile"]["launch_schema_version"] == "context-profile-launch.v2"
    # Carried so a caller that may not import this app can name the missing
    # binding behind a surface_mismatch verdict without a second query.
    assert entry["profile"]["applies_to_surfaces"] == list(profile.applies_to_surfaces)

    assert receipt["summary"] == {
        "organizations": 1,
        "created": 1,
        "exists": 0,
        "absent": 0,
        "refused": 0,
        "selectable": 1,
    }

    # The line-oriented block is still there, unreplaced.
    assert _parse(output)["CONTEXT_PROFILE_SELECTABLE"] == "true"


@pytest.mark.django_db
def test_receipt_mode_is_plan_and_reports_absent_without_writing(organization):
    receipt = _receipt(_run_command("--org-slug", organization.slug, "--plan"))

    assert receipt["mode"] == "plan"
    entry = receipt["organizations"][0]
    assert entry["status"] == "absent"
    assert entry["profile"] is None
    assert entry["selectable"] is False
    assert entry["verdicts"][0]["reason_code"] == "context_profile_missing"
    assert _rows(organization).count() == 0


@pytest.mark.django_db
def test_plan_predicts_the_refusal_an_apply_would_raise(organization, organization_two):
    """The pin that keeps the prediction from drifting away from the provisioner.

    A plan that cannot predict its own apply is the failure class this whole
    command exists to remove: without this, ``--plan`` would report a healthy,
    selectable tenant and ``--apply`` would then hard-fail on the same row.

    Both refusals are covered, and each is asserted to produce the SAME
    ``reason_code`` in both modes. Any change to
    ``ensure_default_context_profile``'s refusal set breaks this test rather
    than silently splitting the two paths apart.
    """

    # (a) an existing default whose launch contract is not a v2 fixed point.
    # Readable — so the SELECTOR still accepts it, which is exactly why a
    # selectable-only plan would have missed this — but the normalizer rewrites
    # it, and provisioning refuses to rewrite an operator's launch contract.
    not_normalized = deepcopy(default_launch_requirements())
    not_normalized["required_context_source_keys"] = [
        "organization_knowledge",
        "organization_knowledge",
    ]
    ContextProfile.all_objects.create(
        organization=organization,
        name="Hand Authored",
        slug="hand-authored",
        is_default=True,
        launch_requirements=not_normalized,
    )

    plan_fields = _parse(_run_command_expecting_refusal("--org-slug", organization.slug, "--plan"))
    apply_fields = _parse(_run_command_expecting_refusal("--org-slug", organization.slug))

    assert plan_fields["CONTEXT_PROFILE_STATUS"] == "refused"
    assert plan_fields["CONTEXT_PROFILE_REFUSAL_REASON"] == "default_launch_contract_not_normalized"
    assert apply_fields["CONTEXT_PROFILE_REFUSAL_REASON"] == (
        plan_fields["CONTEXT_PROFILE_REFUSAL_REASON"]
    )
    assert _rows(organization).count() == 1

    # (b) the reserved slug held by a NON-default row. Promoting it is the
    # repair provisioning refuses to perform.
    ContextProfile.all_objects.create(
        organization=organization_two,
        name="Squatter",
        slug=DEFAULT_PROFILE_SLUG,
        is_default=False,
    )

    plan_two = _parse(_run_command_expecting_refusal("--org-slug", organization_two.slug, "--plan"))
    apply_two = _parse(_run_command_expecting_refusal("--org-slug", organization_two.slug))

    assert plan_two["CONTEXT_PROFILE_REFUSAL_REASON"] == "default_slug_held_by_non_default"
    assert apply_two["CONTEXT_PROFILE_REFUSAL_REASON"] == (
        plan_two["CONTEXT_PROFILE_REFUSAL_REASON"]
    )
    assert _rows(organization_two).count() == 1


@pytest.mark.django_db
def test_a_refused_run_still_emits_a_parsable_receipt(organization):
    """The receipt is written BEFORE the CommandError is raised.

    A composing caller that only got a traceback would have to infer the state
    it just failed to read.
    """

    ContextProfile.all_objects.create(
        organization=organization,
        name="Squatter",
        slug=DEFAULT_PROFILE_SLUG,
        is_default=False,
    )

    receipt = _receipt(_run_command_expecting_refusal("--org-slug", organization.slug))
    entry = receipt["organizations"][0]

    assert entry["status"] == "refused"
    assert entry["refusal_reason"] == "default_slug_held_by_non_default"
    # Nothing was probed, so the verdict list is empty — and an empty list must
    # never read as a vacuous pass.
    assert entry["verdicts"] == []
    assert entry["selectable"] is False
    assert receipt["summary"]["refused"] == 1
    assert receipt["summary"]["selectable"] == 0


@pytest.mark.django_db
def test_legacy_all_orgs_dry_run_keeps_its_never_raises_behaviour(organization):
    """Refusal prediction is scoped to an explicit --plan, deliberately.

    ``--all-orgs`` without ``--apply`` already had callers. A fleet report that
    starts aborting on one tenant's drift is a behaviour change to an existing
    mode, so the prediction is not applied there.
    """

    ContextProfile.all_objects.create(
        organization=organization,
        name="Squatter",
        slug=DEFAULT_PROFILE_SLUG,
        is_default=False,
    )

    receipt = _receipt(_run_command("--all-orgs"))

    assert receipt["mode"] == "plan"
    entry = next(
        item for item in receipt["organizations"] if item["organization_slug"] == organization.slug
    )
    assert entry["status"] == "absent"
    assert _rows(organization).count() == 1


@pytest.mark.django_db
def test_the_call_command_kwarg_shape_a_composing_caller_uses(organization):
    """The invocation ``provision_tenant`` actually makes, not the CLI spelling.

    Every test above drives the command positionally, the way a shell does, so
    argparse hands each repeatable flag a list. A composing command calls it with
    KEYWORDS, and Django merges those straight over the parsed defaults without
    marshalling — ``defaults = dict(defaults._get_kwargs(), **arg_options)`` —
    routing a value through ``parse_args`` only when the argument is
    ``required``. These are not.

    So ``org_slug="acme"`` lands a bare ``str`` on an ``action="append"`` dest.
    Before this was handled it iterated into ``['a','c','m','e']`` and the run
    died with "No organization exists for --org-slug a, c, m, e" — which the
    caller would then have reported as "create_context_profile emitted no
    parsable receipt", aiming the operator at this command instead of at the
    call. Nothing in either surface's suite covers it: the consumer mocks the
    invocation and asserts only on receipt parsing.

    Asserted here with the exact kwargs the consumer sends, so the two surfaces
    are pinned to the same call shape.
    """

    out = StringIO()
    call_command(
        "create_context_profile",
        org_slug=organization.slug,
        verify_engines=[engine for engine, _ in FOUR_CALLER_PAIRS],
        verify_surfaces=[surface for _, surface in FOUR_CALLER_PAIRS],
        plan=True,
        stdout=out,
        stderr=out,
    )
    receipt = _receipt(out.getvalue())

    assert receipt["mode"] == "plan"
    assert [(pair["engine_key"], pair["surface_key"]) for pair in receipt["verify_pairs"]] == list(
        FOUR_CALLER_PAIRS
    )
    assert len(receipt["organizations"]) == 1
    entry = receipt["organizations"][0]
    assert entry["organization_slug"] == organization.slug
    assert len(entry["verdicts"]) == len(FOUR_CALLER_PAIRS)
    assert _rows(organization).count() == 0

    # The same normalization for the id selector and for a scalar verify flag.
    out = StringIO()
    call_command(
        "create_context_profile",
        org_id=str(organization.id),
        verify_surfaces="aria_platform",
        plan=True,
        stdout=out,
        stderr=out,
    )
    entry = _receipt(out.getvalue())["organizations"][0]
    assert entry["organization_id"] == str(organization.id)
    assert [(item["engine_key"], item["surface_key"]) for item in entry["verdicts"]] == [
        ("outbound_engine", "aria_platform")
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [False, True])
def test_gate_aware_fresh_baseline_and_existing_noop(organization, settings, enabled):
    settings.COLLABORATIVE_AUTHORING_ENABLED = enabled
    profile, created = ensure_default_context_profile(organization=organization)
    assert created
    assert profile.slug == ("organization-default-authoring" if enabled else "organization-default")
    assert profile.launch_requirements["schema_version"] == (
        "context-profile-launch.v3" if enabled else "context-profile-launch.v2"
    )
    before = _snapshot(profile)
    settings.COLLABORATIVE_AUTHORING_ENABLED = not enabled
    again, created = ensure_default_context_profile(organization=organization)
    assert not created and again.pk == profile.pk
    assert _snapshot(again) == before


@pytest.mark.django_db
@pytest.mark.parametrize("invalid", ["true", "false", "", 1, None])
def test_provisioning_refuses_invalid_typed_gate_before_creation(organization, settings, invalid):
    from context_profiles.launch_contracts import ContextProfileWriteAdmissionError

    settings.COLLABORATIVE_AUTHORING_ENABLED = invalid
    with pytest.raises(ContextProfileWriteAdmissionError, match="invalid_configuration"):
        ensure_default_context_profile(organization=organization)
    assert not _rows(organization).exists()


@pytest.mark.django_db
def test_on_plan_predicts_successor_collision_without_touching_legacy_receipt(
    organization, settings
):
    settings.COLLABORATIVE_AUTHORING_ENABLED = True
    ContextProfile.all_objects.create(
        organization=organization, name="Occupied", slug="organization-default-authoring"
    )
    out = StringIO()
    with pytest.raises(CommandError):
        call_command("create_context_profile", org_slugs=[organization.slug], plan=True, stdout=out)
    payload = json.loads(
        next(
            line.split("=", 1)[1]
            for line in out.getvalue().splitlines()
            if line.startswith("CONTEXT_PROFILE_RECEIPT_JSON=")
        )
    )
    assert payload["schema_version"] == "context_profile_receipt.v1"
    assert payload["organizations"][0]["refusal_reason"] == "default_slug_held_by_non_default"
    assert "CONTEXT_PROFILE_BASELINE_ROLLOUT_JSON=" not in out.getvalue()

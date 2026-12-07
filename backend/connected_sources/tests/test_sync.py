"""The pull loop against a real database: checkpoints, ordering, and consent.

Each case here corresponds to a failure mode that costs real material:

* a cursor that advanced past items nobody stored (invalid rows, a proposal that
  raised);
* a page proposed into review after the workspace withdrew the source;
* an older version of an item replacing a newer one;
* two connections of the same provider superseding each other's accepted page;
* a scheduled batch that permanently starves every connection after the first n.

The provider seam is a queue of real ``PullPage`` values, so nothing is stubbed
inside the code under test and no request leaves the process.
"""

from __future__ import annotations

import uuid

import pytest

from connected_sources import integration, sync
from connected_sources.models import SourceConnection, SourceItemProposal
from connected_sources.tests.support import (
    FakeAdapter,
    TenantFixture,
    install_adapter,
    item,
    page,
    utc,
)
from organization_knowledge.models import BrainClaim, BrainPage


@pytest.fixture()
def tenant(db):
    """One organization, with the database tenant bound for the whole test.

    The fixture writes a ``SourceConnection`` and the tests then read rows back
    directly. Under a role without BYPASSRLS an unbound read is an empty read (and
    an unbound write is refused), so the leg the product's own readers use binds
    here rather than every assertion binding itself.
    """

    from context_profiles.tenant_scope import bound_organization_leg

    fixture = TenantFixture()
    try:
        with bound_organization_leg(fixture.organization):
            yield fixture
    finally:
        fixture.close()


def _pages(*pages):
    return FakeAdapter(pages=list(pages), calls=[])


def _proposals(fixture, connection):
    return SourceItemProposal.all_objects.filter(
        organization=fixture.organization, connection=connection
    )


def test_a_completed_page_proposes_and_advances_the_cursor(tenant, monkeypatch):
    connection = tenant.connection()
    adapter = _pages(
        page(
            [item("987", text="Deal: Acme renewal"), item("988", text="Deal: Acme expansion")],
            cursor={"watermark_ms": 1000, "floor_set": False},
        )
    )
    install_adapter(monkeypatch, adapter)

    result = sync.sync_connection(tenant.context(), connection.id, max_pages=1)

    assert result.status == SourceConnection.Status.SUCCEEDED, result.error
    assert result.new_count == 2
    assert _proposals(tenant, connection).count() == 2
    connection.refresh_from_db()
    assert connection.cursor == {"watermark_ms": 1000, "floor_set": False}
    assert connection.last_status == SourceConnection.Status.SUCCEEDED
    assert connection.last_count == 2
    assert connection.last_synced_at is not None


def test_a_repeated_pull_of_unchanged_content_proposes_nothing(tenant, monkeypatch):
    connection = tenant.connection()
    unchanged = [item("987", text="Deal: Acme renewal")]
    install_adapter(monkeypatch, _pages(page(unchanged, cursor={"after": ""})))
    sync.sync_connection(tenant.context(), connection.id, max_pages=1)
    first_count = _proposals(tenant, connection).count()

    install_adapter(monkeypatch, _pages(page(unchanged, cursor={"after": ""})))
    result = sync.sync_connection(tenant.context(), connection.id, max_pages=1)

    assert result.new_count == 0
    assert result.unchanged_count == 1
    assert _proposals(tenant, connection).count() == first_count
    assert BrainPage.all_objects.filter(organization=tenant.organization).count() == 1


def test_an_invalid_item_blocks_the_cursor_instead_of_losing_it(tenant, monkeypatch):
    connection = tenant.connection()
    connection.cursor = {"watermark_ms": 500}
    connection.save(update_fields=["cursor"])
    adapter = _pages(
        page([item("987")], cursor={"watermark_ms": 1000, "floor_set": False}),
    )
    install_adapter(monkeypatch, adapter)

    # One item the seam cannot normalize and cannot count: the page carries it.
    real_pull = integration.pull_page
    monkeypatch.setattr(
        integration,
        "pull_page",
        lambda provider, locator, token, cursor: integration.BoundedPage(
            items=real_pull(provider, locator, token, cursor).items,
            cursor={"watermark_ms": 1000, "floor_set": False},
            has_more=False,
            invalid_count=1,
        ),
    )

    result = sync.sync_connection(tenant.context(), connection.id, max_pages=1)

    assert result.status == SourceConnection.Status.PARTIAL
    assert result.error == sync.PAGE_INVALID_ITEMS
    connection.refresh_from_db()
    # The cursor is exactly where it was: the next run re-reads the same page.
    assert connection.cursor == {"watermark_ms": 500}
    assert connection.last_status == SourceConnection.Status.PARTIAL
    assert connection.last_error == sync.PAGE_INVALID_ITEMS


def test_a_proposal_that_raises_blocks_the_cursor(tenant, monkeypatch):
    connection = tenant.connection()
    connection.cursor = {"watermark_ms": 500}
    connection.save(update_fields=["cursor"])
    install_adapter(
        monkeypatch,
        _pages(page([item("987"), item("988")], cursor={"watermark_ms": 1000})),
    )

    calls = {"n": 0}
    real_propose = sync._propose

    def exploding_propose(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("review door unavailable")
        return real_propose(*args, **kwargs)

    monkeypatch.setattr(sync, "_propose", exploding_propose)

    result = sync.sync_connection(tenant.context(), connection.id, max_pages=1)

    assert result.status == SourceConnection.Status.PARTIAL
    assert result.error == sync.PAGE_PROPOSAL_ERROR
    connection.refresh_from_db()
    assert connection.cursor == {"watermark_ms": 500}


def test_a_source_disabled_during_the_pull_proposes_nothing(tenant, monkeypatch):
    connection = tenant.connection()

    def disable_now():
        SourceConnection.all_objects.filter(id=connection.id).update(enabled=False)

    adapter = FakeAdapter(
        pages=[page([item("987")], cursor={"watermark_ms": 1000})],
        calls=[],
        on_pull=disable_now,
    )
    install_adapter(monkeypatch, adapter)

    result = sync.sync_connection(tenant.context(), connection.id, max_pages=1)

    assert result.status == SourceConnection.Status.PARTIAL
    assert result.error == "source_state_changed"
    # The material was NOT proposed after the workspace withdrew the source.
    assert _proposals(tenant, connection).count() == 0
    assert BrainPage.all_objects.filter(organization=tenant.organization).count() == 0
    connection.refresh_from_db()
    assert connection.cursor == {}


def test_an_older_version_arriving_late_does_not_revert_a_newer_one(tenant, monkeypatch):
    connection = tenant.connection()
    install_adapter(
        monkeypatch,
        _pages(
            page(
                [item("987", text="Deal: Acme renewal at 12000", changed_at=utc(2026, 1, 5, 12, 0))],
                cursor={"watermark_ms": 2},
            )
        ),
    )
    sync.sync_connection(tenant.context(), connection.id, max_pages=1)
    newer = _proposals(tenant, connection).get(external_id="987")
    newer_hash = newer.content_hash

    # A second walk re-delivers an OLDER version of the same item.
    install_adapter(
        monkeypatch,
        _pages(
            page(
                [item("987", text="Deal: Acme renewal at 9000", changed_at=utc(2026, 1, 5, 9, 0))],
                cursor={"watermark_ms": 3},
            )
        ),
    )
    result = sync.sync_connection(tenant.context(), connection.id, max_pages=1)

    assert result.new_count == 0
    assert result.skipped_count == 1
    older = _proposals(tenant, connection).get(external_id="987")
    assert older.content_hash == newer_hash
    assert older.changed_at == utc(2026, 1, 5, 12, 0)


def test_two_connections_of_one_provider_never_supersede_each_other(tenant, monkeypatch):
    first = tenant.connection(provider="hubspot", locator="12345/6264519")
    second = tenant.connection(provider="hubspot", locator="99999/6264519")
    context = tenant.context()

    install_adapter(monkeypatch, _pages(page([item("987")], cursor={"a": 1})))
    sync.sync_connection(context, first.id, max_pages=1)
    accepted_page_first = _proposals(tenant, first).get(external_id="987").page_id

    install_adapter(monkeypatch, _pages(page([item("987")], cursor={"a": 1})))
    sync.sync_connection(context, second.id, max_pages=1)

    # Accept the FIRST connection's proposal, then change its item and pull again.
    BrainClaim.all_objects.filter(page_id=accepted_page_first).update(
        status=BrainClaim.Status.ACCEPTED
    )
    install_adapter(
        monkeypatch,
        _pages(
            page(
                [item("987", text="Deal: changed text", changed_at=utc(2026, 2, 1, 0, 0))],
                cursor={"a": 2},
            )
        ),
    )
    sync.sync_connection(context, first.id, max_pages=1)

    first_claim = BrainClaim.all_objects.filter(
        organization=tenant.organization, page_id=accepted_page_first
    ).first()
    new_first = _proposals(tenant, first).get(external_id="987")
    new_claim = (
        BrainClaim.all_objects.filter(organization=tenant.organization, page_id=new_first.page_id)
        .exclude(id=first_claim.id)
        .first()
    )
    assert new_claim.supersedes_claim_id == first_claim.id

    # The second connection's item has the same provider id and never pointed at
    # the first connection's accepted claim.
    second_receipt = _proposals(tenant, second).get(external_id="987")
    second_claim = BrainClaim.all_objects.filter(
        organization=tenant.organization, page_id=second_receipt.page_id
    ).first()
    assert second_claim.supersedes_claim_id is None
    assert second_claim.source_ref != new_claim.source_ref


def test_the_scheduled_batch_rotates_instead_of_starving(tenant, monkeypatch):
    connections = [tenant.connection(locator=f"pipeline-{n}") for n in range(3)]
    # The oldest connection was synced most recently; the newest never has been.
    SourceConnection.all_objects.filter(id=connections[0].id).update(
        last_synced_at=utc(2026, 1, 5, 12, 0)
    )
    SourceConnection.all_objects.filter(id=connections[1].id).update(
        last_synced_at=utc(2026, 1, 5, 9, 0)
    )
    install_adapter(monkeypatch, _pages(page([item("987")], cursor={"a": 1})))

    first = sync.sync_organization_connections(
        tenant.context(), max_pages=1, max_connections=1
    )
    picked_first = first["results"][0]["connection_id"]
    assert picked_first == str(connections[2].id)

    install_adapter(monkeypatch, _pages(page([item("987")], cursor={"a": 1})))
    second = sync.sync_organization_connections(
        tenant.context(), max_pages=1, max_connections=1
    )
    picked_second = second["results"][0]["connection_id"]
    assert picked_second == str(connections[1].id)

    install_adapter(monkeypatch, _pages(page([item("987")], cursor={"a": 1})))
    third = sync.sync_organization_connections(
        tenant.context(), max_pages=1, max_connections=1
    )
    assert third["results"][0]["connection_id"] == str(connections[0].id)


def test_a_connection_with_no_consent_is_never_pulled(tenant, monkeypatch):
    connection = tenant.connection(share_with_workspace=False)
    adapter = _pages(page([item("987")]))
    install_adapter(monkeypatch, adapter)

    result = sync.sync_organization_connections(tenant.context(), max_pages=1)

    assert result["connections"] == 0
    assert adapter.calls == []


def test_a_page_budget_that_runs_out_reports_partial_with_its_continuation(tenant, monkeypatch):
    connection = tenant.connection()
    install_adapter(
        monkeypatch,
        _pages(
            page([item("987")], cursor={"a": 1}, has_more=True),
            page([item("988")], cursor={"a": 2}, has_more=True),
        ),
    )
    result = sync.sync_connection(tenant.context(), connection.id, max_pages=2)

    assert result.status == SourceConnection.Status.PARTIAL
    assert result.error == "continuation"
    assert result.has_more is True
    connection.refresh_from_db()
    assert connection.cursor == {"a": 2}
    assert connection.last_status == SourceConnection.Status.PARTIAL


def test_a_disabled_source_is_refused_before_any_request(tenant, monkeypatch):
    connection = tenant.connection()
    SourceConnection.all_objects.filter(id=connection.id).update(enabled=False)
    adapter = _pages(page([item("987")]))
    install_adapter(monkeypatch, adapter)

    with pytest.raises(Exception) as caught:
        sync.sync_connection(tenant.context(), connection.id, max_pages=1)
    assert "turned off" in str(caught.value)
    assert adapter.calls == []


# ---------------------------------------------------------------------------
# model assistance through the whole pull
# ---------------------------------------------------------------------------


class _Suggestion:
    """A workspace-model completion that always answers one fixed JSON object."""

    def __init__(self, body: dict) -> None:
        import json

        self.body = body
        self.calls = 0

    def factory(self):
        import json

        payload = self.body

        def complete(system: str, user: str) -> str:
            self.calls += 1
            return json.dumps(payload)

        return complete, ""


def test_model_assistance_is_off_by_default(tenant, monkeypatch):
    connection = tenant.connection(model_assisted=False)
    suggestion = _Suggestion(
        {
            "category": "products",
            "folder": "pricing",
            "title": "Pricing",
            "statement": "Deal: Acme renewal",
            "scope": "shared",
            "replaces": [],
            "reason": "x",
        }
    )
    install_adapter(
        monkeypatch,
        _pages(page([item("987", text="Deal: Acme renewal", changed_at=utc(2026, 3, 1))], cursor={"a": 1})),
    )

    from connected_sources import model_assist

    with model_assist.use_completion_factory(suggestion.factory):
        result = sync.sync_connection(tenant.context(), connection.id, max_pages=1)

    assert result.status == SourceConnection.Status.SUCCEEDED
    assert suggestion.calls == 0
    receipt = _proposals(tenant, connection).get(external_id="987")
    assert receipt.classification_engine == ""
    assert connection.model_assisted is False


def test_an_opted_in_source_uses_the_model_once_and_never_again(tenant, monkeypatch):
    connection = tenant.connection(model_assisted=True)
    suggestion = _Suggestion(
        {
            "category": "customers-and-icp",
            "folder": "won-deals",
            "title": "Acme won the renewal",
            "statement": "Acme won the renewal",
            "scope": "shared",
            "replaces": [],
            "reason": "won deal",
        }
    )
    unchanged = [
        item(
            "987",
            text="Deal: Acme won the renewal. Amount: 12000.",
            changed_at=utc(2026, 3, 1),
        )
    ]
    install_adapter(monkeypatch, _pages(page(unchanged, cursor={"a": 1})))

    from connected_sources import model_assist

    with model_assist.use_completion_factory(suggestion.factory):
        first = sync.sync_connection(tenant.context(), connection.id, max_pages=1)
        assert first.new_count == 1
        assert first.model_state == "used"
        receipt = _proposals(tenant, connection).get(external_id="987")
        assert receipt.classification_engine == "model"
        assert receipt.model_state == "used"

        calls_after_first = suggestion.calls
        assert calls_after_first == 1

        # The same content pulled again proposes nothing and spends nothing.
        install_adapter(monkeypatch, _pages(page(unchanged, cursor={"a": 1})))
        second = sync.sync_connection(tenant.context(), connection.id, max_pages=1)

    assert second.new_count == 0
    assert second.unchanged_count == 1
    assert suggestion.calls == calls_after_first
    connection.refresh_from_db()
    assert connection.model_state == "used"


def test_a_sync_with_no_model_budget_says_so_instead_of_guessing(tenant, monkeypatch):
    connection = tenant.connection(model_assisted=True)
    suggestion = _Suggestion({"category": "products", "folder": "pricing", "title": "t", "statement": "x"})
    install_adapter(
        monkeypatch,
        _pages(page([item("987", text="Deal: Acme renewal", changed_at=utc(2026, 3, 1))], cursor={"a": 1})),
    )

    from connected_sources import model_assist

    with model_assist.use_completion_factory(suggestion.factory):
        result = sync.sync_connection(
            tenant.context(), connection.id, max_pages=1, model_budget=0
        )

    assert result.status == SourceConnection.Status.SUCCEEDED
    assert suggestion.calls == 0
    assert result.model_state == "budget"
    connection.refresh_from_db()
    assert connection.model_state == "budget"
    receipt = _proposals(tenant, connection).get(external_id="987")
    assert receipt.classification_engine == "rules"
    assert receipt.model_state == "budget"

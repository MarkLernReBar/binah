"""A page slug is derived from a source's own title, and must remain saveable.

Found through a real connected source: a public GitHub issue titled
``#251 20160601_test`` reached the review door and the page could not be saved,
because ``slugify`` keeps underscores while ``BrainPage.clean`` accepts only
lowercase letters, digits and hyphens. The item failed, and (by design) the
source's checkpoint refused to advance past material nobody stored.

The rule this file pins: the SLUG is sanitised, the TITLE is not.
"""

from __future__ import annotations

import uuid

import pytest

from organization_knowledge import brain_external_ingest
from organization_knowledge.models import BrainPage
from organization_knowledge.services import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    KnowledgeRequestContext,
)
from tenancy.context import (
    clear_current_organization,
    set_current_organization_id,
)
from tenancy.rls import bind_organization_session
from users.models import Organization

pytestmark = [pytest.mark.django_db(transaction=True)]


def test_a_title_with_an_underscore_still_yields_a_saveable_slug():
    assert brain_external_ingest._slug_base("#251 20160601_test") == "251-20160601-test"
    assert brain_external_ingest._slug_base("Deal: Acme renewal") == "deal-acme-renewal"
    # A title with nothing slug-able still produces a slug, never an empty one.
    assert brain_external_ingest._slug_base("???") == "signal"


@pytest.fixture()
def organization():
    org = Organization.objects.create(
        name="Slug Source", slug=f"slug-source-{uuid.uuid4().hex[:8]}"
    )
    set_current_organization_id(org.id)
    try:
        yield org
    finally:
        clear_current_organization()


def test_an_item_whose_title_carries_an_underscore_is_proposed(organization):
    context = KnowledgeRequestContext.from_system_principal(
        organization=str(organization.id),
        actor_id="system:slug-test",
        permission_scope=(READ_PERMISSION, WRITE_PERMISSION),
        purpose="slug from title regression",
        request_id=f"slug-test:{uuid.uuid4()}",
        system_actor_reason="deterministic slug regression test",
    )
    payload = {
        "signal_kind": "chunked_document",
        "source_ref": f"connected-source:{uuid.uuid4()}:github:octocat/Hello-World#251:abc123",
        "title": "#251 20160601_test",
        "statement": "state: open",
        "body": "state: open\n\nI am in shanghai\n\nSource: https://github.com/octocat/Hello-World/issues/251",
        "page_type": "product",
        "category": "products",
        "folder": "products",
    }
    assert bind_organization_session(str(organization.id), using="default") is True
    result = brain_external_ingest.ingest_external_signal(context, payload)

    assert result["status"] == "proposed"
    page = BrainPage.all_objects.get(id=result["page_id"])
    # The slug is ASCII and hyphenated; the title keeps the source's own wording.
    assert page.slug == "251-20160601-test"
    assert page.title == "#251 20160601_test"

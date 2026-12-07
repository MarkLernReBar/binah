"""A portable import gets its provenance from the operator, and checks it against the bytes.

Two synthetic sources stand in for two clients. They differ in text, rival, dates, commits and
the relationship sentence the client states, so every assertion below can fail if one source's
metadata is used for the other's pages: an import that reads its provenance from code, from a
path, or from a previously imported client would produce one of these two answers for both.

The tests also pin the portable half of the boundary: a source and its fixture can live in an
operator corpus outside this checkout, the page cites the fixture's relative path rather than
an absolute one, and a corpus that is unset, misconfigured or escaped is refused instead of
searched for. ``bundle_curation``'s own wiring is exercised through the same three calls it
makes (fixture, ``resolve_source``, ``read``), because this checkout cannot populate the Django
app registry; the caller's equality check on ``result.source["path"]`` is asserted here too.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from organization_knowledge.migration import (
    battle_card_reader,
    client_data,
    import_source,
)
from organization_knowledge.migration.source_provenance import (
    SourceProvenance,
    SourceProvenanceError,
)

#: The repository root ``bundle_curation`` passes to the resolver.
REPOSITORY_ROOT = Path(__file__).resolve().parents[3]

ALPHA_TEXT = """# RivalOne

## Competitor Profile
RivalOne sells scheduling software to clinics.

## Market Reputation
Known for fast onboarding.

## Positioning and Messaging
- Alpha handles multi-site scheduling without an add-on.

## Objection Handles
- "We already have a scheduler?" Ask what breaks when a second site opens.

## Pricing Intel
- $99 per site per month.

Customer story: LinkedIn Post: Acme Clinic: https://example.test/alpha-story
"""

BETA_TEXT = """# RivalTwo

## Competitor Profile
RivalTwo sells inventory software to warehouses.

## Market Reputation
Known for slow support.

## Positioning and Messaging
- Beta reconciles stock across sites in one ledger.

## Objection Handles
- "Our spreadsheet works?" Ask what happens when two people edit one row.

## Pricing Intel
- $250 per warehouse per month.

Customer story: Substack Post: Beta Logistics: https://example.test/beta-story
"""

ALPHA_RULES = {
    "competitors": {"RivalOne": "rivalone"},
    "objections": [],
    "handles": [
        [
            "we already have a scheduler",
            "objection-rivalone-scheduler",
            "They already have a scheduler",
        ]
    ],
}

BETA_RULES = {
    "competitors": {"RivalTwo": "rivaltwo"},
    "objections": [],
    "handles": [
        ["our spreadsheet works", "objection-rivaltwo-spreadsheet", "They have a spreadsheet"]
    ],
}

#: Two clients' metadata. Nothing here is shared: not the digest, not a date, not a commit,
#: not the relationship sentence, not the authoring repository, not the material's basis.
ALPHA_META = {
    "authored_on": "2026-03-06",
    "authored_commit": "a" * 40,
    "copied_on": "2026-06-01",
    "copied_commit": "b" * 40,
    "relationship": (
        "direct competitor. It sells scheduling software to the same clinics this client sells to."
    ),
    "authored_in": "the alpha v2 repository",
    "pricing_basis": "2019-era material",
}
BETA_META = {
    "authored_on": "2025-01-05",
    "authored_commit": "c" * 40,
    "copied_on": "2025-02-01",
    "copied_commit": "d" * 40,
    "relationship": (
        "indirect competitor. It sells inventory software to warehouses, not to this "
        "client's clinics."
    ),
    "authored_in": "the beta v2 repository",
    "pricing_basis": "2021-era material",
}


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _provenance(path: Path, meta: dict[str, str], **overrides: str) -> dict[str, str]:
    mapping = {"sha256": _digest(path), **meta}
    mapping.update(overrides)
    return mapping


@pytest.fixture()
def alpha(tmp_path: Path) -> Path:
    return _write(tmp_path / "alpha.md", ALPHA_TEXT)


@pytest.fixture()
def beta(tmp_path: Path) -> Path:
    return _write(tmp_path / "beta.md", BETA_TEXT)


def _read(path: Path, *, rules: dict, meta: dict, recorded: str, **overrides: str):
    return battle_card_reader.read(
        path,
        client="Alpha",
        rules=rules,
        provenance=_provenance(path, meta, **overrides),
        recorded_path=recorded,
    )


# ---------------------------------------------------------------------------
# two sources, two identities
# ---------------------------------------------------------------------------


def test_two_sources_keep_their_own_digest_dates_and_identity(alpha: Path, beta: Path) -> None:
    one = _read(alpha, rules=ALPHA_RULES, meta=ALPHA_META, recorded="sources/alpha.md")
    two = _read(beta, rules=BETA_RULES, meta=BETA_META, recorded="sources/beta.md")

    assert one.source["sha256"] == _digest(alpha)
    assert two.source["sha256"] == _digest(beta)
    assert one.source["sha256"] != two.source["sha256"]
    assert one.source["path"] == "sources/alpha.md"
    assert two.source["path"] == "sources/beta.md"
    assert one.source["authored_on"] == "2026-03-06"
    assert two.source["authored_on"] == "2025-01-05"
    assert one.source["copied_on"] == "2026-06-01"
    assert two.source["copied_on"] == "2025-02-01"
    assert one.source["authored_commit"] == "a" * 40
    assert two.source["authored_commit"] == "c" * 40

    # No page crosses over: each carries its own source's digest, date and rival.
    assert not set(one.slugs()) & set(two.slugs())
    for result, digest, authored in (
        (one, _digest(alpha), "2026-03-06"),
        (two, _digest(beta), "2025-01-05"),
    ):
        for page in result.pages:
            assert page["as_of"] == f"{authored}T00:00:00+00:00"
            refs = [ref for ref in page["source_refs"] if ref.get("kind") == "v2_source"]
            assert len(refs) == 1
            assert refs[0]["sha256"] == digest
            assert refs[0]["path"] == result.source["path"]
            assert page["last_verified"] is None

    alpha_competitor = next(page for page in one.pages if page["slug"] == "rivalone")
    beta_competitor = next(page for page in two.pages if page["slug"] == "rivaltwo")
    assert ALPHA_META["relationship"] in alpha_competitor["body"]
    assert BETA_META["relationship"] not in alpha_competitor["body"]
    assert BETA_META["relationship"] in beta_competitor["body"]
    assert ALPHA_META["relationship"] not in beta_competitor["body"]

    # The dated pricing note is the source's own dates and the operator's stated basis.
    assert "Source date: 2026-03-06" in alpha_competitor["body"]
    assert "the alpha v2 repository" in alpha_competitor["body"]
    assert "2019-era material" in alpha_competitor["body"]
    assert "2025-01-05" not in alpha_competitor["body"]
    assert "Source date: 2025-01-05" in beta_competitor["body"]
    assert "2021-era material" in beta_competitor["body"]
    assert "2026-03-06" not in beta_competitor["body"]


def test_commits_are_cited_only_when_the_operator_records_one(alpha: Path) -> None:
    with_commits = _read(alpha, rules=ALPHA_RULES, meta=ALPHA_META, recorded="alpha.md")
    without = battle_card_reader.read(
        alpha,
        client="Alpha",
        rules=ALPHA_RULES,
        provenance={
            "sha256": _digest(alpha),
            "authored_on": ALPHA_META["authored_on"],
            "copied_on": ALPHA_META["copied_on"],
            "relationship": ALPHA_META["relationship"],
        },
        recorded_path="alpha.md",
    )

    assert with_commits.source["authored_commit"] == "a" * 40
    assert "authored_commit" not in without.source
    assert "copied_commit" not in without.source
    for page in without.pages:
        refs = [ref for ref in page["source_refs"] if ref.get("kind") == "v2_source"]
        assert len(refs) == 1
        assert "authored_commit" not in refs[0]
        assert refs[0]["sha256"] == _digest(alpha)


# ---------------------------------------------------------------------------
# the digest is checked, never assumed
# ---------------------------------------------------------------------------


def test_a_source_whose_bytes_do_not_match_its_recorded_digest_is_refused(
    alpha: Path, beta: Path
) -> None:
    beta_digest = _digest(beta)
    with pytest.raises(SourceProvenanceError) as refused:
        battle_card_reader.read(
            beta,
            client="Alpha",
            rules=BETA_RULES,
            provenance=_provenance(alpha, ALPHA_META),
            recorded_path="beta.md",
        )
    message = str(refused.value)
    assert _digest(alpha) in message
    assert beta_digest in message
    assert "authored_on" in message


def test_editing_the_text_without_its_metadata_is_refused(alpha: Path) -> None:
    recorded = _provenance(alpha, ALPHA_META)
    _write(alpha, ALPHA_TEXT.replace("fast onboarding", "fast onboarding, allegedly"))

    with pytest.raises(SourceProvenanceError):
        battle_card_reader.read(
            alpha,
            client="Alpha",
            rules=ALPHA_RULES,
            provenance=recorded,
            recorded_path="alpha.md",
        )


# ---------------------------------------------------------------------------
# provenance is supplied, never inferred or defaulted
# ---------------------------------------------------------------------------


def test_reading_without_provenance_is_refused(alpha: Path) -> None:
    with pytest.raises(TypeError):
        battle_card_reader.read(  # type: ignore[call-arg]
            alpha, client="Alpha", rules=ALPHA_RULES
        )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"sha256": ""}, "sha256"),
        ({"sha256": "A" * 64}, "sha256"),
        ({"sha256": "a" * 63}, "sha256"),
        ({"authored_on": "2026-03-06T00:00:00Z"}, "authored_on"),
        ({"copied_on": "2026-02-30"}, "copied_on"),
        ({"copied_on": "2026-01-01"}, "before it was authored"),
        ({"authored_commit": "HEAD"}, "authored_commit"),
        ({"copied_commit": "abc1234"}, "copied_commit"),
        ({"relationship": ""}, "relationship"),
        ({"relationship": "direct\ncompetitor"}, "one line"),
    ],
)
def test_provenance_shaped_like_a_guess_is_refused(
    alpha: Path, overrides: dict[str, str], expected: str
) -> None:
    with pytest.raises(SourceProvenanceError) as refused:
        SourceProvenance.from_mapping(_provenance(alpha, ALPHA_META, **overrides))
    assert expected in str(refused.value)


@pytest.mark.parametrize("dropped", ["sha256", "authored_on", "copied_on", "relationship"])
def test_every_required_provenance_field_is_required(alpha: Path, dropped: str) -> None:
    mapping = _provenance(alpha, ALPHA_META)
    del mapping[dropped]
    with pytest.raises(SourceProvenanceError) as refused:
        SourceProvenance.from_mapping(mapping)
    assert dropped in str(refused.value)


def test_unknown_provenance_fields_are_refused(alpha: Path) -> None:
    with pytest.raises(SourceProvenanceError) as refused:
        SourceProvenance.from_mapping(_provenance(alpha, ALPHA_META, inferred_on="2026-01-01"))
    assert "inferred_on" in str(refused.value)


def test_an_empty_recorded_path_is_refused(alpha: Path) -> None:
    with pytest.raises(battle_card_reader.BattleCardReaderError):
        battle_card_reader.read(
            alpha,
            client="Alpha",
            rules=ALPHA_RULES,
            provenance=_provenance(alpha, ALPHA_META),
            recorded_path="   ",
        )


def test_the_pages_cite_the_recorded_path_the_caller_names(alpha: Path) -> None:
    result = battle_card_reader.read(
        alpha,
        client="Alpha",
        rules=ALPHA_RULES,
        provenance=_provenance(alpha, ALPHA_META),
        recorded_path="clients/alpha/battle_cards.md",
    )
    assert result.source["path"] == "clients/alpha/battle_cards.md"
    assert str(alpha) not in json.dumps(result.source)


# ---------------------------------------------------------------------------
# no client's truth lives in the reader
# ---------------------------------------------------------------------------


def test_the_reader_carries_no_client_truth_of_its_own() -> None:
    source = Path(battle_card_reader.__file__).read_text(encoding="utf-8")
    for banned in (
        "property management",
        "direct competitor",
        "2024-era",
        "4128dd20b3f83ce3a4a1dc58081662febb8b52d2f04933cf465efdf4d7285124",
    ):
        assert banned not in source
    for name in (
        "SOURCE_SHA256",
        "SOURCE_AUTHORED_ON",
        "SOURCE_AUTHORED_COMMIT",
        "SOURCE_COPIED_ON",
        "SOURCE_COMMIT",
    ):
        assert not hasattr(battle_card_reader, name)


def test_two_clients_can_share_one_reader_without_sharing_metadata(
    alpha: Path, beta: Path
) -> None:
    """The same rules, two provenances: the pages differ only where the metadata says so."""

    one = _read(alpha, rules=ALPHA_RULES, meta=ALPHA_META, recorded="alpha.md")
    two = _read(
        alpha, rules=ALPHA_RULES, meta=ALPHA_META, recorded="alpha.md", relationship="partner."
    )

    assert one.slugs() == two.slugs()
    assert one.source["sha256"] == two.source["sha256"]
    one_body = next(page for page in one.pages if page["slug"] == "rivalone")["body"]
    two_body = next(page for page in two.pages if page["slug"] == "rivalone")["body"]
    assert ALPHA_META["relationship"] in one_body
    assert "**Relationship:** partner." in two_body
    assert one_body != two_body


# ---------------------------------------------------------------------------
# determinism
# ---------------------------------------------------------------------------


def test_repeated_reads_are_identical(alpha: Path) -> None:
    first = _read(alpha, rules=ALPHA_RULES, meta=ALPHA_META, recorded="alpha.md")
    second = _read(alpha, rules=ALPHA_RULES, meta=ALPHA_META, recorded="alpha.md")

    assert first == second
    assert json.dumps(first.pages, sort_keys=True) == json.dumps(second.pages, sort_keys=True)
    assert json.dumps(first.source, sort_keys=True) == json.dumps(second.source, sort_keys=True)


# ---------------------------------------------------------------------------
# an operator corpus outside the checkout
# ---------------------------------------------------------------------------


def _corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict]:
    """A corpus with one client's fixture and one source, and the entry that names them."""

    root = tmp_path / "operator-corpus"
    source = _write(root / "clients" / "alpha" / "battle_cards.md", ALPHA_TEXT)
    entry = {
        "reader": "battle_card_reader",
        "source": "clients/alpha/battle_cards.md",
        "source_root": "corpus",
        "reason": "the client's own battle-card file, read as Brain pages",
        "client_name": "Alpha",
        "rules": ALPHA_RULES,
        "provenance": _provenance(source, ALPHA_META),
    }
    # Every recorded section is present: ``bundle_curation`` refuses a file that exists but
    # omits one, because an omitted section is not the same statement as an empty one.
    fixture = {
        "source_pages": {"alpha_battle_cards": entry},
        "drop": {},
        "drop_types": {},
        "retype": {},
        "enforced_rules": {},
        "add_pages": {},
        "replace_body": {},
        "move_claims": [],
    }
    _write(
        root / "fixtures" / "alpha" / "bundle_curation.yaml",
        yaml.safe_dump(fixture),
    )
    monkeypatch.setenv(import_source.CORPUS_ROOT_ENV, str(root))
    return root, entry


def test_the_fixture_and_the_source_load_from_the_operator_corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, entry = _corpus(tmp_path, monkeypatch)

    assert client_data.fixture_root() == root / "fixtures"
    payload = client_data.load_client_fixture("alpha", "bundle_curation")
    assert payload["source_pages"]["alpha_battle_cards"]["source"] == entry["source"]

    recorded = payload["source_pages"]["alpha_battle_cards"]
    path = import_source.resolve_source(
        recorded["source"], source_root=recorded["source_root"], repository_root=REPOSITORY_ROOT
    )
    assert path == (root / recorded["source"]).resolve()
    assert REPOSITORY_ROOT not in path.parents

    result = battle_card_reader.read(
        path,
        client=recorded["client_name"],
        rules=recorded["rules"],
        provenance=SourceProvenance.from_mapping(recorded["provenance"]),
        recorded_path=recorded["source"],
    )
    # The equality ``bundle_curation._reader_pages`` refuses on.
    assert result.source["path"] == recorded["source"]
    assert result.source["sha256"] == _digest(path)
    assert str(root) not in json.dumps(result.source)
    assert {page["slug"] for page in result.pages} == {
        "battle-card-rivalone",
        "customer-proof-rivalone-acme-clinic",
        "objection-rivalone-scheduler",
        "rivalone",
    }


def test_no_corpus_configured_means_the_packaged_fixtures_and_no_corpus_source(
    alpha: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(import_source.CORPUS_ROOT_ENV, raising=False)

    assert client_data.fixture_root() == client_data.FIXTURE_ROOT
    with pytest.raises(import_source.ImportSourceError) as refused:
        import_source.resolve_source(
            "clients/alpha/battle_cards.md",
            source_root="corpus",
            repository_root=REPOSITORY_ROOT,
        )
    assert import_source.CORPUS_ROOT_ENV in str(refused.value)


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("relative/corpus", "absolute"),
        ("/definitely/not/a/corpus/here", "not a directory"),
    ],
)
def test_a_misconfigured_corpus_is_refused_not_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
    expected: str,
) -> None:
    if not configured.startswith("/"):
        monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(import_source.CORPUS_ROOT_ENV, configured)

    with pytest.raises(import_source.ImportSourceError) as refused:
        import_source.corpus_root()
    assert expected in str(refused.value)
    with pytest.raises(client_data.ClientFixtureError) as fixture:
        client_data.fixture_root()
    assert expected in str(fixture.value)


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [
        ("../outside.md", "walks up"),
        ("/etc/passwd", "absolute"),
        ("~/battle_cards.md", "home-relative"),
        ("clients\\alpha\\battle_cards.md", "backslash"),
        ("clients/missing.md", "not a file"),
    ],
)
def test_a_guessed_or_escaping_source_path_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: str,
    expected: str,
) -> None:
    root, _entry = _corpus(tmp_path, monkeypatch)
    _write(root / "clients" / "alpha" / "battle_cards.md", ALPHA_TEXT)

    with pytest.raises(import_source.ImportSourceError) as refused:
        import_source.resolve_source(
            recorded, source_root="corpus", repository_root=REPOSITORY_ROOT
        )
    assert expected in str(refused.value)


def test_an_unknown_source_root_is_refused(alpha: Path) -> None:
    with pytest.raises(import_source.ImportSourceError) as refused:
        import_source.resolve_source(
            "alpha.md", source_root="somewhere-else", repository_root=REPOSITORY_ROOT
        )
    assert "repository" in str(refused.value)
    assert "corpus" in str(refused.value)


def test_the_repository_root_is_the_default_root_and_never_escapes_it(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    _write(checkout / "backend" / "sources" / "alpha.md", ALPHA_TEXT)

    resolved = import_source.resolve_source(
        "backend/sources/alpha.md", source_root="repository", repository_root=checkout
    )
    assert resolved == (checkout / "backend" / "sources" / "alpha.md").resolve()

    with pytest.raises(import_source.ImportSourceError):
        import_source.resolve_source(
            "missing.md", source_root="repository", repository_root=checkout
        )


@pytest.mark.parametrize(
    "recorded",
    ["/tmp/alpha.md", "../alpha.md", "~/alpha.md", "clients\\alpha\\battle_cards.md"],
)
def test_a_host_path_is_never_written_into_a_page(alpha: Path, recorded: str) -> None:
    with pytest.raises(battle_card_reader.BattleCardReaderError) as refused:
        battle_card_reader.read(
            alpha,
            client="Alpha",
            rules=ALPHA_RULES,
            provenance=_provenance(alpha, ALPHA_META),
            recorded_path=recorded,
        )
    assert "not relative to the root" in str(refused.value)


def test_a_source_outside_the_checkout_needs_its_recorded_path(alpha: Path) -> None:
    with pytest.raises(battle_card_reader.BattleCardReaderError) as refused:
        battle_card_reader.read(
            alpha,
            client="Alpha",
            rules=ALPHA_RULES,
            provenance=_provenance(alpha, ALPHA_META),
        )
    assert "never a host path" in str(refused.value)

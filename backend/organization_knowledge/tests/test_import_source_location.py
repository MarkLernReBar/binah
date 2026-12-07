import pytest

from organization_knowledge.migration.contract import ContractError, load_contract


def test_contract_resolves_sources_from_its_own_directory(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "notes").mkdir()
    (corpus / "notes" / "example.md").write_text("Example note", encoding="utf-8")
    contract = corpus / "import.yaml"
    contract.write_text(
        "client: example\nsources:\n  - kind: docs\n    path: notes\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    source = load_contract(contract).sources[0]
    assert source.input_path == corpus / "notes"
    assert source.path == "notes"


def test_missing_declared_source_refuses_the_entire_contract(tmp_path):
    contract = tmp_path / "import.yaml"
    contract.write_text(
        "client: example\nsources:\n  - kind: transcript\n    path: missing/\n",
        encoding="utf-8",
    )
    with pytest.raises(ContractError, match="Source does not exist"):
        load_contract(contract)

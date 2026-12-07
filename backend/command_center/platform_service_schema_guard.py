"""Resolution-walk assertion for relocated platform-service schema families.

Pure stdlib + jsonschema/referencing. No Django, no models, no DB, so it is
safe in a Dockerfile RUN layer and in a plain unittest.

Why this exists: building a `referencing.Registry` REGISTERS resources, it does
not RESOLVE them, and `check_schema` does not follow external `$ref`. Payload
validation cannot substitute either: `required` fires before `$ref` traversal, so
a shallow payload yields an identical ValidationError whether the referenced
sibling is present or absent. Only an explicit `resolver.lookup()` per external
`$ref` distinguishes a whole family from a half-moved one.

The assertion functions below are the reviewed artifact, unchanged. The declared
family expectations and the identity/`$id` assertions after them are additions
required by the sign-off round; they are kept separate so the reviewed logic
stays legible as reviewed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterator, Mapping, NamedTuple

from referencing import Registry, Resource
from referencing.exceptions import Unresolvable


class SchemaFamilyError(AssertionError):
    """A schema family is missing, unreadable, or has an unresolvable $ref."""


def parse_schema_family(directory: Path) -> dict[Path, Mapping]:
    """Parse every *.schema.json under `directory`, hard-failing on any fault.

    Deliberately unlike `platform_service_gateway._schema_registry`, which
    swallows OSError/JSONDecodeError with a bare `continue` and would therefore
    treat a corrupt sibling exactly like an absent one.
    """
    documents: dict[Path, Mapping] = {}
    for path in sorted(directory.glob("*.schema.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SchemaFamilyError(f"{path}: unreadable or invalid JSON: {exc}") from exc
        if not isinstance(document, Mapping):
            raise SchemaFamilyError(f"{path}: schema document must be a JSON object")
        documents[path] = document
    return documents


def _resource(path: Path, document: Mapping) -> Resource:
    try:
        return Resource.from_contents(document)
    except Exception as exc:
        # CannotDetermineSpecification is NOT an Unresolvable subclass, so it
        # would escape a bare `except Unresolvable`. Convert it explicitly.
        raise SchemaFamilyError(
            f"{path}: cannot determine JSON Schema specification "
            f"($schema missing or unrecognized): {type(exc).__name__}: {exc}"
        ) from exc


def _registry_from_documents(documents: Mapping[Path, Mapping]) -> Registry:
    registry = Registry()
    for path, document in documents.items():
        resource = _resource(path, document)
        identifier = str(document.get("$id") or path.as_uri()).strip()
        registry = registry.with_resource(identifier, resource)
        registry = registry.with_resource(path.as_uri(), resource)
    return registry


def iter_external_refs(node, json_path: str = "$") -> Iterator[tuple[str, str]]:
    """Yield (json_path, ref) for every $ref that is not a purely local fragment."""
    if isinstance(node, Mapping):
        ref = node.get("$ref")
        if isinstance(ref, str) and not ref.startswith("#"):
            yield json_path, ref
        for key, value in node.items():
            yield from iter_external_refs(value, f"{json_path}.{key}")
    elif isinstance(node, (list, tuple)):
        for index, value in enumerate(node):
            yield from iter_external_refs(value, f"{json_path}[{index}]")


def iter_nested_identifiers(node, json_path: str = "$") -> Iterator[tuple[str, str, str]]:
    """Yield nested $id/$anchor, which would re-base relative refs.

    The walk resolves every ref against its document root. That is exact only
    while no subschema introduces its own base URI. Verified 0 occurrences
    across organization-knowledge and research-reliability; this keeps it that way.
    """
    if isinstance(node, Mapping):
        for keyword in ("$id", "$anchor"):
            if keyword in node and json_path != "$":
                yield json_path, keyword, str(node[keyword])
        for key, value in node.items():
            yield from iter_nested_identifiers(value, f"{json_path}.{key}")
    elif isinstance(node, (list, tuple)):
        for index, value in enumerate(node):
            yield from iter_nested_identifiers(value, f"{json_path}[{index}]")


def unresolved_external_refs(documents: Mapping[Path, Mapping]) -> list[tuple[Path, str, str, str]]:
    """Resolve every external $ref in every document. Returns findings."""
    registry = _registry_from_documents(documents)
    findings: list[tuple[Path, str, str, str]] = []
    for path, document in documents.items():
        resolver = registry.resolver_with_root(_resource(path, document))
        for json_path, ref in iter_external_refs(document):
            try:
                resolver.lookup(ref)
            except Unresolvable as exc:
                findings.append((path, json_path, ref, f"{type(exc).__name__}: {exc}"))
    return findings


def assert_schema_family_resolves(
    directory: Path,
    *,
    expected_documents: int,
    expected_external_refs: int,
    required_filenames: tuple[str, ...] = (),
) -> None:
    """Fail closed unless `directory` is a whole, fully resolvable family.

    `expected_documents` / `expected_external_refs` are NOT decoration. Without
    them an empty or mis-globbed directory yields zero documents and zero refs,
    the walk finds nothing, and the guard passes vacuously -- the same shape of
    hole as the spec this replaces.
    """
    if not directory.is_dir():
        raise SchemaFamilyError(f"{directory}: schema directory is missing")

    documents = parse_schema_family(directory)

    present = {path.name for path in documents}
    missing = [name for name in required_filenames if name not in present]
    if missing:
        raise SchemaFamilyError(f"{directory}: required schema file(s) absent: {sorted(missing)}")

    if len(documents) != expected_documents:
        raise SchemaFamilyError(
            f"{directory}: expected {expected_documents} *.schema.json documents, "
            f"found {len(documents)}: {sorted(present)}"
        )

    nested = [
        (path.name, json_path, keyword, value)
        for path, document in documents.items()
        for json_path, keyword, value in iter_nested_identifiers(document)
    ]
    if nested:
        raise SchemaFamilyError(
            f"{directory}: nested $id/$anchor re-bases relative $refs, which this "
            f"root-anchored walk does not model: {nested}"
        )

    total_refs = sum(1 for document in documents.values() for _ in iter_external_refs(document))
    if total_refs != expected_external_refs:
        raise SchemaFamilyError(
            f"{directory}: expected {expected_external_refs} external $refs across "
            f"the family, found {total_refs} -- a zero or reduced count means the "
            f"walk is no longer exercising cross-file resolution"
        )

    findings = unresolved_external_refs(documents)
    if findings:
        rendered = "\n".join(
            f"    {path.name} at {json_path}: {ref} -> {reason}"
            for path, json_path, ref, reason in findings
        )
        raise SchemaFamilyError(
            f"{directory}: {len(findings)} unresolvable external $ref(s):\n{rendered}"
        )


# --- Additions required by the sign-off round, kept separate from the reviewed
# --- assertion logic above.


class SchemaFamilyExpectation(NamedTuple):
    """Exact, never-defaulted expectations for one relocated schema family.

    `filenames` is EXHAUSTIVE and `len(filenames) == len(expected_ids)`, which is
    what closes the set. organization_knowledge proved by execution why: for a
    family with zero external `$ref`s, `expected_documents` is cardinality-only,
    so replacing every document with an unrelated stub of the right count PASSES
    under count-only pinning and FAILS under exhaustive naming. The 27 external
    refs in organization-knowledge pin filenames as a side effect of resolution;
    task_outbox (1/0) and research_tables (2/0) get no such protection for free.

    `expected_ids` freezes each document's `$id`. Refs resolve against `$id`, not
    filesystem paths, so a "tidy" rename of one `$id` breaks resolution into
    `platform_service_gateway._validate_schema`'s `except Exception` and becomes
    PlatformServiceNotAvailable: the identical silent failure this guard exists to
    prevent. A dropped `$id` is invisible to the resolution walk alone because
    `_registry_from_documents` falls back to `path.as_uri()`.
    """

    external_refs: int
    expected_ids: Mapping[str, str]

    @property
    def filenames(self) -> tuple[str, ...]:
        return tuple(sorted(self.expected_ids))

    @property
    def documents(self) -> int:
        return len(self.expected_ids)


_ORGANIZATION_KNOWLEDGE_BASE = "https://binah.com/contracts/organization-knowledge"
_RESEARCH_RELIABILITY_BASE = "https://binah.com/contracts/research-reliability"

EXPECTED_FAMILIES: Mapping[str, SchemaFamilyExpectation] = {
    # 30 after OKL Slice 1B: the knowledge.resolve.v1 receipt became an inline
    # closed superset of the common.v1 ReceiptRef (so `included_articles` could
    # land without widening the shared def), which removes exactly one
    # external $ref from the family. common.v1 itself is unchanged.
    "organization_knowledge/schemas": SchemaFamilyExpectation(
        external_refs=30,
        expected_ids={
            name: f"{_ORGANIZATION_KNOWLEDGE_BASE}/{name}"
            for name in (
                "common.v1.schema.json",
                "knowledge.accepted-publication.v1.schema.json",
                "knowledge.delete.v1.schema.json",
                "knowledge.evidence.v1.schema.json",
                "knowledge.expand.v1.schema.json",
                "knowledge.identity-resolution.v1.schema.json",
                "knowledge.operational-context.v1.schema.json",
                "knowledge.outcome-observation.v1.schema.json",
                "knowledge.publish.v1.schema.json",
                "knowledge.receipt.v1.schema.json",
                "knowledge.reflection.v1.schema.json",
                "knowledge.resolve.v1.schema.json",
            )
        },
    ),
    "task_outbox/schemas": SchemaFamilyExpectation(
        external_refs=0,
        expected_ids={
            "schedule-admission.v1.schema.json": (
                "https://binah.local/contracts/task-outbox/schedule-admission.v1.schema.json"
            )
        },
    ),
    "research_tables/schemas": SchemaFamilyExpectation(
        external_refs=0,
        expected_ids={
            name: f"{_RESEARCH_RELIABILITY_BASE}/{name}"
            for name in (
                "research-domain.v1.schema.json",
                "research-source-operation.v1.schema.json",
            )
        },
    ),
}

# Refs still spelled docs/... are unmigrated legacy, not a resolution target. The
# only remaining one is the agent-interaction-plane family, descoped because any
# file carrying its architecture unit is a hard evaluation trigger. Pinned so a
# NEW docs/-prefixed ref fails the build rather than using the exemption as a
# side door.
EXPECTED_LEGACY_DOCS_INTERFACES = 1
EXPECTED_LEGACY_DOCS_REFS = 2


def assert_expected_schema_ids(directory: Path, expected_ids: Mapping[str, str]) -> None:
    """Fail closed unless every document's `$id` is byte-identical to its pin."""
    documents = parse_schema_family(directory)
    actual = {path.name: document.get("$id") for path, document in documents.items()}
    drifted = {
        name: (expected, actual.get(name))
        for name, expected in expected_ids.items()
        if actual.get(name) != expected
    }
    if drifted:
        rendered = "\n".join(
            f"    {name}: expected {expected!r}, found {found!r}"
            for name, (expected, found) in sorted(drifted.items())
        )
        raise SchemaFamilyError(
            f"{directory}: {len(drifted)} schema document(s) whose frozen $id "
            f"drifted -- refs resolve against $id, not paths:\n{rendered}"
        )


def assert_expected_family(backend_root: Path, relative_directory: str) -> None:
    """Assert one declared family is whole, resolvable, exactly named, and pinned."""
    expectation = EXPECTED_FAMILIES[relative_directory]
    # Absolute: the reviewed walk registers each document under path.as_uri(),
    # which raises on a relative path.
    directory = (backend_root / relative_directory).resolve()
    assert_schema_family_resolves(
        directory,
        expected_documents=expectation.documents,
        expected_external_refs=expectation.external_refs,
        required_filenames=expectation.filenames,
    )
    assert_expected_schema_ids(directory, expectation.expected_ids)

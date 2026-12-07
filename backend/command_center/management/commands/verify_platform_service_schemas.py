"""Fail the image build unless every platform-service schema family is whole.

Runs as a Dockerfile RUN layer immediately after `COPY . .`, against the IMAGE
filesystem and never a checkout. That distinction is the whole point: a checkout
run passes for a present-but-untracked file, which is exactly the
local-passes/image-fails mode that produced the defect this command exists to
prevent. The complementary half -- proving the files are TRACKED rather than
swallowed by .gitignore -- cannot live here at all, because `.dockerignore`
strips `.git/` and `.gitignore` from the build context; it lives in the
checkout-side harness tests, and neither half substitutes for the other.

Three rules, keyed on reference SHAPE so no file has to name a hard-trigger
architecture unit:

1. Package-local refs (not beginning `docs/`) MUST resolve, parse, and yield a
   Mapping at their `#/$defs` pointer, and every declared family is walked
   document by document with `resolver.lookup()` called on each external `$ref`.
   Registry construction registers resources; it does not resolve them, and
   `check_schema` does not follow external `$ref`, so a half-moved family is
   otherwise silent at build time and -- because `_validate_schema` folds
   `Unresolvable` into `PlatformServiceNotAvailable` -- indistinguishable at
   runtime from the outage this repairs.
2. Refs still beginning `docs/` are unmigrated legacy. Assert they do NOT
   resolve, report them, and pin the count exactly, so a NEW `docs/`-prefixed
   ref fails the build rather than using the exemption as a side door.
3. The enforced package-local set must be NON-EMPTY.

Families are enumerated BY DIRECTORY against declared pins rather than
discovered from the registry, because `research_tables` has no registry
interface at all -- its references live in `dev_harness/research_reliability.yaml`,
which is outside the `./backend` build context. A registry-walking guard would
find zero documents for it and pass vacuously: the same scanned-nothing-so-clean
antipattern this slice is fixing elsewhere. The registry walk is a separate rule
over interface `request_schema`/`result_schema` only, never `contract_paths` --
those are required to stay `docs/`-prefixed by `contracts.py`, and folding them
in would put a surviving docs directory in the legacy bucket and blow the pin.

Registry and filesystem reads only: no model imports, no database access.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from django.core.management.base import BaseCommand, CommandError

from command_center.platform_service_gateway import (
    BACKEND_ROOT,
    PlatformServiceGatewayError,
    _json_pointer,
    _resolved_schema_path,
)
from command_center.platform_service_schema_guard import (
    EXPECTED_FAMILIES,
    EXPECTED_LEGACY_DOCS_INTERFACES,
    EXPECTED_LEGACY_DOCS_REFS,
    SchemaFamilyError,
    assert_expected_family,
)
from command_center.registry import get_architecture

LEGACY_PREFIX = "docs/"


def _interface_schema_refs() -> list[tuple[str, str, str]]:
    """Every (service, interface, ref) from interface request/result schemas."""
    architecture = get_architecture()
    refs: list[tuple[str, str, str]] = []
    for service_key, service in sorted(architecture.platform_services.items()):
        for interface in service.interfaces:
            identity = f"{service_key}.{interface.key}@{interface.version}"
            for ref in (interface.request_schema, interface.result_schema):
                if ref:
                    refs.append((service_key, identity, str(ref)))
    return refs


def _assert_package_local_ref_is_usable(ref: str) -> None:
    """Rule 1, per reference: resolve, parse, and reach a Mapping at the pointer."""
    _path_value, _, fragment = ref.partition("#")
    path = _resolved_schema_path(ref)
    if not path.is_file():
        raise SchemaFamilyError(f"{ref}: schema file is absent in the image at {path}")
    try:
        document: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SchemaFamilyError(f"{ref}: unreadable or invalid JSON: {exc}") from exc
    if not isinstance(document, Mapping):
        raise SchemaFamilyError(f"{ref}: schema document must be a JSON object")
    try:
        target = _json_pointer(document, fragment.removeprefix("/"))
    except PlatformServiceGatewayError as exc:
        raise SchemaFamilyError(f"{ref}: pointer does not resolve: {exc}") from exc
    if not isinstance(target, Mapping):
        raise SchemaFamilyError(f"{ref}: pointer target must be a JSON object")


def _declared_family_for(ref: str) -> str | None:
    for relative_directory in EXPECTED_FAMILIES:
        if ref.startswith(f"{relative_directory}/"):
            return relative_directory
    return None


class Command(BaseCommand):
    help = (
        "Assert every platform-service schema family is present and fully "
        "resolvable inside this filesystem. Intended to run in the image build."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Emit a machine-readable report instead of human-readable lines.",
        )

    def handle(self, *args, **options) -> None:
        failures: list[str] = []
        report: dict[str, Any] = {
            "backend_root": str(BACKEND_ROOT),
            "families": {},
            "package_local_refs": [],
            "legacy_docs_refs": [],
        }

        # Rule 1a: every declared family, enumerated by directory.
        for relative_directory, expectation in EXPECTED_FAMILIES.items():
            entry = {
                "expected_documents": expectation.documents,
                "expected_external_refs": expectation.external_refs,
                "required_filenames": list(expectation.filenames),
            }
            try:
                assert_expected_family(BACKEND_ROOT, relative_directory)
                entry["ok"] = True
            except SchemaFamilyError as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
                failures.append(str(exc))
            report["families"][relative_directory] = entry

        # Rule 1b + rule 2: partition the registry's interface refs by shape.
        legacy_interfaces: set[str] = set()
        legacy_refs: list[str] = []
        package_local: list[str] = []
        for _service_key, identity, ref in _interface_schema_refs():
            if ref.startswith(LEGACY_PREFIX):
                legacy_interfaces.add(identity)
                legacy_refs.append(ref)
                resolved = (BACKEND_ROOT / ref.partition("#")[0]).resolve()
                if resolved.is_file():
                    failures.append(
                        f"{identity}: legacy docs/ reference {ref} unexpectedly "
                        "resolves inside the backend package; migrate it and pin "
                        "the new family instead of widening the exemption"
                    )
                report["legacy_docs_refs"].append({"interface": identity, "ref": ref})
                continue

            package_local.append(ref)
            report["package_local_refs"].append({"interface": identity, "ref": ref})
            if _declared_family_for(ref) is None:
                failures.append(
                    f"{identity}: package-local reference {ref} belongs to no "
                    "declared family, so nothing pins its document count, its "
                    "filenames, or its $id values"
                )
                continue
            try:
                _assert_package_local_ref_is_usable(ref)
            except (SchemaFamilyError, PlatformServiceGatewayError) as exc:
                failures.append(f"{identity}: {exc}")

        # Rule 3: the enforced set must not be empty.
        if not package_local:
            failures.append(
                "no package-local platform-service schema references were found, "
                "so this guard would pass without asserting anything"
            )

        if len(legacy_interfaces) != EXPECTED_LEGACY_DOCS_INTERFACES or len(
            legacy_refs
        ) != EXPECTED_LEGACY_DOCS_REFS:
            failures.append(
                "legacy docs/-prefixed schema references drifted: expected "
                f"{EXPECTED_LEGACY_DOCS_INTERFACES} interface(s) / "
                f"{EXPECTED_LEGACY_DOCS_REFS} ref(s), found "
                f"{len(legacy_interfaces)} / {len(legacy_refs)} "
                f"({sorted(legacy_interfaces)})"
            )

        report["ok"] = not failures
        report["failures"] = failures

        if options.get("as_json"):
            self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
        else:
            for relative_directory, entry in sorted(report["families"].items()):
                state = "ok" if entry["ok"] else "FAILED"
                self.stdout.write(
                    f"{state}: {relative_directory} "
                    f"({entry['expected_documents']} documents, "
                    f"{entry['expected_external_refs']} external refs)"
                )
            self.stdout.write(
                f"package-local refs: {len(package_local)}; "
                f"legacy docs/ refs: {len(legacy_refs)} across "
                f"{len(legacy_interfaces)} interface(s)"
            )

        if failures:
            raise CommandError(
                "platform-service schema verification failed:\n"
                + "\n".join(f"  - {failure}" for failure in failures)
            )

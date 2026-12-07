"""Write one organization's Brain as the canonical, digestible bundle file.

This is how ``migration/fixtures/<client>/brain_bundle.yaml`` is produced and how it is
regenerated for a diff. It reads only; it refuses state the bundle cannot represent
instead of dropping it, so a regenerated file either matches the format exactly or the
run fails with the field that stopped it.

Usage::

    python manage.py export_brain_bundle --org-id <uuid> --client <client>
    python manage.py export_brain_bundle --org-id <uuid> --client <client> \
        --source-label "product-path Brain migration output" --out /tmp/bundle.yaml
"""

from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import CommandError

from organization_knowledge import brain_bundle
from tenancy.connection_manager import current_tenant_db_alias
from tenancy.context import clear_current_organization, set_current_organization_id
from tenancy.management.tenant_command import TenantScopedCommand
from tenancy.rls import tenant_database_unit_if_unbound


class Command(TenantScopedCommand):
    help = (
        "Export one organization's native Brain as the canonical brain-bundle@1 file "
        "(pages, claims, links) plus its sha256 digest."
    )

    def add_tenant_arguments(self, parser) -> None:
        parser.add_argument(
            "--client",
            required=True,
            help="Client slug the bundle is written for (names the fixture directory)",
        )
        parser.add_argument(
            "--org-slug",
            default=None,
            help="Cross-check only: the slug of the organization the tenant selector bound",
        )
        parser.add_argument(
            "--out",
            default="",
            help=(
                "Write here instead of migration/fixtures/<client>/brain_bundle.yaml "
                "(use for a regeneration diff)"
            ),
        )
        parser.add_argument(
            "--source-label",
            default="",
            help="How this Brain was produced, recorded in the bundle's provenance",
        )
        parser.add_argument("--json", action="store_true", help="Print one JSON object")

    def handle_tenant(self, *args, tenant_db_alias=None, **options) -> None:
        organization = self.resolve_organization(options)
        bound_slug = (options.get("org_slug") or "").strip()
        if bound_slug and bound_slug != organization.slug:
            raise CommandError(
                f"--org-slug {bound_slug!r} does not match the bound organization "
                f"({organization.slug!r}). Nothing ran."
            )
        client = (options["client"] or "").strip()
        set_current_organization_id(organization.id)
        try:
            with tenant_database_unit_if_unbound(
                str(organization.id), using=current_tenant_db_alias()
            ):
                export = brain_bundle.export_bundle_document(
                    organization=organization,
                    client=client,
                    source_label=(options["source_label"] or "").strip(),
                )
        except brain_bundle.BrainBundleError as exc:
            raise CommandError(f"{exc.code}: {exc}") from exc
        finally:
            clear_current_organization()
        destination = (
            Path(options["out"]).expanduser()
            if (options["out"] or "").strip()
            else brain_bundle.fixture_path(client)
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(brain_bundle.canonical_yaml(export.document), encoding="utf-8")
        receipt = {
            "mode": "export",
            "client": client,
            "organization": organization.slug,
            "organization_id": str(organization.id),
            "path": str(destination),
            "written": True,
            "digest": export.digest,
            "pages": export.page_count,
            "links": export.link_count,
            "by_type": dict(export.counts_by_type),
            "by_group": dict(export.counts_by_group),
            "page_status": dict(export.counts_by_status),
            "legacy_page_types": list(export.legacy_page_types),
            "claims_excluded": export.claims_excluded,
            "links_excluded": export.links_excluded,
        }
        if options["json"]:
            self.stdout.write(json.dumps(receipt, sort_keys=True))
            return
        lines = [
            "BRAIN BUNDLE EXPORT",
            f"client={client} organization={organization.slug}",
            f"pages={export.page_count} links={export.link_count}",
            "by group: "
            + " ".join(f"{key}={value}" for key, value in sorted(export.counts_by_group.items())),
            "by type: "
            + " ".join(f"{key}={value}" for key, value in sorted(export.counts_by_type.items())),
            "page status: "
            + " ".join(f"{key}={value}" for key, value in sorted(export.counts_by_status.items())),
            f"legacy_page_types={','.join(export.legacy_page_types) or 'none'}",
            f"claims_excluded={export.claims_excluded} links_excluded={export.links_excluded}",
            f"digest={export.digest}",
        ]
        lines.append(f"written={destination}")
        self.stdout.write("\n".join(lines))

"""Curate an exported Brain bundle with the operator's recorded source rules."""
import os
from pathlib import Path

import yaml
from django.core.management.base import BaseCommand, CommandError

from organization_knowledge.brain_bundle import parse_bundle, require_client_slug
from organization_knowledge.migration.bundle_curation import curate_document, lint_document
from organization_knowledge.migration.client_data import load_client_fixture


class Command(BaseCommand):
    help = "Verify a source export, apply recorded curation rules and write a new bundle."

    def add_arguments(self, parser):
        parser.add_argument("--client", required=True)
        parser.add_argument("--source", type=Path, required=True)
        parser.add_argument("--out", type=Path, required=True)

    def handle(self, *args, **options):
        client = require_client_slug(options["client"])
        if not os.environ.get("BINAH_IMPORT_CORPUS_ROOT"):
            raise CommandError("Set BINAH_IMPORT_CORPUS_ROOT to the operator corpus directory.")
        if load_client_fixture(client, "bundle_curation") is None:
            raise CommandError(f"No bundle_curation.yaml is recorded for {client}.")
        source = options["source"]
        document = yaml.safe_load(source.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or document.get("client") != client:
            raise CommandError("The export must name the client whose rules are being applied.")
        curated = curate_document(document, client=client)
        parse_bundle(curated, label=source.name)
        findings = lint_document(curated)
        if findings:
            raise CommandError("\n".join(findings))
        output = yaml.safe_dump(curated, sort_keys=False, allow_unicode=True)
        with options["out"].open("x", encoding="utf-8") as target:
            target.write(output)
        self.stdout.write(f"Wrote {len(curated['pages'])} pages to {options['out']}")

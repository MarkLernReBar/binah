"""Migrate V2 markdown knowledge documents into the V3 Company Brain.

Reads a directory of markdown documents, parses wiki-style links between them,
creates BrainPage records and BrainLink edges, and reports what was created.

The migration establishes edges BEFORE pages land in the Brain: when one document
links to another, a BrainLink is created. Documents with no inbound links and no
outbound links are still imported but flagged as orphans for later filing.

Usage:
    python manage.py migrate_brain_documents --source /path/to/v2/docs --org-slug acme
    python manage.py migrate_brain_documents --source /path/to/v2/docs --org-slug acme --dry-run
    python manage.py migrate_brain_documents --source /path/to/v2/docs --org-slug acme --page-type company

Link syntax recognized:
    [[page-name]] or [[page-name|display text]]
    [display text](page-name)
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils.text import slugify

from organization_knowledge.models import BrainLink, BrainPage
from tenancy.connection_manager import current_tenant_db_alias


# Wiki-style links: [[target]] or [[target|display]]
_WIKI_LINK_RE = re.compile(r"\[\[([^\]|]+?)(?:\|([^\]]+?))?\]\]")
# Markdown links: [display](target)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
# Markdown headings
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$", re.MULTILINE)
# Front-matter-ish title (first line starting with # or the filename)
_TITLE_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)

# Default page type when inference fails
DEFAULT_PAGE_TYPE = "concept"


class Command(BaseCommand):
    help = "Migrate V2 markdown knowledge documents into the V3 Company Brain"

    def add_arguments(self, parser):
        parser.add_argument(
            "--source",
            required=True,
            help="Directory containing V2 markdown documents",
        )
        parser.add_argument(
            "--org-slug",
            required=True,
            help="Organization slug to import into",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Parse and report without writing to the database",
        )
        parser.add_argument(
            "--page-type",
            default=None,
            help="Force page type for all documents (default: infer from content)",
        )
        parser.add_argument(
            "--author-ref",
            default="v2-migration",
            help="Author reference for imported pages",
        )

    def handle(self, *args, **options):
        source = Path(options["source"])
        if not source.is_dir():
            raise CommandError(f"Source directory not found: {source}")

        # Resolve organization
        from users.models import Organization

        try:
            org = Organization.objects.get(slug=options["org_slug"])
        except Organization.DoesNotExist:
            raise CommandError(f"Organization not found: {options['org_slug']}")

        # Collect markdown files
        files = sorted(source.glob("**/*.md")) + sorted(source.glob("**/*.markdown"))
        if not files:
            self.stderr.write(self.style.WARNING(f"No markdown files found in {source}"))
            return

        self.stdout.write(f"Found {len(files)} markdown documents")

        # Phase 1: Parse all documents
        docs: List[Dict[str, Any]] = []
        for filepath in files:
            doc = self._parse_document(filepath, source, options)
            docs.append(doc)

        # Phase 2: Build link graph
        slug_to_doc: Dict[str, Dict[str, Any]] = {}
        for doc in docs:
            slug_to_doc[doc["slug"]] = doc

        # Count inbound links
        for doc in docs:
            doc["inbound"] = 0
        for doc in docs:
            for target_slug in doc["outgoing_links"]:
                if target_slug in slug_to_doc:
                    slug_to_doc[target_slug]["inbound"] += 1

        # Phase 3: Report
        self._report(docs, slug_to_doc)

        # Phase 4: Write to database
        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("Dry run — no changes written"))
            return

        created_pages, created_links = self._write_to_brain(
            docs, slug_to_doc, org, options
        )

        self.stdout.write(
            self.style.SUCCESS(
                f"Migration complete: {created_pages} pages, {created_links} links"
            )
        )

    def _parse_document(
        self, filepath: Path, source_root: Path, options: Dict
    ) -> Dict[str, Any]:
        """Parse one markdown document into a structured record."""
        raw = filepath.read_text(encoding="utf-8")

        # Extract title from first heading or filename
        title_match = _TITLE_RE.search(raw)
        title = title_match.group(1).strip() if title_match else filepath.stem.replace("-", " ").replace("_", " ").title()

        # Generate slug from relative path (preserves directory structure)
        rel = filepath.relative_to(source_root)
        slug = slugify(str(rel.with_suffix("")))
        # Clean slug: lowercase, hyphens, max 200
        slug = re.sub(r"[^a-z0-9-]", "-", slug.lower())
        slug = re.sub(r"-+", "-", slug).strip("-")[:200]

        # Extract outgoing links
        outgoing_links: Set[str] = set()
        for match in _WIKI_LINK_RE.finditer(raw):
            target = match.group(1).strip()
            target_slug = slugify(target)
            target_slug = re.sub(r"[^a-z0-9-]", "-", target_slug.lower())
            target_slug = re.sub(r"-+", "-", target_slug).strip("-")
            if target_slug:
                outgoing_links.add(target_slug)

        for match in _MD_LINK_RE.finditer(raw):
            target = match.group(2).strip()
            # Skip external URLs
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            target_slug = slugify(target.replace(".md", "").replace(".markdown", ""))
            target_slug = re.sub(r"[^a-z0-9-]", "-", target_slug.lower())
            target_slug = re.sub(r"-+", "-", target_slug).strip("-")
            if target_slug:
                outgoing_links.add(target_slug)

        # Infer page type from content
        page_type = options.get("page_type") or self._infer_page_type(title, raw)

        return {
            "filepath": filepath,
            "title": title,
            "slug": slug,
            "body": raw,
            "page_type": page_type,
            "outgoing_links": outgoing_links,
            "inbound": 0,
        }

    def _infer_page_type(self, title: str, body: str) -> str:
        """Infer page type from title and content heuristics."""
        title_lower = title.lower()
        body_lower = body.lower()

        if any(kw in title_lower for kw in ("index", "overview", "toc", "contents")):
            return "index"
        if any(kw in title_lower for kw in ("company", "org", "about")):
            return "company"
        if any(kw in title_lower for kw in ("segment", "vertical", "market")):
            return "segment"
        if any(kw in title_lower for kw in ("account", "customer", "client")):
            return "account"
        if any(kw in title_lower for kw in ("person", "contact", "team", "people")):
            return "person"
        if any(kw in title_lower for kw in ("play", "playbook", "process", "workflow")):
            return "play"
        if any(kw in title_lower for kw in ("outcome", "result", "win", "loss")):
            return "outcome"
        if any(kw in title_lower for kw in ("source", "reference", "link")):
            return "source"
        if "agent" in title_lower or "aria" in title_lower:
            return "agent"
        return DEFAULT_PAGE_TYPE

    def _report(self, docs: List[Dict], slug_to_doc: Dict) -> None:
        """Print a summary of what was parsed."""
        orphans = [d for d in docs if d["inbound"] == 0 and not d["outgoing_links"]]
        hubs = [d for d in docs if d["inbound"] >= 3]
        link_count = sum(len(d["outgoing_links"]) for d in docs)

        self.stdout.write(f"\nParsed {len(docs)} documents")
        self.stdout.write(f"Total outgoing links: {link_count}")
        self.stdout.write(f"Orphan documents (no links): {len(orphans)}")
        self.stdout.write(f"Hub documents (3+ inbound): {len(hubs)}")

        if hubs:
            self.stdout.write("\nTop hubs:")
            for doc in sorted(hubs, key=lambda d: -d["inbound"])[:10]:
                self.stdout.write(f"  {doc['slug']} ({doc['inbound']} inbound)")

        if orphans:
            self.stdout.write(f"\nOrphans to file manually: {len(orphans)}")
            for doc in orphans[:10]:
                self.stdout.write(f"  {doc['slug']}")
            if len(orphans) > 10:
                self.stdout.write(f"  ... and {len(orphans) - 10} more")

    def _write_to_brain(
        self,
        docs: List[Dict],
        slug_to_doc: Dict,
        org,
        options: Dict,
    ) -> Tuple[int, int]:
        """Write documents and links to the Brain."""
        created_pages = 0
        created_links = 0
        now = datetime.now(timezone.utc)

        with transaction.atomic(using=current_tenant_db_alias()):
            # Create pages first
            page_map: Dict[str, BrainPage] = {}
            for doc in docs:
                # Check if page already exists
                existing = BrainPage.objects.filter(
                    organization=org, slug=doc["slug"]
                ).first()
                if existing:
                    self.stdout.write(f"  Skip (exists): {doc['slug']}")
                    page_map[doc["slug"]] = existing
                    continue

                page = BrainPage.objects.create(
                    organization=org,
                    page_type=doc["page_type"],
                    title=doc["title"],
                    slug=doc["slug"],
                    body=doc["body"],
                    status=BrainPage.Status.ACCEPTED,
                    as_of=now,
                    author_kind=BrainPage.AuthorKind.SYSTEM,
                    author_ref=options.get("author_ref", "v2-migration"),
                )
                page_map[doc["slug"]] = page
                created_pages += 1

            # Create links
            for doc in docs:
                source_page = page_map.get(doc["slug"])
                if not source_page:
                    continue
                for target_slug in doc["outgoing_links"]:
                    target_page = page_map.get(target_slug)
                    if not target_page:
                        continue
                    # Check for existing link
                    existing_link = BrainLink.objects.filter(
                        organization=org,
                        source_page=source_page,
                        target_page=target_page,
                    ).first()
                    if existing_link:
                        continue
                    BrainLink.objects.create(
                        organization=org,
                        source_page=source_page,
                        target_page=target_page,
                        anchor_text=doc["title"][:255],
                    )
                    created_links += 1

        return created_pages, created_links

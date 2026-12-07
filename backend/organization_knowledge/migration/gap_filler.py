"""Fill known gaps in the Brain migration with source-backed content.

The pages that the extractors do not cover are data, kept per client in
``fixtures/<client>/gap_pages.yaml`` (see :mod:`organization_knowledge.migration.client_data`).
This module reads that data and stamps each page with the source reference; it names no client.

Used by the runner via the ``gap_fill`` source kind.
"""

from __future__ import annotations

from typing import Any

from organization_knowledge.migration.client_data import load_gap_pages


def fill_known_gaps(client: str, source_ref: str = "gap-filler") -> list[dict[str, Any]]:
    """The client's gap pages, or an empty list when the client has none on file."""

    return load_gap_pages(client, source_ref)

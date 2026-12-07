"""Connected sources: pull external material into governed workspace review.

What this app owns, and what it deliberately does not:

* IT OWNS THE CONNECTION: which provider, which locator, whose credential, whether
  the workspace consented to review that material, the checkpoint cursor, and the
  last run's truthful status.
* IT OWNS THE PULL LOOP: bounded pages, per-change idempotency, a recheck before
  every provider call, and cursors written only after the proposals they cover are
  durable.
* IT DOES NOT OWN THE PROVIDER. The adapters live behind
  ``connected_sources.providers`` (``validate_locator``, ``pull_page``,
  ``ProviderError``); this package reaches them through :mod:`.integration` and
  never vendors a copy, so a test can substitute a fake module without editing the
  package.
* IT DOES NOT OWN REVIEW. Every item becomes a ``proposed`` Brain page/claim
  through :func:`organization_knowledge.brain_external_ingest.ingest_external_signal`,
  which is the existing governed door. Nothing here accepts knowledge, and nothing
  here reads a source's material back out.

No provider credential is read outside :mod:`.secrets`, which delegates sealing to
``binah_providers.crypto`` — the build's one encrypted-at-rest helper.
"""

from __future__ import annotations

__all__: list[str] = []

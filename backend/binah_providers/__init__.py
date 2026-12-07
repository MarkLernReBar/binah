"""Binah's provider layer: the surface that owns models, the web, and private memory.

The knowledge surface may not import the model runtime, the fetch stack or the
agent-memory mount: those are other surfaces' code. It therefore depends on
*ports* (small callables registered at app startup) and this package supplies
them together with the provider configuration they read.

What lives here, and what it may import:

* provider configuration and model resolution (``models``, ``model_resolution``),
* the public-page reader and its SSRF boundary (``ssrf``, ``page_fetch``, ``page_reader``),
* the actor-private notepad (``private_notes``),
* nightly dreaming's configuration, context, reads and handlers
  (``dreaming_config``, ``dreaming_context``, ``dreaming_observation``,
  ``dreaming_reads``, ``dreaming_handlers``),
* one place that binds all of the above to the consuming surfaces
  (``registration``).

Nothing here imports the knowledge surface at module level, and nothing imports
the binah project package, tenancy, Celery or a product-specific model. Keep it that way:
this package is the only place a provider credential is read.
"""

from __future__ import annotations

__all__ = ["__version__"]

#: Bumped when a registered port's signature or a receipt field changes.
__version__ = "1.0.0"

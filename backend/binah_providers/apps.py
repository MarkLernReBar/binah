"""The Django app. Its only startup job is to fill the consumer's ports.

Binding happens here, once, at startup, because the consumer calls a port at the
moment it needs one and refuses when none is registered. ``autoregister`` can be
switched off (``BINAH_PROVIDER_AUTOREGISTER=false``) for a deployment that binds
the ports itself — for example a test suite that wants a stub reader.

The registration report is kept on the app config, so a health view or a test can
ask what actually bound without re-registering anything.
"""

from __future__ import annotations

import logging

from django.apps import AppConfig

logger = logging.getLogger(__name__)


class BinahProvidersConfig(AppConfig):
    name = "binah_providers"
    verbose_name = "Binah providers"
    default_auto_field = "django.db.models.BigAutoField"

    #: Set in :meth:`ready`; ``None`` when registration did not run.
    registration_report: object | None = None

    def ready(self) -> None:
        from .config import autoregister_enabled

        if not autoregister_enabled():
            logger.info(
                "binah provider ports: autoregistration is switched off; "
                "the deployment binds them itself"
            )
            return

        from .registration import register_all

        self.registration_report = register_all()

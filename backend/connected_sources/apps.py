"""App config: register the pull schedule family once, at startup."""

from __future__ import annotations

from django.apps import AppConfig


class ConnectedSourcesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "connected_sources"
    verbose_name = "Connected sources"

    def ready(self) -> None:
        """Register the pull family.

        A registration is not an admission: the family stays inert until a
        workspace has an enabled source, because its ``candidate_rows`` reads the
        tenant's own connections before yielding anything.
        """

        from .schedule_families import register_connected_sources_schedule_families

        register_connected_sources_schedule_families()

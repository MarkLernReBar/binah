"""App startup: register the generic contributions, wire nothing else.

WHAT ``ready()`` DOES. One thing -- it registers this boundary's contributions
into the shared Organization Knowledge registry, and cross-checks that no other
surface has claimed the same keys under different configuration. Every operation
that needs storage is reached through the ports in
:mod:`knowledge_inputs.ports`, which the Organization Knowledge owner wires at its
own startup. Registering those from here would be this app answering for a
store it does not own.

WHAT IT DELIBERATELY SKIPS. ``makemigrations`` must see only model state, so the
registry work (which imports the knowledge registries and validates contracts)
does not run under it -- the same guard ``organization_knowledge.apps`` uses.
"""

from django.apps import AppConfig


class KnowledgeInputsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "knowledge_inputs"
    label = "knowledge_inputs"

    def ready(self) -> None:
        import sys

        if any(command in sys.argv for command in ("makemigrations", "collectstatic")):
            return

        from .contributions import register_knowledge_input_contributions

        register_knowledge_input_contributions()

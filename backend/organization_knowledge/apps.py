from django.apps import AppConfig


def install_library_version_guard(sender, using: str = "default", **kwargs) -> None:
    """Install the catalog's version trigger after any schema build.

    A migrated database gets it from migration 0024. The pull-request lane builds
    its schema from the models (``--no-migrations``), which never runs that
    migration, so the trigger, policy and version rows have to be installed
    here or every catalog read would refuse the guard. Idempotent by design.
    """

    from .library_version import post_migrate_install

    post_migrate_install(sender, using=using, **kwargs)


class OrganizationKnowledgeConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "organization_knowledge"
    label = "organization_knowledge"

    def ready(self) -> None:
        """Restore guarded managers after the generic tenancy registration pass.

        ``tenancy`` adds a plain ``all_objects`` manager to inherited models and
        replaces ``objects`` with its generic scoped manager.  Organization
        Knowledge needs both behaviors plus its append-only queryset guard, so
        this app-owned projection is installed after that registration hook.
        """

        import sys

        # Keep migration state deterministic: the runtime projection below is
        # deliberately not part of Django's schema history.
        if "makemigrations" in sys.argv:
            return

        from django.db.models.signals import post_migrate

        post_migrate.connect(
            install_library_version_guard,
            sender=self,
            dispatch_uid="organization_knowledge.library_version_guard",
        )

        from tenancy.scoping import OrganizationScopedManager

        from .models import (
            AcceptedKnowledgeInvalidation,
            AcceptedKnowledgeProjection,
            AcceptedKnowledgeRelationship,
            AcceptedKnowledgeRetraction,
            AcceptedKnowledgeRevision,
            Brief,
            ImmutableKnowledgeQuerySet,
            KnowledgeAccessPolicy,
            KnowledgeAccessReceipt,
            KnowledgeCandidate,
            KnowledgeCandidateInput,
            KnowledgeEffectLedgerEntry,
            KnowledgeEvidence,
            KnowledgeIdentityProjection,
            KnowledgeIdentityRevision,
            KnowledgeInvalidation,
            KnowledgeObject,
            KnowledgeObjectTypeLabel,
            KnowledgeOutcomeObservation,
            KnowledgeRelationship,
            KnowledgeRevision,
            KnowledgeTombstone,
            Playbook,
            PlaybookSlot,
            PlaybookSourceBinding,
        )

        scoped_manager_class = OrganizationScopedManager.from_queryset(
            ImmutableKnowledgeQuerySet
        )
        models = (
            AcceptedKnowledgeInvalidation,
            AcceptedKnowledgeProjection,
            AcceptedKnowledgeRelationship,
            AcceptedKnowledgeRetraction,
            AcceptedKnowledgeRevision,
            Brief,
            KnowledgeAccessPolicy,
            KnowledgeAccessReceipt,
            KnowledgeCandidate,
            KnowledgeCandidateInput,
            KnowledgeEffectLedgerEntry,
            KnowledgeEvidence,
            KnowledgeIdentityProjection,
            KnowledgeIdentityRevision,
            KnowledgeInvalidation,
            KnowledgeObject,
            KnowledgeObjectTypeLabel,
            KnowledgeOutcomeObservation,
            KnowledgeRelationship,
            KnowledgeRevision,
            KnowledgeTombstone,
            Playbook,
            PlaybookSlot,
            PlaybookSourceBinding,
        )
        for model in models:
            model._meta.local_managers = [
                manager
                for manager in model._meta.local_managers
                if manager.name not in {"objects", "all_objects"}
            ]
            model._meta._expire_cache()
            scoped_manager_class().contribute_to_class(model, "objects")
            ImmutableKnowledgeQuerySet.as_manager().contribute_to_class(
                model, "all_objects"
            )
            model._meta._expire_cache()

        # Register provider-owned executable reads outward against the exact
        # canonical platform-service interfaces after every app is loaded.
        from .platform_service_handlers import register_platform_service_handlers

        register_platform_service_handlers()

        from .capabilities import register_organization_knowledge_capabilities

        register_organization_knowledge_capabilities()

        from .reflection import register_reflection_contracts
        register_reflection_contracts()

        from .brain_publication import register_brain_publication_contracts
        register_brain_publication_contracts()

        from .schedule_families import register_organization_knowledge_schedule_families

        register_organization_knowledge_schedule_families()

        # The knowledge-input boundary publishes ports and this app is their
        # owner, so they are registered here, once, after every model manager
        # and handler above is in place. Registering them from the boundary
        # would be that app answering for a store it does not own; leaving them
        # unregistered would make every governed submission and read answer 503.
        # Only when the boundary is actually installed: an installation without
        # it has nothing to serve and must not grow the import edge.
        from django.apps import apps as django_apps

        if django_apps.is_installed("knowledge_inputs"):
            from .input_bindings import register_knowledge_input_ports

            register_knowledge_input_ports()

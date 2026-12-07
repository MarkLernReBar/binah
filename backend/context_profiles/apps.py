from django.apps import AppConfig


class ContextProfilesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "context_profiles"
    verbose_name = "Context Profiles"

    def ready(self):
        # One composition hook, deliberately: bind this app to the
        # provider-neutral Organization Knowledge lens boundary it owns.
        #
        # The bind happens only when that surface is composed. This is a
        # composition check, not a fallback: with no Organization Knowledge app
        # installed there is no registry to register into, and inventing one
        # here would be a second boundary free to drift from the first. When the
        # app IS installed, a failure to bind raises rather than passing
        # silently.
        from django.apps import apps as django_apps

        if not django_apps.is_installed("organization_knowledge"):
            return

        if django_apps.is_installed("command_center"):
            from .capabilities import register_context_profile_capabilities

            register_context_profile_capabilities()

        from .organization_knowledge import register_organization_knowledge_profile_lens

        register_organization_knowledge_profile_lens()

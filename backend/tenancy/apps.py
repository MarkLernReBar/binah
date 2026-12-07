from django.apps import AppConfig


class TenancyConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "tenancy"

    def ready(self) -> None:
        from tenancy.scoping import register_organization_scoped_managers

        register_organization_scoped_managers()

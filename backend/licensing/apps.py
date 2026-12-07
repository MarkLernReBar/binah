from django.apps import AppConfig


class LicensingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "licensing"
    verbose_name = "Commercial licensing"

    def ready(self) -> None:
        from licensing import signals  # noqa: F401

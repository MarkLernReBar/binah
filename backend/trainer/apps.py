from django.apps import AppConfig


class TrainerConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "trainer"
    verbose_name = "Trainer"

    def ready(self):
        # Registration only -- never admission. The family's learning-cell gate
        # is evaluated when the fan-out beat reads the registry, not here, so a
        # worker and a beat process register the identical set.
        from .schedule_families import register_trainer_schedule_families

        register_trainer_schedule_families()

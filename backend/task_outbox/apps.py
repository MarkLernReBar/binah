from django.apps import AppConfig


class TaskOutboxConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "task_outbox"
    verbose_name = "Durable task outbox"

    def ready(self):
        # The product's one declaration of its recurring beat entries. Installed
        # here rather than in settings so every process that loads Django has the
        # identical schedule, and so an entry that disagrees with the declaration
        # fails at start-up instead of silently never firing.
        from task_outbox.beat_registry import install_beat_schedule

        install_beat_schedule()

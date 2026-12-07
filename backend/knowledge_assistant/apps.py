from django.apps import AppConfig


class KnowledgeAssistantConfig(AppConfig):
    """The assistant Knowledge boundary; it registers no signal receivers.

    The source's app startup did two things this build does not need: it
    registered Brain ports that read public pages through the research
    retrieval provider, and it subscribed the dreaming schedule. Neither has a
    caller here, so a startup hook that did either would be a registration with
    no consumer.
    """

    name = "knowledge_assistant"
    label = "knowledge_assistant"
    verbose_name = "Assistant Knowledge"
    default_auto_field = "django.db.models.BigAutoField"

from django.urls import include, path

from . import sessions

urlpatterns = [
    path("api/health/", sessions.health),
    path("api/session/", sessions.current_session),
    path("api/session/login/", sessions.sign_in),
    path("api/session/logout/", sessions.sign_out),
    path("api/assistant/", include("knowledge_assistant.urls")),
    path("api/v1/knowledge-inputs/", include("knowledge_inputs.urls")),
    path("api/v1/trainer/", include("trainer.urls")),
    path("api/v1/context-profiles/", include("context_profiles.urls")),
    path("api/v1/organization-knowledge/", include("organization_knowledge.urls")),
    path("api/v1/sources/", include("connected_sources.urls")),
]

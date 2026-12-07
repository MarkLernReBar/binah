"""URL configuration for Context Profiles."""

from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import ContextProfileViewSet

app_name = "context_profiles"

router = DefaultRouter()
router.register(r"", ContextProfileViewSet, basename="context-profile")

urlpatterns = [
    path("", include(router.urls)),
]

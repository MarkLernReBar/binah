"""URL configuration for the identity surface.

Mount this at ``/api/v1/auth/`` (see ``users.urls`` notes in the report):

    POST /api/v1/auth/login/     password login, mints the session cookie
    POST /api/v1/auth/logout/    flushes the session
    GET  /api/v1/auth/session/   anonymous-safe ``{"authenticated": bool}``
    GET  /api/v1/auth/organizations/<id>/
    GET  /api/v1/auth/profiles/  the organization directory
    GET  /api/v1/auth/profiles/<id>/
    PATCH/DELETE policy: self-only writes, no delete
"""

from django.urls import include, path
from rest_framework.routers import DefaultRouter

from users.views import (
    LoginView,
    LogoutView,
    OrganizationViewSet,
    SessionStatusView,
    UserProfileViewSet,
)

router = DefaultRouter()
router.register(r"organizations", OrganizationViewSet, basename="organization")
router.register(r"profiles", UserProfileViewSet, basename="userprofile")

app_name = "users"

urlpatterns = [
    path("login/", LoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("session/", SessionStatusView.as_view(), name="session_status"),
    path("", include(router.urls)),
]

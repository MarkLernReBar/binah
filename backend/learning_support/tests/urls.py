"""Test urlconf: the trainer surface mounted where the product mounts it.

Mirrors the single line the parent urlconf needs:

    path("api/v1/trainer/", include("trainer.urls"))

``users.urls`` is mounted too, so a test can drive the real session login instead
of only ``force_authenticate``.
"""

from django.urls import include, path

from binah import sessions

urlpatterns = [
    path("api/session/", sessions.current_session),
    path("api/session/login/", sessions.sign_in),
    path("api/v1/trainer/", include("trainer.urls")),
]

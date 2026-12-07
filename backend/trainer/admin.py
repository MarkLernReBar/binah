"""Django-admin registration for trainer rows.

Ported from ``backend/trainer/admin.py``. ``django.contrib.admin`` is not in this
build's ``INSTALLED_APPS``, so Django never autodiscovers this module — it is kept
because the moment an operator build adds admin, the two search fields below are
the difference between a usable list and a wall of UUIDs.
"""

from django.contrib import admin

from .models import TrainerComparison, TrainerSession


@admin.register(TrainerSession)
class TrainerSessionAdmin(admin.ModelAdmin):
    list_display = ("id", "organization", "context_profile", "purpose", "status", "created_at")
    list_filter = ("status", "purpose")
    search_fields = ("organization__slug", "context_profile__slug")


@admin.register(TrainerComparison)
class TrainerComparisonAdmin(admin.ModelAdmin):
    list_display = ("id", "session", "assigned_to", "prescreen_status", "choice", "created_at")
    list_filter = ("prescreen_status", "choice")

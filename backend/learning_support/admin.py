"""Django-admin registration for the learning substrate.

``django.contrib.admin`` is not installed in this build; see ``trainer/admin.py``
for why the module is kept anyway.
"""

from django.contrib import admin

from .models import AIPreference, ContentEdit, PreferenceLearningEvent


@admin.register(AIPreference)
class AIPreferenceAdmin(admin.ModelAdmin):
    list_display = ("category", "preference_key", "organization", "user", "confidence_level")
    list_filter = ("category", "confidence_level", "is_active")
    search_fields = ("organization__slug", "preference_key")


@admin.register(ContentEdit)
class ContentEditAdmin(admin.ModelAdmin):
    list_display = ("id", "organization", "edit_type", "is_processed", "created_at")
    list_filter = ("edit_type", "is_processed")


@admin.register(PreferenceLearningEvent)
class PreferenceLearningEventAdmin(admin.ModelAdmin):
    list_display = ("event_type", "preference", "organization", "created_at")
    list_filter = ("event_type",)

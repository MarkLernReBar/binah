"""The admission rules the Context Profile admin door applies.

WHY THIS IS A SEPARATE MODULE FROM ``admin.py``
-----------------------------------------------
``binah.settings`` does not install ``django.contrib.admin``, so importing a
module that DECORATES a model admin raises ``LookupError: No installed app with
label 'admin'`` at import time -- the default ``AdminSite`` resolves its class
through the app registry. The gate itself (which schema a save may write, which
organization a form may address) has nothing to do with the admin app, and it is
the part a reviewer must be able to test. It therefore lives here, importable
without ``django.contrib.admin``; ``admin.py`` keeps the registration.

``ContextProfileAdmin`` is defined here too, for the same reason: its
``save_model`` holds the lock-time re-check, and it can be instantiated against
an explicit ``AdminSite()`` instance without the admin app installed. Whether the
door is MOUNTED in a deployment is ``admin.py``'s question, and this tree's
destination answers it no -- see ``AGENTS.md``.
"""

from django import forms
from django.contrib.admin import ModelAdmin
from django.core.exceptions import PermissionDenied

from .launch_contracts import (
    ContextProfileWriteAdmissionError,
    ContextProfileSelectionError,
    collaborative_authoring_enabled,
    launch_schema_version,
    parse_launch_contract,
    require_profile_write_admission,
)
from .provisioning import context_profile_write_unit, require_default_transfer_admission
from tenancy.connection_manager import current_tenant_db_alias

from .models import ContextProfile


def _admit(stored, effective):
    require_profile_write_admission(
        stored_schema_version=launch_schema_version(stored.launch_requirements) if stored else None,
        effective_schema_version=launch_schema_version(effective),
        authoring_enabled=collaborative_authoring_enabled(),
    )


class ContextProfileAdminForm(forms.ModelForm):
    class Meta:
        model = ContextProfile
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Capture the server-loaded instance before ModelForm applies POST data.
        self._stored_organization_id = (
            self.instance.organization_id if not self.instance._state.adding else None
        )

    def clean(self):
        cleaned = super().clean()
        submitted_org = cleaned.get("organization")
        if (
            self._stored_organization_id is not None
            and submitted_org is not None
            and submitted_org.pk != self._stored_organization_id
        ):
            raise forms.ValidationError("context_profile_organization_change_forbidden")
        stored = None
        if not self.instance._state.adding:
            stored = (
                ContextProfile._base_manager.using(current_tenant_db_alias())
                .filter(
                    pk=self.instance.pk,
                    organization_id=self._stored_organization_id,
                )
                .first()
            )
        effective = cleaned.get("launch_requirements", self.instance.launch_requirements)
        try:
            _admit(stored, effective)
            if "launch_requirements" in cleaned:
                cleaned["launch_requirements"] = parse_launch_contract(effective).model_dump()
        except (ContextProfileWriteAdmissionError, ContextProfileSelectionError) as exc:
            raise forms.ValidationError(exc.reason_code) from exc
        return cleaned


class ContextProfileAdmin(ModelAdmin):
    form = ContextProfileAdminForm

    def save_model(self, request, obj, form, change):
        # Admin's trusted original instance supplies the scope, never POST's
        # selected organization. Moving a profile is a separate operation.
        organization_id = form._stored_organization_id if change else obj.organization_id
        if organization_id is None:
            raise PermissionDenied("context_profile_organization_change_forbidden")
        with context_profile_write_unit(organization_id=organization_id) as using:
            stored = None
            if change:
                stored = (
                    ContextProfile._base_manager.using(using)
                    .select_for_update()
                    .get(
                        pk=obj.pk,
                        organization_id=organization_id,
                    )
                )
                if obj.organization_id != stored.organization_id:
                    raise PermissionDenied("context_profile_organization_change_forbidden")
            try:
                _admit(stored, obj.launch_requirements)
                parse_launch_contract(obj.launch_requirements)
                if obj.is_default:
                    require_default_transfer_admission(
                        organization_id=obj.organization_id, using=using
                    )
            except (ContextProfileWriteAdmissionError, ContextProfileSelectionError) as exc:
                # A race after clean is an HTTP403, before the model's sibling
                # demotion/revision effects; never a partial successful form.
                raise PermissionDenied(exc.reason_code) from exc
            super().save_model(request, obj, form, change)

    list_display = [
        "name",
        "slug",
        "organization",
        "profile_type",
        "is_default",
        "is_active",
        "updated_at",
    ]
    list_filter = ["profile_type", "is_default", "is_active"]
    search_fields = ["name", "slug", "organization__slug"]
    readonly_fields = ["id", "created_at", "updated_at"]
    raw_id_fields = ["organization", "created_by", "updated_by"]

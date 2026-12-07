"""Opt-in organization-scoped queryset managers.

Ported from ``backend/tenancy/scoping.py``. When
``TENANT_SCOPED_MANAGERS_ENABLED`` is on, every model carrying an
``organization`` FK gets its ``objects`` manager REPLACED by one that filters to
the ambient organization and returns ``.none()`` when no organization is bound.
The pre-existing manager is kept as ``all_objects``.

Why this exists at all, given RLS: the database policy only applies when the
connection is bound and the connecting role is not the table owner. The manager
applies in-process, on every connection, with no role requirement -- so the two
are independent instruments with different blind spots rather than a redundant
pair. Neither is asked to cover the other's gap.

Two consequences that are intentional and are pinned by tests:

* ``Model.objects.all()`` is EMPTY with no tenant context, not "unfiltered". A
  caller that needs the unscoped manager asks for it explicitly via
  ``all_objects`` (or ``users.access_roles.unscoped``), which is a visible act.
* ``all_objects`` is created BEFORE the scoped manager, so Django's
  ``_default_manager`` / ``_base_manager`` resolve to the UNSCOPED manager.
  Reverse descriptors (``user.profile``, ``organization.members``) therefore
  keep working with no tenant bound. This is load-bearing: the middleware reads
  ``user.profile`` to resolve the organization, so a scoped base manager would
  make the first read of every request return a DoesNotExist.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.db import models

from tenancy.context import get_current_organization_id

logger = logging.getLogger(__name__)

_REGISTERED_ORG_SCOPED: set[str] = set()


class OrganizationScopedQuerySet(models.QuerySet):
    def for_current_organization(self):
        org_id = get_current_organization_id()
        if not org_id:
            return self.none()
        return self.filter(organization_id=org_id)


class OrganizationScopedManager(models.Manager):
    """Default manager that filters to the ambient organization when enabled."""

    def get_queryset(self):
        queryset = super().get_queryset()
        if not getattr(settings, "TENANT_SCOPED_MANAGERS_ENABLED", False):
            return queryset
        org_id = get_current_organization_id()
        if not org_id:
            logger.warning(
                "OrganizationScopedManager: no tenant context while "
                "TENANT_SCOPED_MANAGERS_ENABLED is true -- returning empty queryset"
            )
            return queryset.none()
        return queryset.filter(organization_id=org_id)

    def unscoped(self):
        return super().get_queryset()


def model_has_organization_fk(model: type[models.Model]) -> bool:
    for field in model._meta.local_fields:
        if field.name != "organization" or not isinstance(field, models.ForeignKey):
            continue
        related = field.related_model
        if related is not None and related._meta.label_lower == "users.organization":
            return True
    return False


def _expire_manager_cache(model: type[models.Model]) -> None:
    model._meta._expire_cache()


def _remove_manager_named(model: type[models.Model], manager_name: str) -> None:
    model._meta.local_managers = [
        manager for manager in model._meta.local_managers if manager.name != manager_name
    ]
    _expire_manager_cache(model)


def register_organization_scoped_managers() -> int:
    """Attach scoped ``objects`` and unscoped ``all_objects`` to org-bearing models.

    Idempotent: a model already registered is skipped, so calling this from
    ``AppConfig.ready`` and again from a test is safe.

    ``all_objects`` is contributed BEFORE the scoped manager so its creation
    counter is lower, which is what makes Django's ``_default_manager`` and
    ``_base_manager`` unscoped. See the module docstring.
    """

    from django.apps import apps

    registered = 0
    for model in apps.get_models():
        label = model._meta.label_lower
        if label in _REGISTERED_ORG_SCOPED:
            continue
        if model._meta.abstract or model._meta.proxy:
            continue
        if not model._meta.managed:
            continue
        if not model_has_organization_fk(model):
            continue

        existing_objects = model._meta.managers_map.get("objects")
        queryset_class = getattr(existing_objects, "_queryset_class", models.QuerySet)
        if queryset_class is models.QuerySet:
            # A model that declares no queryset class of its own gets
            # ``OrganizationScopedQuerySet``, which is where
            # ``for_current_organization()`` lives. Deriving from the plain
            # ``QuerySet`` instead would leave that helper unreachable on every
            # model in this build, i.e. dead.
            queryset_class = OrganizationScopedQuerySet
        _remove_manager_named(model, "objects")
        if not any(manager.name == "all_objects" for manager in model._meta.local_managers):
            models.Manager().contribute_to_class(model, "all_objects")
        scoped_manager_class = OrganizationScopedManager.from_queryset(queryset_class)
        scoped_manager_class().contribute_to_class(model, "objects")
        _expire_manager_cache(model)
        _REGISTERED_ORG_SCOPED.add(label)
        registered += 1

    if registered:
        logger.debug("Registered organization-scoped managers on %s models", registered)
    return registered

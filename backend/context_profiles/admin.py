"""Django admin registration for Context Profiles.

The gate itself -- which launch schema a save may write, which organization a
form may address, and the lock-time re-check -- lives in ``admin_gate.py`` so it
can be reviewed without ``django.contrib.admin`` installed. This module only
mounts it.

MOUNTED WHERE ``django.contrib.admin`` IS INSTALLED. The destination project
settings do not install it, so this module is dormant there and importing it
raises, by design, rather than registering a door nobody can reach. The
registered admin's form is bound in one place: ``ContextProfileAdminForm``, from
``admin_gate``.
"""

from django.contrib import admin

from .admin_gate import ContextProfileAdmin, ContextProfileAdminForm
from .models import ContextProfile

__all__ = ["ContextProfileAdmin", "ContextProfileAdminForm"]

admin.site.register(ContextProfile, ContextProfileAdmin)

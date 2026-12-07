"""Django settings for this app's isolated test run.

WHY A TEST SETTINGS MODULE AT ALL
---------------------------------
``binah.settings`` is the project's real configuration and it is not this app's
to edit. At extraction time it names sibling slices that are landing
concurrently and are not importable in this checkout, so ``django.setup()``
cannot complete against it. This module therefore imports the real settings and
replaces exactly one thing -- ``INSTALLED_APPS`` -- with this app's declared
dependency set, so the app can be proven on its own while the rest of the tree
converges.

Everything that decides the behaviour under test still comes from
``binah.settings``: ``DATABASES``, ``REST_FRAMEWORK``, ``TENANT_RLS_ENABLED``,
``TENANT_SCOPED_MANAGERS_ENABLED``, ``MIDDLEWARE`` and ``ROOT_URLCONF``. A
settings module that turned scoped managers or RLS off would prove the app works
in a configuration it never runs in.

``ROOT_URLCONF`` points at ``context_profiles.tests.urls``, which mounts this app
at the same absolute path the project URLconf does
(``/api/v1/context-profiles/``). The project URLconf itself is not used here
because, while sibling slices are landing, it imports URL modules whose apps are
not importable in this checkout -- another surface's import error would then
read as this app's failure. That module's docstring lists the lines it mirrors.

WHAT IS DELIBERATELY ABSENT, AND WHY THAT IS A GAP RATHER THAN A CHOICE
----------------------------------------------------------------------
``organization_knowledge`` is not installed here. Its ``ready()`` reaches
``command_center`` -> ``licensing`` -> ``tenancy.rls.TenantDatabaseUnitError``,
and this tree's ``tenancy`` publishes neither that name nor
``tenant_database_unit_if_unbound`` yet, so the app cannot be imported. The
consequence for this suite: ``apps.ready`` skips the Organization Knowledge lens
bind (there is no composed surface to bind to), and the adapter is exercised
against a declared stand-in boundary instead -- ``test_lens_adapter.py`` says so
where it does it. Installing it is the integration check to re-run once
``tenancy`` lands those helpers.
"""

from binah.settings import *  # noqa: F401,F403
from binah.settings import MIDDLEWARE, REST_FRAMEWORK  # noqa: F401

#: This app's declared dependency set, in the destination's order: Django's
#: own three, the API surface, the two tenant apps (``users`` owns the
#: ``Organization`` foreign keys, ``tenancy`` owns the scoped managers and the
#: RLS bind), and then this app.
INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.sessions",
    "rest_framework",
    "users",
    "tenancy",
    "context_profiles",
]

ROOT_URLCONF = "context_profiles.tests.urls"

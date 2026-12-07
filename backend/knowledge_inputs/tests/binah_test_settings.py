"""Settings used ONLY to run this app's own verification suite.

Deliberately inside ``knowledge_inputs/tests`` rather than at the repository root:
root configuration (``binah.settings``, ``manage.py``, ``binah.urls``) is owned by
the parent integration thread, and this module must not become a second product
settings file. It exists so this app can be proven without the rest of the tree.

WHY THE APP LIST IS THIS SHORT. ``organization_knowledge`` cannot be installed
while it is mid-extraction: its models import surfaces this build does not carry
yet (``licensing``, ``quotes``, ``analytics``), and its ``ready()`` imports
``command_center`` and ``tenancy.tiers``. This app imports only the *pure*
modules of that package -- ``registries``, ``operational_profiles``,
``brain_ontology`` -- which is precisely why the boundary was built this way. The
suite therefore proves everything this app owns, and states in
``test_ports.py`` what needs the parent's integration to prove end to end.

Run with, from the parent-owned ``backend`` directory:

    PYTHONPATH=. DJANGO_SETTINGS_MODULE=knowledge_inputs.tests.binah_test_settings \\
        django-admin test knowledge_inputs -v 2

The interpreter must carry this build's pinned Django (5.2.x): ``CheckConstraint``
gained ``condition=`` in 5.1, so an older Django fails to import the models.
"""

import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SECRET_KEY = "binah-test-only-not-a-secret"
DEBUG = False
ALLOWED_HOSTS = ["*"]

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "rest_framework",
    "core",
    "tenancy",
    "users",
    "knowledge_inputs",
]

# The order is the contract, exactly as ``users/tests/binah_test_settings`` states
# it: sessions before authentication (authentication reads the session),
# authentication before tenancy (tenancy reads request.user), CSRF before the view.
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "tenancy.middleware.TenantContextMiddleware",
]

ROOT_URLCONF = "knowledge_inputs.tests.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": []},
    }
]

DATABASE_URL = os.environ.get("BINAH_TEST_DB", "")

if DATABASE_URL:
    from urllib.parse import urlparse

    parsed = urlparse(DATABASE_URL)
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": parsed.path.lstrip("/"),
            "USER": parsed.username or "",
            "PASSWORD": parsed.password or "",
            "HOST": parsed.hostname or "",
            "PORT": str(parsed.port or ""),
            "TEST": {"NAME": f"test_{parsed.path.lstrip('/')}"},
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": os.path.join(BASE_DIR, ".binah-knowledge-inputs-test.sqlite3"),
            "TEST": {"NAME": ":memory:"},
        }
    }

AUTH_PASSWORD_VALIDATORS = []
# MD5 keeps the suite fast. A TEST setting: a deployment that inherited it would
# make every stored password trivially crackable.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_HTTPONLY = False
CSRF_TRUSTED_ORIGINS = ["http://testserver", "http://localhost"]

USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

TENANT_RLS_ENABLED = os.environ.get("BINAH_TEST_RLS", "0") == "1"
TENANT_SCOPED_MANAGERS_ENABLED = os.environ.get("BINAH_TEST_SCOPED", "1") == "1"

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
}

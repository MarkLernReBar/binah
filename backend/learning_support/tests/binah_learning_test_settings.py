"""Settings used ONLY to prove the learning-support and trainer slices.

Same pattern as ``users/tests/binah_test_settings.py``: this module lives inside a
leaf app's ``tests`` package, not at the repository root, because root settings,
``manage.py`` and the urlconf are owned by the parent integration thread. It
exists so ``learning_support`` and ``trainer`` can be proven WITHOUT the rest of
the tree — which is also the point of the extraction: the trainer's whole surface
is pair comparison, apply, recenter, review and audit, and none of it may depend
on an app this slice does not own.

Run from the parent-owned ``backend`` directory:

    DJANGO_SETTINGS_MODULE=learning_support.tests.binah_learning_test_settings \\
        django-admin test trainer learning_support learning_support.tests -v 2

WHY ``task_outbox`` MIGRATIONS ARE TURNED OFF HERE
--------------------------------------------------
Its chain still depends on ``users.0010_architecture_completion``, which this
tree does not have yet — that app is mid-extraction under another owner. The
trainer needs the app INSTALLED (its schedule registry imports the outbox
models) but not its schema history, so ``MIGRATION_MODULES`` builds that app's
tables from the models for this suite only. It is a test-settings workaround
for a cross-root dependency, not a statement about the app.

Database: SQLite in memory unless ``BINAH_TEST_DB`` names a PostgreSQL URL. The
row-level-security arms are not exercised here — they are ``tenancy``'s and
``users``' contract, and they skip on any non-Postgres vendor.

WHY ``TENANT_SCOPED_MANAGERS_ENABLED`` IS OFF HERE
--------------------------------------------------
The scoped manager returns ``.none()`` when no organization is bound, which is
correct for a request and useless for a test that deliberately constructs two
organizations in one process. Both suites assert cross-tenant isolation the way
the PRODUCT does it — explicit ``organization=`` predicates and org-scoped object
lookups returning 404 — so the manager is not the instrument under test here.
``users/tests/test_scoped_managers.py`` owns that instrument.
"""

import os

from cryptography.fernet import Fernet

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
    "context_profiles",
    # ``task_outbox`` builds django-celery-beat models at app-ready time, so the
    # beat app must be installed too.
    "django_celery_beat",
    "task_outbox",
    # The trainer's pre-screen scores with the WORKSPACE's own provider row, so
    # this app's tables are part of the trainer's contract now. Its RLS migration
    # is PostgreSQL-only and skips here.
    "binah_providers",
    "learning_support",
    "trainer",
]

# Order is the same contract ``binah.settings`` ships; sessions before
# authentication, authentication before tenancy, CSRF before the view.
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "tenancy.middleware.TenantContextMiddleware",
]

ROOT_URLCONF = "learning_support.tests.urls"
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
            "NAME": os.path.join(BASE_DIR, ".binah-learning-test.sqlite3"),
            "TEST": {"NAME": ":memory:"},
        }
    }

# Provider credentials are encrypted at rest; a test process needs a key to store
# one. Ephemeral, so a run never leaves a readable secret behind.
BINAH_PROVIDERS = {"secret_key": Fernet.generate_key().decode("ascii")}

AUTH_PASSWORD_VALIDATORS = []
# MD5 keeps the suite fast. TEST setting only; it must never reach a deployment.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_HTTPONLY = False
CSRF_TRUSTED_ORIGINS = ["http://testserver", "http://localhost"]

# See the module docstring: task_outbox's migration chain points at a users
# migration this tree does not have yet.
MIGRATION_MODULES = {"task_outbox": None}

# ``models.E034`` is the SQLite 30-character index-name rule. The product runs on
# PostgreSQL (63 characters), where these names are legal and already shipped;
# silencing it here keeps the SQLite convenience database usable without
# renaming another root's indexes.
SILENCED_SYSTEM_CHECKS = ["models.E034"]

USE_TZ = True
TIME_ZONE = "UTC"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

TENANT_RLS_ENABLED = os.environ.get("BINAH_TEST_RLS", "0") == "1"
# See the module docstring: isolation is asserted through product predicates.
TENANT_SCOPED_MANAGERS_ENABLED = os.environ.get("BINAH_TEST_SCOPED", "0") == "1"
TENANT_DB_ROUTING_ENABLED = False

# Read by ``task_outbox.schedule_registry.family_admitted_for_current_profile``.
# ``binah/settings.py`` does not define it yet, so a trainer family read would
# raise AttributeError there -- reported to the parent as an integration item.
IS_LEARNING_CELERY_PROFILE = os.environ.get("IS_LEARNING_CELERY_PROFILE", "0") == "1"

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
}

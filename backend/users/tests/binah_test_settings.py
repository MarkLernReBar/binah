"""Settings used ONLY to run this app's own verification suite.

Deliberately inside ``users/tests`` rather than at the repository root: root
configuration (settings, ``manage.py``, urlconf) is owned by the parent
integration thread, and this module must not become a second product settings
file. It exists so ``users`` and ``tenancy`` can be proven without the rest of
the tree, which is also why it pins the middleware ORDER explicitly -- the
order is part of the contract this app ships.

Run with, from the parent-owned ``backend`` directory:

    DJANGO_SETTINGS_MODULE=users.tests.binah_test_settings \\
        django-admin test users tenancy -v 2

Database selection: set ``BINAH_TEST_DB`` to a PostgreSQL URL to run the RLS
arms (they skip on any other vendor); otherwise an in-memory SQLite database is
used for the identity and permission arms.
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
]

# THE MIDDLEWARE ORDER IS THE CONTRACT, not a convenience list:
#   * sessions before authentication (AuthenticationMiddleware reads the session);
#   * authentication before tenancy (it reads request.user);
#   * tenancy before user activity (that reads request.organization);
#   * CSRF before the view so token checks happen on the request.
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "tenancy.middleware.TenantContextMiddleware",
    "users.middleware.UserActivityMiddleware",
]

ROOT_URLCONF = "users.tests.urls"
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
            "NAME": os.path.join(BASE_DIR, ".binah-test.sqlite3"),
            "TEST": {"NAME": ":memory:"},
        }
    }

AUTH_PASSWORD_VALIDATORS = []
# MD5 keeps the suite fast. It is a TEST setting and must never reach a
# deployment: a production settings module that inherited this would make every
# stored password trivially crackable.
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

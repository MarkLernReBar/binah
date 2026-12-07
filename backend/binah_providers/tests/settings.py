"""Settings for this app's own tests only.

The product's settings module is owned by whoever assembles the application; it
is not this app's to create. This module exists so the provider layer can be
tested on its own — no tenancy, no consumers, no network — with a database, the
app installed, and registration switched off so each test binds what it means to
test.
"""

from __future__ import annotations

import base64

#: A fixed, non-secret Fernet key: 32 zero bytes, url-safe base64. Test data only.
TEST_SECRET_KEY = base64.urlsafe_b64encode(b"0" * 32).decode("ascii")

SECRET_KEY = "binah-providers-tests-not-a-secret"
DEBUG = False
ALLOWED_HOSTS = ["*"]
USE_TZ = True
TIME_ZONE = "UTC"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "binah_providers",
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
        "TEST": {"NAME": ":memory:"},
    }
}

TEMPLATES: list[dict] = []
MIDDLEWARE: list[str] = []
ROOT_URLCONF = "binah_providers.tests.urls"

BINAH_PROVIDERS = {
    "secret_key": TEST_SECRET_KEY,
    "autoregister": False,
    "pages_enabled": True,
    "fetch_timeout_seconds": 5,
    "dreaming": {
        "enabled": True,
        "window_weeks": 8,
        "over_threshold_pct": 10,
    },
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"null": {"class": "logging.NullHandler"}},
    "root": {"handlers": ["null"], "level": "WARNING"},
}

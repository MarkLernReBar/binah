"""Compatibility settings for running this suite against an explicit test PostgreSQL URL."""
import os
from urllib.parse import unquote, urlparse

_url = os.environ.get("BINAH_TEST_DB")
if _url:
    _db = urlparse(_url)
    if _db.scheme not in {"postgres", "postgresql"} or not _db.path.strip("/"):
        raise ValueError("BINAH_TEST_DB must name a PostgreSQL test database")
    os.environ.setdefault("DJANGO_SECRET_KEY", "binah-assistant-test")
    os.environ.setdefault("BINAH_DB_PASSWORD", unquote(_db.password or ""))

from binah.test_settings import *  # noqa: E402,F403

if _url:
    DATABASES = {"default": {**DATABASES["default"],  # noqa: F405
        "NAME": unquote(_db.path.lstrip("/")),
        "USER": unquote(_db.username or ""),
        "PASSWORD": unquote(_db.password or ""),
        "HOST": _db.hostname or "",
        "PORT": str(_db.port or ""),
        "TEST": {"NAME": os.getenv("BINAH_TEST_DB_NAME", "test_" + _db.path.lstrip("/") + "_assistant")},
    }}

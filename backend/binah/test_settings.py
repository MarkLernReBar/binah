"""Run the distribution's tests with the product apps, middleware, policies and PostgreSQL."""
from cryptography.fernet import Fernet

from .settings import *  # noqa: F403

# A work factor appropriate for ephemeral accounts keeps the actual login path exercised.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
BINAH_PROVIDERS = {"secret_key": Fernet.generate_key().decode("ascii")}

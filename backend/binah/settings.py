"""Binah uses a single PostgreSQL database with organization-level row security."""
import os

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
DEBUG = False
ALLOWED_HOSTS = os.getenv("BINAH_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]").split(",")
CSRF_TRUSTED_ORIGINS = [
    origin for origin in os.getenv("BINAH_TRUSTED_ORIGINS", "").split(",") if origin
]
ROOT_URLCONF = "binah.urls"
WSGI_APPLICATION = "binah.wsgi.application"
INSTALLED_APPS = [
    "django.contrib.contenttypes", "django.contrib.auth", "django.contrib.sessions",
    "binah", "rest_framework", "django_celery_beat", "users", "tenancy", "task_outbox", "licensing", "command_center",
    "organization_knowledge", "connected_sources", "binah_providers", "context_profiles",
    "knowledge_assistant", "knowledge_inputs", "learning_support", "trainer",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "tenancy.middleware.TenantContextMiddleware",
]
DATABASES = {"default": {
    "ENGINE": "django.db.backends.postgresql",
    "NAME": os.getenv("POSTGRES_DB", "binah"),
    "USER": os.getenv("BINAH_DB_USER", "binah_app"),
    "PASSWORD": os.environ["BINAH_DB_PASSWORD"],
    "HOST": os.getenv("POSTGRES_HOST", "localhost"),
    "PORT": os.getenv("POSTGRES_PORT", "5432"),
    "CONN_MAX_AGE": 60,
}}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = "UTC"
TENANT_RLS_ENABLED = True
TENANT_SCOPED_MANAGERS_ENABLED = True
TENANT_DB_ROUTING_ENABLED = False
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = os.getenv("BINAH_HTTPS", "0") == "1"
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
}
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
IS_LEARNING_CELERY_PROFILE = False
CELERY_TIMEZONE = "UTC"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
JEV_DECISIONS_API_KEY = os.getenv("JEV_DECISIONS_API_KEY", "")

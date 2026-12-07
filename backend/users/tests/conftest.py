"""Identity contract tests include their own authenticated bind and rollback probes."""
import pytest


@pytest.fixture(autouse=True)
def identity_routes(settings):
    settings.ROOT_URLCONF = "users.tests.urls"

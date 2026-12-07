"""Keep module-local recording ports from replacing the product registrations."""
from unittest.mock import patch

import pytest

from knowledge_inputs import ports


@pytest.fixture(autouse=True)
def restore_store_registrations():
    with (
        patch.dict(ports._INTAKE_DELIVERY),
        patch.dict(ports._OUTPUT_READERS),
        patch.dict(ports._OUTCOME_OBSERVERS),
    ):
        yield

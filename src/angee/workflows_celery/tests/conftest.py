"""Load the real workflow and Celery testing owners."""

import pytest

from angee.workflows_celery import delivery

pytest_plugins = [
    "angee.provenance.testing.fixtures",
    "angee.workflows.testing.fixtures",
    "angee.workflows.testing.steps",
    "angee.workflows_celery.testing.fixtures",
]


@pytest.fixture(autouse=True)
def clear_version_workloads():
    """Version keys and registered step classes can be reused after rollback."""
    yield
    delivery._versions.clear()

"""Load the real workflow and Celery testing owners."""

from angee.workflows_celery.testing.fixtures import capture_tasks as capture_tasks
from angee.workflows_celery.testing.fixtures import execution as execution

pytest_plugins = [
    "angee.provenance.testing.fixtures",
    "angee.workflows.testing.fixtures",
    "angee.workflows.testing.steps",
]

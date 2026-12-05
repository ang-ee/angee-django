"""Load the support plugins for this addon test host."""

import pytest

pytest_plugins = [
    "angee.provenance.testing.fixtures",
    "angee.workflows.testing.fixtures",
    "angee.workflows.testing.steps",
    "angee.workflows.testing.review",
    "angee.workflows.testing.triggers",
]


@pytest.fixture(autouse=True)
def _workflow_scheduler(workflow_scheduler):
    """Select fake delivery even in tests that do not need an execution actor."""

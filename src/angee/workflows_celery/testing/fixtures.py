"""Fixtures for tests that exercise actual workflow Celery sends."""

from typing import Any

import pytest

from angee.jobs.testing import capture_tasks as capture_tasks
from angee.workflows_celery.autoconfig import DEFAULT_WORKFLOW_SCHEDULER


@pytest.fixture
def celery_execution(settings, execution_actor: Any, capture_tasks: list[tuple[str, dict[str, Any]]]):
    """Select the Celery scheduler and provide its committed sends."""
    settings.ANGEE_WORKFLOW_SCHEDULER = DEFAULT_WORKFLOW_SCHEDULER
    return execution_actor, capture_tasks

"""Fixtures for tests that exercise actual workflow Celery sends."""

from typing import Any

import pytest

from angee.jobs.testing import capture_tasks as capture_tasks
from angee.workflows_celery.autoconfig import DEFAULT_WORKFLOW_SCHEDULER


@pytest.fixture
def celery_scheduler(settings) -> None:
    """Select the deployed Celery scheduler for the current test."""
    settings.ANGEE_WORKFLOW_SCHEDULER = DEFAULT_WORKFLOW_SCHEDULER


@pytest.fixture
def celery_execution(celery_scheduler: None, execution_actor: Any, capture_tasks: list[tuple[str, dict[str, Any]]]):
    """Provide an execution actor and capture the Celery scheduler's committed sends."""
    return execution_actor, capture_tasks

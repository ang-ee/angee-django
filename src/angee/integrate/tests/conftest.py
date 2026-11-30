"""Fixtures for GraphQL and OAuth boundary behavior."""

import pytest

from angee.jobs.testing import capture_tasks as capture_tasks


@pytest.fixture(autouse=True)
def local_oauth_state(settings):
    """OAuth state stays in the standalone host's process-local test cache."""
    settings.ANGEE_INTEGRATE_ALLOW_LOCAL_OAUTH_STATE_CACHE = True

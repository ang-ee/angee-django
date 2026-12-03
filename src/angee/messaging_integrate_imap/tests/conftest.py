"""Fixtures for the IMAP host: a mailbox connected through an account starts integrate's OAuth flow."""

import pytest


@pytest.fixture(autouse=True)
def local_oauth_state(settings):
    """OAuth state stays in the standalone host's process-local test cache."""
    settings.ANGEE_INTEGRATE_ALLOW_LOCAL_OAUTH_STATE_CACHE = True

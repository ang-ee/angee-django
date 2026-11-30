"""Fixtures for IAM's actor and legacy email boundaries."""

import pytest

from angee.base.testing.packages import addon_fixture_resources as addon_fixture_resources
from angee.iam.testing.fixtures import iam_admin as iam_admin
from angee.iam.testing.fixtures import legacy_person_emails as legacy_person_emails
from angee.iam.testing.fixtures import person_events as person_events


@pytest.fixture(autouse=True)
def local_oauth_state(settings):
    """Run explicit account flows against the test process's cache."""
    settings.ANGEE_INTEGRATE_ALLOW_LOCAL_OAUTH_STATE_CACHE = True

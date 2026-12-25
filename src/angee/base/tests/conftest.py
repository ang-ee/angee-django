"""Fixtures shared by base's own tests."""

from typing import Any

import pytest


@pytest.fixture
def users(django_user_model: Any) -> Any:
    """Django's own user manager: base tests need plain users, not IAM's."""

    return django_user_model.objects

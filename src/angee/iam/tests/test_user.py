"""Spec: openspec iam-users (brick iam-02-user-minimal)."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model

User = apps.get_model("iam", "User")

pytestmark = pytest.mark.django_db


def test_iam_user_is_the_site_user_model() -> None:
    assert get_user_model() is User

"""Spec: openspec iam-groups (brick iam-01-group-crud)."""

from __future__ import annotations

import pytest
from django.apps import apps
from rebac import system_context

Group = apps.get_model("iam", "Group")


@pytest.mark.django_db
def test_public_id_has_prefix_and_finds_the_same_group() -> None:
    with system_context(reason="test"):
        group = Group.objects.create(name="Finance")
        found = Group.objects.get(sqid=group.sqid)

    assert group.sqid.startswith("igr_")
    assert found == group

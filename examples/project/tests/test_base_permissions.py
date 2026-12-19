"""Subject ids at the API boundary, and what an addon's permissions.zed declares."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_subjects_cross_the_api_under_public_ids(project: Path) -> None:
    from django.apps import apps
    from django.contrib.auth import get_user_model
    from rebac import sudo, to_subject_ref

    from angee.base.rebac import canonical_subject_ref, public_subject_ref

    user = get_user_model().objects.create_user("uma")
    with sudo(reason="test setup: seed a group"):
        group = apps.get_model("iam", "Group").objects.create(name="Reviewers")

    assert str(public_subject_ref(to_subject_ref(user))) == f"auth/user:{user.public_id}"
    assert canonical_subject_ref(f"auth/user:{user.public_id}") == to_subject_ref(user)
    assert str(canonical_subject_ref(f"auth/group:{group.public_id}#member")) == f"auth/group:{group.pk}#member"
    assert canonical_subject_ref(f"auth/user:{user.pk}") == to_subject_ref(user)
    # A role has no table, so its id is already the public one.
    assert str(canonical_subject_ref("angee/role:admin")) == "angee/role:admin"
    with pytest.raises(ValueError):
        canonical_subject_ref("auth/user:not-an-id")


def test_an_addon_reads_and_seals_its_own_declaration(project: Path) -> None:
    from django.apps import apps

    from angee.base.checks import check_sealed_permissions
    from angee.base.rebac import declared_rebac_definition

    definition = declared_rebac_definition(apps.get_model("notes", "Note"))
    assert {"read", "write", "delete", "share"} <= {permission.name for permission in definition.permissions}

    assert check_sealed_permissions("notes", {"notes/note": ("share",)}, "notes.E001", "hint") == []
    undeclared = check_sealed_permissions("notes", {"notes/note": ("publish",)}, "notes.E001", "hint")
    assert [error.id for error in undeclared] == ["notes.E001"]

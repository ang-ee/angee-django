"""Sharing: an owner shares a note with a group, and its members can read it."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_owner_shares_a_note_with_a_group(project: Path) -> None:
    from django.apps import apps
    from django.contrib.auth import get_user_model
    from rebac import PermissionDenied, sudo

    Group = apps.get_model("iam", "Group")
    Note = apps.get_model("notes", "Note")
    users = get_user_model().objects
    owner, member, outsider = (users.create_user(name) for name in ("eve", "sam", "ned"))
    with sudo(reason="test setup: seed the editors group"):
        editors = Group.objects.create(name="Editors")
        editors.add_member(member)
    note = Note.objects.with_actor(owner).create(title="Plan")
    assert list(Note.objects.with_actor(member)) == []

    note.share_with(editors, "reader")

    shared = Note.objects.with_actor(member).get()
    assert shared == note
    assert list(Note.objects.with_actor(outsider)) == []

    # A reader can read, but not change the note or share it further.
    shared.title = "Hijacked"
    with pytest.raises(PermissionDenied):
        shared.save()
    with pytest.raises(PermissionDenied):
        shared.share_with(outsider, "reader")
    with pytest.raises(ValueError):
        note.share_with(outsider, "owner")

    note.unshare_with(editors, "reader")
    assert list(Note.objects.with_actor(member)) == []

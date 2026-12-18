"""Trash: a record leaves default lists, keeps its stamps, and can be restored."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_owner_trashes_and_restores_a_note(project: Path) -> None:
    from django.apps import apps
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError
    from rebac import PermissionDenied

    Note = apps.get_model("notes", "Note")
    users = get_user_model().objects
    owner, reader = users.create_user("tia"), users.create_user("rob")
    notes = Note.objects.with_actor(owner)
    note = notes.create(title="Old plan")
    note.share_with(reader, "reader")

    # A reader may not trash; the owner may, once.
    with pytest.raises(PermissionDenied):
        Note.objects.with_actor(reader).get().trash()
    note.trash(reason="superseded")
    with pytest.raises(ValidationError):
        note.trash()

    assert list(notes) == []
    trashed = Note.objects.trashed().with_actor(owner).get()
    assert (trashed.trashed_by, trashed.trash_reason) == (owner, "superseded")
    assert trashed.trashed_at is not None
    assert list(Note.objects.including_trashed().with_actor(owner)) == [note]

    trashed.restore()

    restored = notes.get()
    assert (restored.is_trashed, restored.trashed_at, restored.trashed_by, restored.trash_reason) == (
        False, None, None, "",
    )
    restored.delete()  # the test database is shared by the whole run

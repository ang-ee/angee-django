"""Optimistic revision: a save from a stale copy is refused and writes nothing."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_a_stale_copy_cannot_overwrite_a_newer_save(project: Path) -> None:
    from django.apps import apps
    from django.contrib.auth import get_user_model

    from angee.base.exceptions import StaleRevisionError

    Note = apps.get_model("notes", "Note")
    notes = Note.objects.with_actor(get_user_model().objects.create_user("ivy"))
    mine = notes.create(title="Draft")
    theirs = notes.get(pk=mine.pk)
    assert mine.revision == 1

    mine.title = "Mine"
    mine.save()
    assert mine.revision == 2

    theirs.title = "Theirs"
    with pytest.raises(StaleRevisionError) as refusal:
        theirs.save()
    assert (refusal.value.expected, refusal.value.current) == (1, 2)
    assert (theirs.revision, notes.get().title) == (1, "Mine")

    # A caller holding the revision the client last saw states it explicitly.
    theirs.save(update_fields=["title"], expected_revision=2)
    stored = notes.get()
    assert (stored.title, stored.revision) == ("Theirs", 3)
    with pytest.raises(StaleRevisionError):
        stored.require_revision(2)
    stored.delete()  # the test database is shared by the whole run

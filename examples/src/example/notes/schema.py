"""Strawberry-Django schema contributions for notes."""

from __future__ import annotations

import strawberry_django
from django.apps import apps
from strawberry import auto

from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.node import AngeeNode

Note = apps.get_model("notes", "Note")


@strawberry_django.type(Note)
class NoteType(AngeeNode):
    """GraphQL projection of a note."""

    title: auto
    body: auto
    status: auto
    tags: auto
    is_starred: auto
    reminder_at: auto
    created_at: auto
    updated_at: auto
    word_count: auto


_NOTE_RESOURCE = hasura_model_resource(
    NoteType,
    model=Note,
    name="notes",
    filterable=["id", "title", "status", "updated_at"],
    sortable=["title", "status", "updated_at", "created_at", "word_count"],
    aggregatable=["id", "word_count"],
    writable=["title", "body", "status", "tags", "is_starred", "reminder_at"],
)


_NOTE_SCHEMA_BUCKET = {
    "query": [_NOTE_RESOURCE.query],
    "mutation": [_NOTE_RESOURCE.mutation],
    "types": [NoteType, *_NOTE_RESOURCE.types],
}

schemas = {
    "public": _NOTE_SCHEMA_BUCKET,
    "console": _NOTE_SCHEMA_BUCKET,
}

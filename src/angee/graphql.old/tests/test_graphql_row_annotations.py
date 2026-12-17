"""`row_annotations`: an optimized row keeps its annotation; a payload row reads it once."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.db import connection
from django.db.models import Value
from django.test.utils import CaptureQueriesContext
from rebac import system_context

from angee.graphql.data.hasura import row_annotations

Tag = apps.get_model("tags", "Tag")

pytestmark = pytest.mark.django_db


def test_an_annotated_row_keeps_its_values_and_a_payload_row_reads_the_missing_ones_at_once() -> None:
    with system_context(reason="test.row_annotations.seed"):
        tag = Tag.objects.create(name="Urgent", color="")
    annotations = {"_seen": Value(1), "_also": Value(2)}

    # What the optimizer annotated on a read is used as is, with no query.
    tag._seen, tag._also = 5, 6
    with CaptureQueriesContext(connection) as queries:
        assert row_annotations(tag, annotations, Tag.system_queryset()) == {"_seen": 5, "_also": 6}
    assert not queries

    # A mutation payload carries no annotations: the missing ones are read for that row.
    del tag._also
    assert row_annotations(tag, annotations, Tag.system_queryset()) == {"_seen": 5, "_also": 2}
    payload = Tag.system_queryset().get(pk=tag.pk)
    assert row_annotations(payload, annotations, Tag.system_queryset()) == {"_seen": 1, "_also": 2}


def test_annotation_factories_run_only_for_missing_values() -> None:
    with system_context(reason="test.row_annotations.factories"):
        tag = Tag.objects.create(name="Lazy annotation", color="")
    calls = []

    def build():
        calls.append("built")
        return Value(7)

    tag._answer = 3
    with CaptureQueriesContext(connection) as queries:
        assert row_annotations(tag, {"_answer": build}, Tag.system_queryset()) == {"_answer": 3}
    assert not queries and not calls
    del tag._answer
    assert row_annotations(tag, {"_answer": build}, Tag.system_queryset()) == {"_answer": 7}
    assert calls == ["built"]

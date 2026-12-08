"""Message-scoped Part navigation shares MIME reading order and joined reads."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.apps import apps
from django.db import connection
from django.db.models import F, Prefetch
from django.test.utils import CaptureQueriesContext
from rebac import system_context

from angee.base.signals import mute_changes
from angee.messaging.testing.fixtures import attachment_drive as _storage_drive
from angee.messaging.testing.fixtures import part_tree as part_tree

File = apps.get_model("storage", "File")
Message = apps.get_model("messaging", "Message")
Thread = apps.get_model("messaging", "Thread")
Part = apps.get_model("messaging", "Part")
Fragment = apps.get_model("messaging", "Fragment")


@pytest.mark.parametrize("prefetched", [False, True])
def test_part_navigation_and_mime_predicates(part_tree: tuple[Message, dict[str, Part]], prefetched: bool) -> None:
    """Navigation returns rows; MIME and text selection remain caller predicates."""

    message, parts = part_tree
    if prefetched:
        with system_context(reason="fixtures.load"):
            message = Message._base_manager.prefetch_related(
                Prefetch("parts", queryset=Part._base_manager.select_related("fragment").order_by("-pk"))
            ).get(pk=message.pk)
    expected = [parts[name] for name in parts]
    with CaptureQueriesContext(connection) as queries:
        assert Part.objects.reading_order_for_message(message) == expected
        assert Part.objects.children_for_message(message, None) == [parts["mixed"], parts["delivery"]]
        assert Part.objects.children_for_message(message, parts["alternative"].pk) == [
            parts["plain"],
            parts["related"],
            parts["forwarded"],
        ]
        ancestors = Part.objects.ancestors_for_message(message, parts["html"].pk)
        assert ancestors == [parts["related"], parts["alternative"], parts["mixed"]]
        assert ancestors[0].pk == parts["html"].parent_part_id
        assert any(part.type == "multipart/alternative" for part in ancestors)
        assert Part.objects.ancestors_for_message(message, parts["mixed"].pk) == []
        descendants = Part.objects.descendants_for_message(message, parts["alternative"].pk)
        assert descendants == [
            parts["plain"],
            parts["related"],
            parts["html"],
            parts["image"],
            parts["forwarded"],
            parts["forwarded_plain"],
        ]
        assert any(part.type == "text/plain" and part.fragment.text.strip() for part in descendants)
        assert not any(
            part.type == "text/plain" and part.fragment.text.strip()
            for part in Part.objects.descendants_for_message(message, parts["related"].pk)
        )
        assert Part.objects.children_for_message(message, parts["plain"].pk) == []
        assert Part.objects.descendants_for_message(message, parts["plain"].pk) == []
    assert len(queries) == (0 if prefetched else 9)


def test_part_boundaries_are_included_and_prune_only_their_direction(
    part_tree: tuple[Message, dict[str, Part]],
) -> None:
    """A caller can isolate forwarded content without encoding MIME policy in Part."""

    message, parts = part_tree

    def boundary(part: Part) -> bool:
        return part.type == "message/rfc822"

    assert Part.objects.ancestors_for_message(message, parts["forwarded_plain"].pk, stop_at=boundary) == [
        parts["forwarded"]
    ]
    assert Part.objects.ancestors_for_message(message, parts["forwarded_plain"].pk) == [
        parts["forwarded"],
        parts["alternative"],
        parts["mixed"],
    ]
    assert Part.objects.descendants_for_message(message, parts["alternative"].pk, stop_at=boundary) == [
        parts["plain"],
        parts["related"],
        parts["html"],
        parts["image"],
        parts["forwarded"],
    ]
    assert Part.objects.descendants_for_message(message, parts["forwarded"].pk, stop_at=boundary) == [
        parts["forwarded_plain"]
    ]
    assert Part.objects.ancestors_for_message(message, parts["html"].pk, stop_at=lambda part: True) == [
        parts["related"]
    ]
    assert Part.objects.descendants_for_message(message, parts["alternative"].pk, stop_at=lambda part: True) == [
        parts["plain"],
        parts["related"],
        parts["forwarded"],
    ]


def test_part_queries_never_follow_cross_message_parent_edges(
    part_tree: tuple[Message, dict[str, Part]],
) -> None:
    """Malformed foreign parents cannot admit rows from another message."""

    message, parts = part_tree
    with system_context(reason="fixtures.load"), mute_changes():
        other = Message.objects.create(platform="email", thread=Thread.objects.create())
        foreign = Part.objects.create(message=other, parent_part=parts["plain"], type="text/plain")
        Part.objects.filter(pk=parts["mixed"].pk).update(parent_part_id=foreign.pk)
    assert Part.objects.ancestors_for_message(message, parts["plain"].pk) == [parts["alternative"], parts["mixed"]]
    assert Part.objects.children_for_message(message, parts["plain"].pk) == []
    assert Part.objects.descendants_for_message(message, parts["plain"].pk) == []
    for part_id in (foreign.pk, max(foreign.pk, *(part.pk for part in parts.values())) + 1):
        assert Part.objects.children_for_message(message, part_id) == []
        assert Part.objects.ancestors_for_message(message, part_id) == []
        assert Part.objects.descendants_for_message(message, part_id) == []
    ordered = Part.objects.reading_order_for_message(message)
    assert ordered[:2] == [parts["delivery"], parts["header"]]
    assert {part.pk for part in ordered} == {part.pk for part in parts.values()}
    assert len(ordered) == len(parts)


@pytest.mark.parametrize("prefetched", [False, True])
def test_part_ties_cycles_and_orphan_components_have_deterministic_order(db: None, prefetched: bool) -> None:
    """Sibling primary keys break ties, and rootless cycles remain finite and visible."""

    del db
    with system_context(reason="fixtures.load"), mute_changes():
        message = Message.objects.create(thread=Thread.objects.create(), platform="email")
        root = Part.objects.create(message=message, position=9)
        left = Part.objects.create(message=message, parent_part=root, position=0)
        right = Part.objects.create(message=message, parent_part=root, position=0)
        first = Part.objects.create(message=message, position=0)
        second = Part.objects.create(message=message, parent_part=first, position=0)
        Part.objects.filter(pk=first.pk).update(parent_part_id=second.pk)
        first.parent_part_id = second.pk
        alone = Part.objects.create(message=message, position=0)
        Part.objects.filter(pk=alone.pk).update(parent_part_id=alone.pk)
        alone.parent_part_id = alone.pk
        if prefetched:
            message = Message._base_manager.prefetch_related(
                Prefetch("parts", queryset=Part._base_manager.order_by("-pk"))
            ).get(pk=message.pk)
    assert Part.objects.reading_order_for_message(message) == [
        root,
        left,
        right,
        second,
        first,
        alone,
    ]
    assert Part.objects.children_for_message(message, root.pk) == [left, right]
    assert Part.objects.ancestors_for_message(message, first.pk) == [second]
    assert Part.objects.descendants_for_message(message, first.pk) == [second]
    assert Part.objects.ancestors_for_message(message, alone.pk) == []
    assert Part.objects.descendants_for_message(message, alone.pk) == []


@pytest.mark.parametrize("prefetched", [False, True])
def test_loaded_tree_answers_each_parent_inside_the_message_without_a_statement(
    part_tree: tuple[Message, dict[str, Part]], prefetched: bool
) -> None:
    """A loaded tree links each part to its parent row; a foreign parent stays unlinked."""

    message, parts = part_tree
    with system_context(reason="fixtures.load"), mute_changes():
        other = Message.objects.create(platform="email", thread=Thread.objects.create())
        foreign = Part.objects.create(message=other, type="text/plain")
        Part.objects.filter(pk=parts["delivery"].pk).update(parent_part_id=foreign.pk)
        if prefetched:
            message = Message._base_manager.prefetch_related(
                Prefetch("parts", queryset=Part._base_manager.select_related("fragment"))
            ).get(pk=message.pk)
    ordered = Part.objects.reading_order_for_message(message)
    by_id = {part.pk: part for part in ordered}
    parent_field = Part._meta.get_field("parent_part")
    with CaptureQueriesContext(connection) as queries:
        for part in ordered:
            if part.parent_part_id in by_id:
                assert part.parent_part is by_id[part.parent_part_id]
    assert len(queries) == 0
    assert by_id[parts["header"].pk].parent_part is by_id[parts["delivery"].pk]
    assert not parent_field.is_cached(by_id[parts["delivery"].pk])


def test_empty_message_and_missing_parent_in_native_prefetch(db: None) -> None:
    """Empty forests and incomplete native prefetches do not invent ancestors."""

    del db
    with system_context(reason="fixtures.load"), mute_changes():
        message = Message.objects.create(thread=Thread.objects.create(), platform="email")
        assert Part.objects.reading_order_for_message(message) == []
        assert Part.objects.children_for_message(message, None) == []
        assert Part.objects.ancestors_for_message(message, 1) == []
        assert Part.objects.descendants_for_message(message, 1) == []
        parent_part = Part.objects.create(message=message)
        orphan = Part.objects.create(message=message, parent_part=parent_part)
        leaf = Part.objects.create(message=message, parent_part=orphan)
        message = Message._base_manager.prefetch_related(
            Prefetch("parts", queryset=Part._base_manager.exclude(pk=parent_part.pk))
        ).get(pk=message.pk)
    with CaptureQueriesContext(connection) as queries:
        assert Part.objects.reading_order_for_message(message) == [orphan, leaf]
        assert Part.objects.ancestors_for_message(message, leaf.pk) == [orphan]
        assert Part.objects.descendants_for_message(message, orphan.pk) == [leaf]
        assert Part.objects.children_for_message(message, parent_part.pk) == []
    assert len(queries) == 0


def test_part_database_load_eagerly_fetches_content_without_creating_a_cache(
    part_tree: tuple[Message, dict[str, Part]], tmp_path: Path
) -> None:
    """Fragments and file MIME rows use the same one query as the tree load."""

    message, parts = part_tree
    with system_context(reason="fixtures.load"), mute_changes():
        _storage_drive(tmp_path, owner=None)
        file, _created = File.objects.ingest_bytes(b"Attached text", filename="note.txt")
        file = file.occurrence(message.parent)
        Part.objects.filter(pk=parts["attachment"].pk).update(file_id=file.pk)
    with CaptureQueriesContext(connection) as queries:
        ordered = Part.objects.reading_order_for_message(message)
        for part in ordered:
            if part.fragment_id is not None:
                assert isinstance(part.fragment.text, str)
            if part.file_id is not None:
                assert part.file.filename == "note.txt"
                assert part.file.mime_type.mime_type == "text/plain"
    assert len(queries) == 1
    assert "parts" not in getattr(message, "_prefetched_objects_cache", {})


@pytest.mark.parametrize(
    "cache_state",
    ["complete", "deferred_parent", "uncached_fragment"],
)
def test_prefetched_tree_reloads_incomplete_fields_and_content(
    part_tree: tuple[Message, dict[str, Part]],
    tmp_path: Path,
    cache_state: str,
) -> None:
    """Only complete rows and content caches can bypass the joined read."""

    message, parts = part_tree
    with system_context(reason="fixtures.load"), mute_changes():
        _storage_drive(tmp_path, owner=None)
        file, _created = File.objects.ingest_bytes(b"Attached text", filename="note.txt")
        file = file.occurrence(message.parent)
        Part.objects.filter(pk=parts["attachment"].pk).update(file_id=file.pk)
        queryset = Part._base_manager.select_related("fragment", "file", "file__mime_type")
        if cache_state == "deferred_parent":
            queryset = queryset.defer("parent_part_id")
        message = Message._base_manager.prefetch_related(Prefetch("parts", queryset=queryset)).get(pk=message.pk)
    cached = {part.pk: part for part in message.parts.all()}
    plain = cached[parts["plain"].pk]
    attachment = cached[parts["attachment"].pk]
    if cache_state == "uncached_fragment":
        del plain._state.fields_cache["fragment"]
    with CaptureQueriesContext(connection) as queries:
        ordered = Part.objects.reading_order_for_message(message)
        assert ordered == list(parts.values())
        loaded = {part.pk: part for part in ordered}
        assert loaded[plain.pk].fragment.text == "Plain body"
        assert loaded[attachment.pk].file.filename == "note.txt"
        assert loaded[attachment.pk].file.mime_type.mime_type == "text/plain"
    assert len(queries) == (0 if cache_state == "complete" else 1)


def test_attach_file_appends_one_part_per_file_and_returns_it_again(
    part_tree: tuple[Message, dict[str, Part]], tmp_path: Path
) -> None:
    """A replayed attachment returns the existing part instead of adding a second one."""

    message, parts = part_tree
    with system_context(reason="fixtures.load"), mute_changes():
        _storage_drive(tmp_path, owner=None)
        file, _created = File.objects.ingest_bytes(b"Attached text", filename="note.txt")
        attached = Part.objects.attach_file(message, file)
        again = Part.objects.attach_file(message, file, name="renamed.txt", position=9)
    assert again.pk == attached.pk
    assert Part._base_manager.filter(message=message, file=attached.file).count() == 1
    assert attached.position == max(part.position for part in parts.values()) + 1
    assert (attached.type, attached.name, attached.disposition, attached.role) == (
        "text/plain",
        "note.txt",
        "attachment",
        "body",
    )
    assert attached.created_by_id == message.created_by_id


def test_body_text_parts_add_quoted_text_in_reading_order_only_on_request(db: None) -> None:
    del db
    with system_context(reason="fixtures.load"), mute_changes():
        message = Message.objects.create(thread=Thread.objects.create(), )
        root = Part.objects.create(message=message, type="multipart/mixed")
        parts = [
            Part.objects.create(
                message=message,
                parent_part=root,
                position=position,
                type="text/plain",
                role=role,
                fragment=Fragment.objects.upsert(text=text),
            )
            for position, (role, text) in enumerate(
                (
                    (Part.PartRole.BODY, "Reply"),
                    (Part.PartRole.QUOTED, "Quoted"),
                    (Part.PartRole.SIGNATURE, "Signature"),
                    (Part.PartRole.BODY, "After"),
                )
            )
        ]
    reply, quoted, _signature, after = parts
    assert Part.objects.body_text_parts(message) == (reply, after)
    assert Part.objects.body_text_parts(message, quoted=True) == (reply, quoted, after)


def test_plain_body_expression_matches_message_reader_across_orphans_cycles_and_roles(db):
    with system_context(reason="fixtures.load"), mute_changes():
        message = Message.objects.create(thread=Thread.objects.create(), )
        other = Message.objects.create(thread=Thread.objects.create(), )
        foreign = Part.objects.create(message=other)
        root = Part.objects.create(message=message, type="multipart/mixed", position=5)
        first = Part.objects.create(message=message, parent_part=root, fragment=Fragment.objects.upsert(text="First"))
        Part.objects.create(message=message, parent_part=root, fragment=Fragment.objects.upsert(text="Second"))
        Part.objects.create(
            message=message, parent_part=root, fragment=Fragment.objects.upsert(text="HTML"), type="text/html"
        )
        Part.objects.create(
            message=message,
            role=Part.PartRole.QUOTED,
            fragment=Fragment.objects.upsert(text="Quoted elsewhere"),
        )
        orphan = Part.objects.create(
            message=message, parent_part=foreign, fragment=Fragment.objects.upsert(text="Orphan")
        )
        Part.objects.create(message=message, parent_part=orphan, fragment=Fragment.objects.upsert(text="Under orphan"))
        cycle = Part.objects.create(message=message, fragment=Fragment.objects.upsert(text="Cycle"))
        Part.objects.filter(pk=cycle.pk).update(parent_part_id=cycle.pk)

        rows = Message.objects.annotate(body=Part.objects.plain_body_expression(F("pk")))
        assert rows.get(pk=message.pk).body == Part.objects.plain_body_text(message)
        assert rows.get(pk=other.pk).body == ""
        assert "HTML" not in rows.get(pk=message.pk).body
        assert "Quoted elsewhere" not in rows.get(pk=message.pk).body
        Part.objects.filter(pk=first.pk).delete()
        assert rows.get(pk=message.pk).body == Part.objects.plain_body_text(message)

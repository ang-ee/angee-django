"""Readable parts keep their content when a reader cannot read one attached file."""

from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest
from django.apps import apps
from django.db import connection
from django.db.models import Prefetch
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context

from angee.base.permissions import reader_queryset
from angee.base.signals import mute_changes
from angee.base.testing.permissions import grant_test_relation
from angee.iam.testing import create_user
from angee.messaging.testing.fixtures import attachment_drive

File = apps.get_model("storage", "File")
Fragment = apps.get_model("messaging", "Fragment")
Message = apps.get_model("messaging", "Message")
Part = apps.get_model("messaging", "Part")
Thread = apps.get_model("messaging", "Thread")


@pytest.fixture
def part_files(db: None, tmp_path: Path) -> dict[str, Any]:
    """The source reader holds both parts, and only the first file's native viewer grant."""

    owner = create_user("part-files-owner")
    reader = create_user("part-files-reader")
    with system_context(reason="fixtures.load"), mute_changes():
        attachment_drive(tmp_path, owner=owner)
        thread = Thread.objects.create(owner=owner)
        message = Message.objects.create(thread=thread, platform="email")
        parts = []
        for position, name in enumerate(("readable", "private")):
            file, _ = File.objects.ingest_bytes(
                f"{name} file bytes".encode(), filename=f"{name}-file.txt", record=message.parent,
            )
            parts.append(Part.objects.create(
                message=message, file=file, position=position, name=f"Part {position}",
                type="text/plain", role="body", disposition="attachment",
                fragment=Fragment.objects.upsert(text=f"Part {position} text"),
            ))
        grant_test_relation(message, "part_file_reader", reader)
        for part in parts:
            grant_test_relation(part, "part_file_reader", reader)
        grant_test_relation(parts[0].file, "viewer", reader)

    assert Message.objects.with_actor(reader).filter(pk=message.pk).exists()
    assert set(Part.objects.with_actor(reader).filter(message=message).values_list("pk", flat=True)) == {
        part.pk for part in parts
    }
    assert set(File.objects.with_actor(reader).values_list("pk", flat=True)) == {parts[0].file_id}
    return {"message": message, "parts": parts, "reader": reader, "owner": owner}


@pytest.mark.parametrize("path", ["explicit", "ambient", "prefetched", "explicit_prefetched"])
def test_part_tree_omits_unreadable_files(part_files: dict[str, Any], path: str) -> None:
    reader = part_files["reader"]
    with actor_context(reader):
        rows = Message.objects.all()
        if "prefetched" in path:
            rows = rows.prefetch_related(Prefetch(
                "parts", queryset=Part.objects.select_related("fragment").prefetch_related(Prefetch(
                    "file", queryset=reader_queryset(File, reader).select_related("mime_type"),
                )),
            ))
        message = rows.get(pk=part_files["message"].pk)
        with CaptureQueriesContext(connection) as queries:
            parts = Part.objects.reading_order_for_message(
                message, **({"actor": reader} if path.startswith("explicit") else {}),
            )
        assert [part.pk for part in parts] == [part.pk for part in part_files["parts"]]
        assert [
            (part.name, part.type, part.role, part.disposition, part.position, part.fragment.text)
            for part in parts
        ] == [(f"Part {i}", "text/plain", "body", "attachment", i, f"Part {i} text") for i in range(2)]
        readable, hidden = parts
        assert readable.file_id == part_files["parts"][0].file_id
        assert readable.file.filename == "readable-file.txt"
        assert readable.file.read_verified(max_bytes=100) == b"readable file bytes"
        assert hidden.file is None
        assert hidden.file_id is None
        if path == "prefetched":
            assert len(queries) == 0
        assert Part.objects.plain_body_text(message) == "Part 0 text\n\nPart 1 text"


@pytest.mark.parametrize("prefetched", [False, True])
@pytest.mark.parametrize("scope", ["owner", "system"])
def test_part_tree_keeps_files_for_unrestricted_reads(
    part_files: dict[str, Any], prefetched: bool, scope: str,
) -> None:
    context = actor_context(part_files["owner"]) if scope == "owner" else system_context(reason="tests.part_files")
    with context:
        rows = Message.objects.all()
        if prefetched:
            rows = rows.prefetch_related("parts__fragment", "parts__file__mime_type")
        message = rows.get(pk=part_files["message"].pk)
        parts = Part.objects.reading_order_for_message(message)
        assert [part.file_id for part in parts] == [part.file_id for part in part_files["parts"]]
        assert [part.file.filename for part in parts] == ["readable-file.txt", "private-file.txt"]
        assert [part.file.read_verified(max_bytes=100) for part in parts] == [
            b"readable file bytes", b"private file bytes",
        ]


@pytest.mark.parametrize("scope", ["reader", "owner", "system"])
def test_attached_files_respect_file_read_scope(part_files: dict[str, Any], scope: str) -> None:
    context = system_context(reason="tests.part_files") if scope == "system" else nullcontext()
    with context:
        parts = part_files["message"].parts
        if scope != "system":
            parts = parts.with_actor(part_files[scope])
        selected = list(parts.attached_files().select_related("file", "file__mime_type"))
        files = [part.file for part in selected if part.file is not None]
        assert [file.filename for file in files] == (
            ["readable-file.txt"] if scope == "reader" else ["readable-file.txt", "private-file.txt"]
        )
        assert all(part.file_id is None for part in selected if part.file is None)

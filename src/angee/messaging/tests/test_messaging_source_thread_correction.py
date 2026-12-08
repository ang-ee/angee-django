"""Source audience corrections keep each byte occurrence with its message parent."""

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import DatabaseError, connection
from rebac import PermissionDenied, actor_context, system_context

from angee.base.testing.permissions import grant_test_relation
from angee.iam.testing import create_user
from angee.integrate.testing.records import make_integration
from angee.messaging.backends import ParsedHandle, ParsedMessage, ParsedPart, ParsedRecipient
from angee.messaging.testing.chatter.models import ChatterDoc
from angee.messaging.testing.fixtures import attachment_drive

Channel = apps.get_model("messaging", "Channel")
Thread = apps.get_model("messaging", "Thread")
Message = apps.get_model("messaging", "Message")
Part = apps.get_model("messaging", "Part")
File = apps.get_model("storage", "File")
Blob = apps.get_model("storage", "Blob")
Reaction = apps.get_model("messaging", "Reaction")
Recipient = apps.get_model("messaging", "Recipient")
MessageEdge = apps.get_model("messaging", "MessageEdge")


@pytest.fixture
def correction(db, tmp_path):
    with system_context(reason="fixtures.load"):
        channel = make_integration("source-correction", model=Channel, backend_class="manual")
        attachment_drive(tmp_path, owner=channel.owner)
        old_reader, new_reader = create_user("old-reader"), create_user("new-reader")
        old_parent = ChatterDoc.objects.create(title="Original record")
        new_parent = ChatterDoc.objects.create(title="Corrected record")
        grant_test_relation(old_parent, "reader", old_reader)
        grant_test_relation(new_parent, "reader", new_reader)
        first = Thread.objects.create(channel=channel, parent=old_parent, external_id="first")
        second = Thread.objects.create(channel=channel, parent=new_parent, external_id="second")
        parsed = ParsedMessage(
            external_id="retained", platform="other", sent_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
            recipients=(ParsedRecipient(handle=ParsedHandle(platform="email", value="reader@example.test")),),
            body=ParsedPart(type="multipart/mixed", children=(
                ParsedPart(type="text/plain", text="Retained body"),
                ParsedPart(type="text/plain", disposition="attachment", name="first.txt", content=b"First bytes"),
                ParsedPart(type="application/octet-stream", disposition="inline", name="second.bin",
                           cid="inline@example.test", content=b"Second bytes"),
                ParsedPart(type="text/plain", disposition="attachment", name="another-name.txt",
                           content=b"First bytes"),
            )),
        )
        retained, message = Message.objects.ingest(
            [parsed, replace(parsed, external_id="moving", in_reply_to="retained")], channel=channel,
            explicit_thread=first, historical=True, quote_edges=False,
        )
        # Both messages use the original occurrences; another record uses the same bytes too.
        original_files = list(File.objects.filter(message_parts__message=message).distinct().order_by("pk"))
        elsewhere = ChatterDoc.objects.create(title="Independent record")
        other_occurrence = original_files[0].occurrence(elsewhere)
        reaction = Reaction.objects.create(message=message, reaction="like")
        edge = MessageEdge.objects.create(src=message, dst=retained)
        assert message.reply_to_id == retained.pk
    return SimpleNamespace(
        channel=channel, first=first, second=second, old_parent=old_parent, new_parent=new_parent,
        old_reader=old_reader, new_reader=new_reader,
        parsed=replace(parsed, external_id="moving", in_reply_to="retained"),
        message=message, retained=retained, original_files=original_files, other_occurrence=other_occurrence,
        reaction=reaction, edge=edge, tmp_path=tmp_path,
    )


def snapshot():
    """Include occurrences, content, children and counters in rollback assertions."""
    with system_context(reason="test.source_correction.snapshot"):
        return {
            model._meta.label: list(model._base_manager.order_by("pk").values())
            for model in (Message, Part, File, Blob, Thread, Reaction, Recipient, MessageEdge)
        }


@pytest.mark.parametrize("destination_kind", ("record", "thread"))
@pytest.mark.parametrize("existing", (False, True))
@pytest.mark.parametrize("through_ingest", (False, True))
def test_source_thread_correction_rehomes_file_occurrences(correction, destination_kind, existing, through_ingest):
    world = correction
    with system_context(reason="test.source_correction"):
        if destination_kind == "thread":
            world.second = Thread.objects.create(channel=world.channel, parent=None, external_id="private")
            grant_test_relation(world.second, "viewer", world.new_reader)
        target = world.second.access_parent()
        parent = target.content_type.model_class()._base_manager.get(pk=target.object_id)
        preexisting = world.original_files[0].occurrence(parent) if existing else None
        parts_before = list(Part.objects.filter(message=world.message).order_by("pk").values())
        retained_before = list(Part.objects.filter(message=world.retained).order_by("pk").values())
        originals_before = list(File.objects.order_by("pk").values())
        blobs_before = list(Blob.objects.order_by("pk").values())
        bytes_before = {path.relative_to(world.tmp_path): path.read_bytes()
                        for path in world.tmp_path.rglob("*") if path.is_file()}
        assert world.message.with_actor(world.old_reader).has_access("read")
        assert world.original_files[0].with_actor(world.old_reader).has_access("read")
        if through_ingest:
            [moved] = Message.objects.ingest(
                [world.parsed], channel=world.channel, expected_thread=world.first, explicit_thread=world.second,
                historical=True, quote_edges=False,
            )
        else:
            moved = Message.objects.correct_source_thread(
                world.message, channel=world.channel, expected_thread=world.first, thread=world.second,
            )
        assert moved.pk == world.message.pk
        assert moved.thread_id == world.second.pk
        assert moved.reply_to_id is None
        assert (moved.parent_content_type_id, moved.parent_object_id) == (target.content_type.pk, target.object_id)
        parts_after = list(Part.objects.filter(message=moved).order_by("pk").values())
        changed = {"file_id", "parent_content_type_id", "parent_object_id", "updated_at", "updated_by_id"}
        assert [{key: value for key, value in row.items() if key not in changed} for row in parts_after] == [
            {key: value for key, value in row.items() if key not in changed} for row in parts_before
        ]
        for part in Part.objects.filter(message=moved).select_related("file"):
            assert (part.parent_content_type_id, part.parent_object_id) == (target.content_type.pk, target.object_id)
            for row in (part, part.file) if part.file_id else (part,):
                assert not row.with_actor(world.old_reader).has_access("read")
                assert row.with_actor(world.new_reader).has_access("read")
            if part.file_id:
                original = next(row for row in world.original_files if row.content_hash == part.file.content_hash)
                assert part.file_id != original.pk
                assert part.file.owner_id is None
                assert (part.file.parent_content_type_id, part.file.parent_object_id) == (
                    target.content_type.pk, target.object_id,
                )
                assert (part.file.blob_id, part.file.storage_path, part.file.size_bytes, part.file.mime_type_id) == (
                    original.blob_id, original.storage_path, original.size_bytes, original.mime_type_id,
                )
                if preexisting is not None and original.pk == world.original_files[0].pk:
                    assert part.file_id == preexisting.pk
        assert not moved.with_actor(world.old_reader).has_access("read")
        assert moved.with_actor(world.new_reader).has_access("read")
        assert world.retained.with_actor(world.old_reader).has_access("read")
        assert list(Part.objects.filter(message=world.retained).order_by("pk").values()) == retained_before
        assert list(File.objects.filter(pk__in=[row["id"] for row in originals_before]).order_by("pk").values()) == (
            originals_before
        )
        assert list(Blob.objects.order_by("pk").values()) == blobs_before
        assert {path.relative_to(world.tmp_path): path.read_bytes()
                for path in world.tmp_path.rglob("*") if path.is_file()} == bytes_before
        assert File.objects.count() == len(originals_before) + 2 - int(existing)
        for child in (world.reaction, world.edge, *Recipient.objects.filter(message=moved)):
            child.refresh_from_db()
            assert (child.parent_content_type_id, child.parent_object_id) == (target.content_type.pk, target.object_id)
            if isinstance(child, Recipient):
                assert child.thread_id == world.second.pk
        world.first.refresh_from_db()
        world.second.refresh_from_db()
        assert (world.first.message_count, world.second.message_count) == (1, 1)
        assert world.first.last_message_at == world.second.last_message_at == world.parsed.sent_at
        after = snapshot()
        Message.objects.correct_source_thread(moved, channel=world.channel, expected_thread=world.second,
                                              thread=world.second)
        assert snapshot() == after
        with pytest.raises(ValueError, match="changed after"):
            Message.objects.correct_source_thread(moved, channel=world.channel, expected_thread=world.first,
                                                  thread=world.second)
        assert snapshot() == after


@pytest.mark.parametrize("refusal", ("stale", "channel", "foreign_thread", "local", "source", "destination"))
def test_source_thread_correction_refusals_leave_files_and_children_unchanged(correction, refusal):
    world = correction
    with system_context(reason="test.source_correction.refusal"):
        channel, expected, destination = world.channel, world.first, world.second
        error, match = ValueError, "changed after"
        if refusal == "stale":
            expected = world.second
        elif refusal in {"channel", "foreign_thread"}:
            foreign = make_integration("foreign-correction", model=Channel, backend_class="manual")
            if refusal == "channel":
                channel = foreign
            else:
                destination = Thread.objects.create(channel=foreign)
                match = "admitted channel"
        elif refusal == "local":
            Message.objects.filter(pk=world.message.pk).update(status=Message.MessageStatus.SENT)
            match = "locally authored"
        elif refusal == "source":
            expected = expected.with_actor(world.old_reader)
            error, match = PermissionDenied, None
        elif refusal == "destination":
            destination = destination.with_actor(world.new_reader)
            error, match = PermissionDenied, None
        before = snapshot()
        with pytest.raises(error, match=match):
            Message.objects.correct_source_thread(world.message, channel=channel, expected_thread=expected,
                                                  thread=destination)
        assert snapshot() == before


def test_source_thread_correction_requires_an_audited_source_writer(correction):
    world = correction
    with system_context(reason="test.source_correction.grants"):
        grant_test_relation(world.first, "manager", world.old_reader)
        grant_test_relation(world.second, "editor", world.old_reader)
    before = snapshot()
    with actor_context(world.old_reader), pytest.raises(PermissionDenied, match="audited source writer"):
        Message.objects.correct_source_thread(world.message, channel=world.channel, expected_thread=world.first,
                                              thread=world.second)
    assert snapshot() == before


@pytest.mark.parametrize("failure", ("second_file", "second_counter"))
def test_source_thread_correction_rolls_back_after_preparing_the_first_file(correction, failure):
    world = correction
    before = snapshot()
    writes = 0

    def fail_second_write(execute, sql, params, many, context):
        nonlocal writes
        selected = (
            sql.startswith(f'INSERT INTO "{File._meta.db_table}"') if failure == "second_file"
            else sql.startswith(f'UPDATE "{Thread._meta.db_table}"') and '"message_count" =' in sql
        )
        if selected:
            writes += 1
            if writes == 2:
                raise DatabaseError("Correction write refused")
        return execute(sql, params, many, context)

    with (
        system_context(reason="test.source_correction.rollback"),
        connection.execute_wrapper(fail_second_write),
        pytest.raises(DatabaseError, match="Correction write refused"),
    ):
        Message.objects.correct_source_thread(world.message, channel=world.channel, expected_thread=world.first,
                                              thread=world.second)
    assert writes == 2
    assert snapshot() == before


@pytest.mark.parametrize("changed", ("part", "destination_occurrence"))
def test_source_thread_correction_rechecks_file_bindings_after_locking(correction, changed):
    """A writer landing between selection and locking must not introduce an unlocked carrier."""
    world = correction
    with system_context(reason="test.source_correction.concurrent_setup"):
        extra, _created = File.objects.ingest_bytes(b"Later attachment", filename="later.txt", record=world.old_parent)
    before = snapshot()
    interleaved = False

    def change_before_message_lock(execute, sql, params, many, context):
        nonlocal interleaved
        if not interleaved and sql.startswith("SELECT ") and f'FROM "{Message._meta.db_table}"' in sql:
            interleaved = True
            if changed == "part":
                Part.objects.attach_file(world.message, extra)
            else:
                world.original_files[0].occurrence(world.new_parent)
        return execute(sql, params, many, context)

    with (
        system_context(reason="messaging.message.correct_source_thread"),
        connection.execute_wrapper(change_before_message_lock),
        pytest.raises(ValueError, match="changed while acquiring"),
    ):
        Message.objects.correct_source_thread(world.message, channel=world.channel, expected_thread=world.first,
                                              thread=world.second)
    assert interleaved
    assert snapshot() == before


def test_source_thread_correction_between_threads_at_one_parent_keeps_file_occurrences(correction):
    world = correction
    with system_context(reason="test.source_correction.same_parent"):
        second = Thread.objects.create(channel=world.channel, parent=world.old_parent, external_id="same-parent")
        files_before = list(File.objects.order_by("pk").values())
        parts_before = list(Part.objects.filter(message=world.message).order_by("pk").values())
        moved = Message.objects.correct_source_thread(world.message, channel=world.channel,
                                                     expected_thread=world.first, thread=second)
        assert moved.thread_id == second.pk
        assert list(File.objects.order_by("pk").values()) == files_before
        assert list(Part.objects.filter(message=moved).order_by("pk").values()) == parts_before

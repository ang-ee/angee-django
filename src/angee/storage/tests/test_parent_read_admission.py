"""Parent admission is lazy, read-only, and local to the candidate being checked."""

import pytest
from django.apps import apps
from django.db import connection, models
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context
from rebac.models import PermissionAuditEvent, SchemaOverride, SchemaPermission

from angee.iam.testing import create_user
from angee.storage.testing import PNG_BYTES, proxy_upload
from angee.storage.testing import drive as drive

File = apps.get_model("storage", "File")
Task = apps.get_model("projects", "Task")


@pytest.mark.parametrize("bounded", [False, True])
def test_parent_read_emits_no_bypass_audit(drive, bounded):
    file = proxy_upload(drive, PNG_BYTES)
    before = PermissionAuditEvent.objects.count()
    with actor_context(drive.alice):
        rows = File.objects.for_parent(drive) if bounded else File.objects.through_parent()
        assert list(rows) == [file]
        assert list(rows.values_list("pk", flat=True)) == [file.pk]
    assert PermissionAuditEvent.objects.count() == before


def test_unbounded_parent_read_does_not_discover_parents_eagerly(drive):
    file = proxy_upload(drive, PNG_BYTES)
    with actor_context(drive.alice), CaptureQueriesContext(connection) as queries:
        rows = File.objects.through_parent()
    assert not any(f'FROM "{File._meta.db_table}"' in query["sql"] for query in queries)
    assert list(rows) == [file]


def test_eager_parent_scope_taken_in_a_system_block_outlives_the_block(drive):
    file = proxy_upload(drive, PNG_BYTES)
    outsider = create_user("parent-eager-outsider")
    with system_context(reason="tests.parent.eager"):
        files = File.objects.scoped()
    # Evaluated and embedded after the block, as a lazily composed subquery is.
    assert list(files.values_list("pk", flat=True)) == [file.pk]
    assert File._base_manager.filter(pk__in=files.values("pk")).count() == 1
    # Outside a system scope the eager parent scope still admits only its reader.
    assert list(File.objects.with_actor(drive.alice).scoped().values_list("pk", flat=True)) == [file.pk]
    assert list(File.objects.with_actor(outsider).scoped().values_list("pk", flat=True)) == []


def test_an_actor_pinned_parent_scope_taken_in_a_system_block_keeps_its_reader(drive):
    # Only an actorless scope takes the block's admission. A pinned reader, and the reader a related
    # manager takes from its instance, stay parent-admitted inside the block and after it.
    file = proxy_upload(drive, PNG_BYTES)
    outsider = create_user("parent-eager-pinned-outsider")
    readers = (drive.alice, outsider)
    with system_context(reason="tests.parent.eager_pinned"):
        pinned = {reader: File.objects.with_actor(reader).scoped() for reader in readers}
        related = {
            reader: type(drive)._base_manager.get(pk=drive.pk).with_actor(reader).files.all().scoped()
            for reader in readers
        }
        inside = {reader: list(rows.values_list("pk", flat=True)) for reader, rows in related.items()}
    assert inside == {drive.alice: [file.pk], outsider: []}
    for rows in (pinned, related):
        assert list(rows[drive.alice].values_list("pk", flat=True)) == [file.pk]
        assert list(rows[outsider].values_list("pk", flat=True)) == []
        assert File._base_manager.filter(pk__in=rows[outsider].values("pk")).count() == 0


@pytest.mark.parametrize("context", [None, {}, {"purpose": "attachment"}])
def test_unsaved_parent_read_checks_this_candidates_parent(drive, context):
    proxy_upload(drive, PNG_BYTES)
    with system_context(reason="tests.parent.candidates"):
        private = Task.objects.create(title="Private parent")
    with actor_context(drive.alice):
        assert File(parent=drive).check_access("read", context=context).allowed
        assert not File(parent=private).check_access("read", context=context).allowed
        assert not File().check_access("read", context=context).allowed


@pytest.mark.parametrize("mode", ["scalar", "bounded", "unbounded"])
def test_parent_read_honors_schema_revocation(drive, mode):
    file = proxy_upload(drive, PNG_BYTES)
    with actor_context(drive.alice):
        assert file.has_access("read")
        target = SchemaPermission.objects.get(definition__resource_type="storage/file", name="read")
        override = SchemaOverride.objects.create(
            target=target, kind=SchemaOverride.KIND_TIGHTEN, expression="nil", reason="tests.parent.revocation",
        )
        try:
            if mode == "scalar":
                assert not file.has_access("read")
            elif mode == "bounded":
                assert not File.objects.for_parent(drive).filter(pk=file.pk).exists()
            else:
                assert not File.objects.filter(pk=file.pk).exists()
        finally:
            override.delete()
        assert file.has_access("read")


@pytest.mark.parametrize("bounded", [False, True])
def test_parent_values_slices_and_correlations_recheck_relation_revocation(drive, bounded):
    file = proxy_upload(drive, PNG_BYTES)
    reader = create_user("parent-page-reader")
    with system_context(reason="tests.parent.page"):
        private = Task.objects.create(title="Private attachment parent", owner=drive.alice)
        hidden = file.occurrence(private)
        drive.grant_record_access("viewer", reader)

    def read():
        rows = File.objects.with_actor(reader).order_by("pk")
        if bounded:
            rows = rows.for_parents(type(drive), [drive.pk])
        selected = list(rows[:1].values_list("pk", flat=True))
        correlated = File._base_manager.filter(pk__in=[file.pk, hidden.pk]).annotate(
            admitted=models.Exists(rows.filter(pk=models.OuterRef("pk"))),
        ).order_by("pk").values_list("pk", "admitted")
        return selected, dict(correlated)

    assert read() == ([file.pk], {file.pk: True, hidden.pk: False})
    with system_context(reason="tests.parent.revoke"):
        drive.revoke_record_access("viewer", reader)
    assert read() == ([], {file.pk: False, hidden.pk: False})

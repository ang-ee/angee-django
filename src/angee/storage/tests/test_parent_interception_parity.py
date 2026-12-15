"""A candidate's own parent, the reader of a selection, and the existence of a saved file."""

from contextlib import nullcontext

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.db.models import Prefetch
from rebac import (
    CheckResult,
    Consistency,
    MissingActorError,
    RebacMixin,
    RebacQuerySet,
    actor_context,
    backend,
    evaluator_scope,
    system_context,
    to_object_ref,
    to_subject_ref,
)
from rebac.models import PermissionAuditEvent, SchemaDefinition, SchemaOverride, SchemaPermission

from angee.iam.testing import create_platform_admin, create_user
from angee.storage.testing import PNG_BYTES, proxy_upload
from angee.storage.testing import drive as drive
from angee.storage.testing import image_drive as image_drive

Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
Task = apps.get_model("projects", "Task")


@pytest.mark.parametrize("action", sorted(File.parent_permissions))
@pytest.mark.parametrize("consistency", [None, Consistency.FULLY_CONSISTENT])
def test_unsaved_file_checks_its_proposed_parent(drive, action, consistency):
    # There is a stored file on which Alice holds the action, even for the two denied candidates.
    stored = proxy_upload(drive, PNG_BYTES)
    with system_context(reason="tests.parent.candidates"):
        private = Task.objects.create(title="Private parent")
    with actor_context(drive.alice):
        assert stored.check_access(action).allowed
        for candidate, allowed in ((File(parent=drive), True), (File(parent=private), False), (File(), False)):
            result = candidate.check_access(action, consistency=consistency)
            assert result.allowed is allowed
            if action == "create":
                assert result == RebacMixin.check_access(candidate, action, consistency=consistency)


def test_unsaved_file_validates_consistency(drive):
    with actor_context(drive.alice), pytest.raises(ValueError, match="exact historical snapshots"):
        File(parent=drive).check_access("read", consistency=Consistency.AT_EXACT_SNAPSHOT)


def test_unsaved_file_requires_an_actor(drive):
    with pytest.raises(MissingActorError):
        File(parent=drive).check_access("read")


def test_unsaved_file_uses_the_pinned_actor(drive):
    outsider = create_user("candidate-outsider")
    with actor_context(outsider):
        assert File(parent=drive).with_actor(drive.alice).check_access("read").allowed
    with actor_context(drive.alice):
        assert not File(parent=drive).with_actor(outsider).check_access("read").allowed


def test_unsaved_file_is_unscoped_in_system_context(db):
    with system_context(reason="tests.parent.candidate"):
        assert File().check_access("read") == CheckResult.has(reason="unscoped")


@pytest.fixture
def readers(drive):
    file = proxy_upload(drive, PNG_BYTES)
    outsider = create_user("parent-outsider")
    with actor_context(outsider):
        assert not Drive.objects.filter(pk=drive.pk).exists()
        assert not File.objects.filter(pk=file.pk).exists()
    return drive.alice, outsider, {Drive: drive, File: file}


@pytest.fixture(params=["owner-to-outsider", "outsider-to-owner"])
def materialized(request, readers, model):
    """Each operation is the second reader's first use of its own materialized queryset."""
    owner, outsider, records = readers
    row = records[model]
    rows = model.objects.filter(pk=row.pk).order_by("pk")
    first, second = (owner, outsider) if request.param == "owner-to-outsider" else (outsider, owner)
    with actor_context(first):
        assert list(rows) == ([row] if first == owner else [])
    with actor_context(second):
        yield rows, row, [row] if second == owner else []


_STALE_DRIVE = pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="Drive reuses rows materialized for a different reader; owner: library pass L7c",
)


@pytest.mark.parametrize("model", [File, pytest.param(Drive, marks=_STALE_DRIVE)])
@pytest.mark.parametrize(
    "operation", ["list", "len", "bool", "in", "count", "exists", "async-for", "acount", "aexists"],
)
def test_materialized_queryset_uses_current_reader(materialized, operation):
    rows, row, expected = materialized

    async def collect():
        return [item async for item in rows]

    match operation:
        case "list":
            assert list(rows) == expected
        case "len":
            assert len(rows) == len(expected)
        case "bool":
            assert bool(rows) is bool(expected)
        case "in":
            assert (row in rows) is bool(expected)
        case "count":
            assert rows.count() == len(expected)
        case "exists":
            assert rows.exists() is bool(expected)
        case "async-for":
            assert async_to_sync(collect)() == expected
        case "acount":
            assert async_to_sync(rows.acount)() == len(expected)
        case "aexists":
            assert async_to_sync(rows.aexists)() is bool(expected)


@pytest.mark.xfail(
    strict=True,
    raises=(AssertionError, IndexError, pytest.fail.Exception),
    reason="Indexing and slicing return the previous reader's cached result; owner: library pass L7c",
)
@pytest.mark.parametrize("model", [File, Drive])
@pytest.mark.parametrize("operation", ["index", "slice", "first", "afirst"])
def test_materialized_queryset_slices_use_current_reader(materialized, operation):
    rows, row, expected = materialized
    match operation:
        case "index" if expected:
            assert rows[0] == row
        case "index":
            with pytest.raises(IndexError):
                rows[0]
        case "slice":
            assert list(rows[:1]) == expected
        case "first":
            assert rows.first() == (row if expected else None)
        case "afirst":
            assert async_to_sync(rows.afirst)() == (row if expected else None)


@pytest.mark.parametrize("model", [File, Drive])
@pytest.mark.parametrize("operation", ["get", "values_list", "filter"])
def test_clones_use_current_reader(readers, model, operation):
    owner, outsider, records = readers
    row = records[model]
    rows = model.objects.filter(pk=row.pk).order_by("pk")
    with actor_context(owner):
        assert list(rows) == [row]
    with actor_context(outsider):
        match operation:
            case "get":
                with pytest.raises(model.DoesNotExist):
                    rows.get()
            case "values_list":
                assert list(rows.values_list("pk", flat=True)) == []
            case "filter":
                assert not rows.filter(pk=row.pk).exists()


@pytest.mark.parametrize("model", [File, Drive])
def test_materialized_queryset_keeps_pinned_reader(readers, model):
    owner, outsider, records = readers
    row = records[model]
    rows = model.objects.with_actor(owner).filter(pk=row.pk).order_by("pk")
    with actor_context(owner):
        assert list(rows) == [row]
    with actor_context(outsider):
        assert list(rows) == [row]


@pytest.mark.parametrize("model", [File, pytest.param(Drive, marks=_STALE_DRIVE)])
def test_materialized_queryset_leaves_system_context(readers, model):
    _, outsider, records = readers
    row = records[model]
    rows = model.objects.filter(pk=row.pk).order_by("pk")
    with system_context(reason="tests.parent.materialize"):
        assert list(rows) == [row]
    with actor_context(outsider):
        assert list(rows) == []


@pytest.mark.parametrize("model", [File, pytest.param(Drive, marks=_STALE_DRIVE)])
def test_delivered_row_carries_its_reader_and_field_denials(readers, model):
    owner, outsider, records = readers
    row = records[model]
    assert row.created_at is not None
    SchemaPermission.objects.create(
        definition=SchemaDefinition.objects.get(resource_type=to_object_ref(row).resource_type),
        name="read__created_at", expression="admin->member",
    )
    rows = model.objects.filter(pk=row.pk).order_by("pk")
    with actor_context(outsider):
        assert list(rows) == []
    with actor_context(owner):
        delivered = list(rows)
    assert delivered == [row]
    assert delivered[0].effective_actor(strict=True) == (to_subject_ref(owner), False)
    assert delivered[0].created_at is None
    assert "created_at" in delivered[0].redacted_fields()


@pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="Drive reuses the previous reader's prefetched files; owner: library pass L7c",
)
def test_prefetch_delivers_only_current_readers_drives_and_files(readers, image_drive):
    owner, outsider, records = readers
    drive, file = records[Drive], records[File]
    with system_context(reason="tests.parent.prefetch"):
        image = File.objects.ingest_image(PNG_BYTES)
        private = image.occurrence(Task.objects.create(title="Private attachment", owner=owner))
    rows = Drive.objects.filter(pk__in=[drive.pk, image_drive.pk]).order_by("pk").prefetch_related(
        Prefetch("files", queryset=File.objects.order_by("pk"), to_attr="visible_files"),
    )
    expected = {image_drive: [image]}
    with actor_context(outsider):
        if {d: d.visible_files for d in rows.all()} != expected:
            pytest.fail("The outsider must see only the shared image on a fresh selection")
    with actor_context(owner):
        if {d: d.visible_files for d in rows} != {drive: [file], image_drive: [image, private]}:
            pytest.fail("The owner must see both drives and all three files before the reader changes")
    with actor_context(outsider):
        assert {d: d.visible_files for d in rows} == expected


@pytest.mark.parametrize("reader", ["owner", "admin", "cached-admin"])
def test_saved_file_must_still_exist(drive, reader, settings):
    file = proxy_upload(drive, PNG_BYTES)
    actor = drive.alice if reader == "owner" else create_platform_admin("parent-admin")
    # Live-backed decisions inside a transaction are cacheable only with this explicit opt-in.
    cached = reader == "cached-admin"
    if cached:
        settings.REBAC_EVALUATOR_SCOPE_REUSE = True
    with actor_context(actor), evaluator_scope() if cached else nullcontext() as evaluator:
        held = File.objects.get(pk=file.pk)
        assert held.check_access("read").allowed
        if cached:
            assert evaluator.check(
                backend(), subject=to_subject_ref(actor), action="read", resource=to_object_ref(held),
            ).allowed
            assert evaluator.stats()["check_entries"] > 0
        with system_context(reason="tests.parent.purge"):
            File._base_manager.get(pk=file.pk).purge()
            assert not File._base_manager.filter(pk=held.pk).exists()
        before = PermissionAuditEvent.objects.count()
        assert not held.check_access("read").allowed
        assert PermissionAuditEvent.objects.count() == before


def test_saved_file_rechecks_tightened_read_policy(drive):
    file = proxy_upload(drive, PNG_BYTES)
    with actor_context(drive.alice):
        assert file.check_access("read").allowed
        target = SchemaPermission.objects.get(definition__resource_type=to_object_ref(file).resource_type, name="read")
        SchemaOverride.objects.create(
            target=target, kind=SchemaOverride.KIND_TIGHTEN, expression="nil", reason="tests.parent.revocation",
        )
        assert not file.check_access("read").allowed


@pytest.mark.parametrize("options", [
    pytest.param({"context": {"purpose": "attachment"}}, id="context"),
    pytest.param({"consistency": Consistency.FULLY_CONSISTENT}, id="consistency"),
])
def test_saved_file_delegates_explicit_read_options(readers, options):
    owner, outsider, records = readers
    file = records[File]
    for actor, allowed in ((owner, True), (outsider, False)):
        with actor_context(actor):
            file.with_actor(actor)
            result = file.check_access("read", **options)
            assert result.allowed is allowed
            assert result == RebacMixin.check_access(file, "read", **options)


@pytest.mark.parametrize("scope", ["owner", "system", "empty"])
def test_unbounded_through_parent_matches_native_scope(drive, scope):
    file = proxy_upload(drive, PNG_BYTES)
    with system_context(reason="tests.parent.hidden"):
        private = Task.objects.create(title="Private attachment")
        hidden = File._base_manager.get(pk=file.pk).occurrence(private)
    ids = [file.pk, hidden.pk]
    rows = File.objects.filter(pk__in=ids).order_by("pk")
    native = RebacQuerySet(model=File, using=rows.db).filter(pk__in=ids).order_by("pk")
    if scope == "empty":
        rows, native = rows.none(), native.none()
    reader = system_context(reason="tests.parent.unbounded") if scope == "system" else actor_context(drive.alice)
    with reader:
        expected = {"owner": [file], "system": [file, hidden], "empty": []}
        assert list(rows.through_parent()) == list(native.scoped()) == expected[scope]

"""A parent proof belongs to one operand. The reader and action govern the combination."""

from operator import or_, xor
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db.models import Subquery
from rebac import system_context

from angee.iam.testing import create_user
from angee.storage.testing import drive as drive

Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")


@pytest.fixture
def files(drive):
    """The viewer sees two files. Alice owns those two and can only read the other three."""
    viewer = create_user("combined-viewer")
    outsider = create_user("combined-outsider")
    other_owner = create_user("other-owner")
    with system_context(reason="tests.storage.combined"):
        other = Drive.objects.create(
            backend=drive.backend, slug="other", name="Other", prefix="other", owner=other_owner,
        )
        drive.grant_record_access("viewer", viewer)
        other.grant_record_access("viewer", drive.alice)
        rows = [
            File.objects.ingest_bytes(
                bytes([index]), filename=f"{index}.bin", drive_id=str(parent.sqid),
            )[0]
            for index, parent in enumerate([drive, drive, other, other, other])
        ]
    return SimpleNamespace(
        owner=drive.alice, viewer=viewer, outsider=outsider, drive=drive, rows=rows,
    )


@pytest.mark.parametrize("combine", [pytest.param(lambda a, b: a.union(b), id="union"), or_, xor])
@pytest.mark.parametrize("delivery", ["scoped", "through_parent", "for_parent"])
def test_delivery_root_scopes_other_operand(files, delivery, combine):
    if delivery == "for_parent":
        actor = files.viewer
        left = File.objects.for_parent(files.drive, actor=actor)
        expected = [] if combine is xor else files.rows[:2]
    else:
        actor = files.outsider
        rows = File.objects.with_actor(actor)
        left = rows.scoped() if delivery == "scoped" else rows.through_parent()
        expected = []
    right = File.objects.with_actor(actor)
    assert list(combine(left.order_by(), right.order_by()).order_by("pk")) == expected


@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize("boolean", [False, True])
def test_delivery_keeps_admitted_permission(files, bounded, boolean):
    rows = File.objects.with_actor(files.owner).order_by()
    left = rows.for_parent(files.drive, permission="write") if bounded else rows.through_parent(permission="write")
    combined = (left | rows) if boolean else left.union(rows)
    assert list(combined.order_by("pk")) == files.rows[:2]
    # The owner reads all five files; a bounded delivery keeps its parent's two.
    assert rows.count() == len(files.rows)
    if bounded and not boolean:
        assert list(left.union(rows.order_by().none()).order_by("pk")) == files.rows[:2]
    if boolean:
        empty = rows.none().through_parent(permission="write")
        assert list((empty | rows).order_by("pk")) == files.rows[:2]


@pytest.mark.parametrize(("reader", "size"), [("outsider", 0), ("viewer", 2), ("owner", 5)])
def test_union_readers_and_embedded_queries(files, reader, size):
    rows = File.objects.with_actor(getattr(files, reader)).order_by()
    first = rows.filter(pk=files.rows[0].pk)
    rest = rows.exclude(pk=files.rows[0].pk)
    expected = files.rows[:size]
    combined = first.scoped().union(rest).order_by()
    assert combined.count() == size
    assert combined.exists() is bool(expected)
    selected = File._base_manager.filter(pk__in=Subquery(combined.values("pk")))
    assert list(selected.order_by("pk")) == expected
    assert list(combined.order_by("pk")) == expected
    assert list(first.union(rest).order_by("pk")) == expected
    repeated = combined.union(first, all=True).order_by("pk")
    assert list(repeated) == expected[:1] + expected


def test_cross_model_union_scopes_each_projection(files):
    files_by_name = File.objects.with_actor(files.viewer).order_by().scoped().values("filename")
    drives_by_name = Drive.objects.with_actor(files.viewer).order_by().values("name")
    combined = files_by_name.union(drives_by_name).order_by("filename")
    names = sorted([files.drive.name, *(row.filename for row in files.rows[:2])])
    assert list(combined) == [{"filename": name} for name in names]


@pytest.mark.xfail(
    strict=True, raises=TypeError,
    reason="A sliced Boolean combination filtered by a compiled predicate raises; owner: django-zed-rebac #158",
)
@pytest.mark.parametrize("delivery", [False, True])
@pytest.mark.parametrize("combine", [or_, xor])
def test_sliced_boolean_operands(files, combine, delivery):
    rows = File.objects.with_actor(files.viewer).order_by("pk")
    left = rows.through_parent() if delivery else rows
    assert list(combine(left[:1], rows[1:4]).order_by("pk")) == files.rows[:2]


def test_empty_operands(files):
    rows = File.objects.with_actor(files.viewer).order_by("pk")
    left = rows.through_parent()
    assert list((left.none() | rows).order_by("pk")) == files.rows[:2]
    assert list(left.none().union(rows)) == files.rows[:2]
    assert list(left.order_by().union(rows.order_by().none()).order_by("pk")) == files.rows[:2]


def test_narrowing_combinations_cannot_pass_a_bypass_to_the_next_read(files):
    rows = File.objects.with_actor(files.viewer).order_by()
    left = rows.for_parent(files.drive)
    first = rows.filter(pk=files.rows[0].pk)
    assert list(((left & first) | rows).order_by("pk")) == files.rows[:2]
    for narrowed in (left.intersection(first), left.difference(first)):
        assert list(narrowed.order_by().union(rows).order_by("pk")) == files.rows[:2]

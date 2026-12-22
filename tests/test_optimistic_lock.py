"""Instance-save revisions, including parent-table CAS and writer races."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.models.expressions import CombinedExpression
from django.db.models.signals import post_save, pre_save
from django.test.utils import CaptureQueriesContext
from django.utils.connection import ConnectionDoesNotExist

from angee.base.exceptions import StaleRevisionError
from angee.base.models.locks import require_revision
from angee.base.testing.queries import statement_startswith
from tests.core_persistence import RenamedRevisionRow, RevisionChild, RevisionRow

pytestmark = pytest.mark.django_db
POSTGRES_LOCK = pytest.mark.skipif(
    connection.vendor != "postgresql", reason="PostgreSQL optimistic-lock two-writer contract",
)


@pytest.mark.parametrize("model", [RevisionRow, RevisionChild])
@pytest.mark.parametrize("guarded", [False, True])
def test_instance_save_bumps_the_committed_revision(model, guarded):
    row = model.objects.create(**({"id": 11, "child_id": 77} if model is RevisionChild else {}))
    assert row.revision == 1
    stale = model.objects.get(pk=row.pk)
    row.title = "first"
    row.save(expected_revision=1 if guarded else None, unconditional=not guarded)
    assert row.revision == 2
    stale.title = "second"
    if guarded:
        with pytest.raises(StaleRevisionError) as caught:
            stale.save(expected_revision=1)
        assert (caught.value.expected, caught.value.current) == (1, 2)
        assert stale.revision == 1
    else:
        stale.save(unconditional=True)
        assert stale.revision == 3
    row.refresh_from_db()
    assert (row.title, row.revision) == (("first", 2) if guarded else ("second", 3))


@pytest.mark.parametrize("options", [{}, {"expected_revision": 1}, {"unconditional": True}])
def test_partial_save_bumps_revision_without_writing_other_dirty_fields(options):
    row = RevisionRow.objects.create()
    row.title, row.other = "changed", "must not persist"
    row.save(update_fields=["title"], **options)
    assert row.revision == 2
    row.refresh_from_db()
    assert (row.title, row.other, row.revision) == ("changed", "retained", 2)


def test_deferred_save_requires_an_expectation_without_reading_a_new_baseline(django_assert_num_queries):
    row = RevisionRow.objects.create()
    partial = RevisionRow.objects.only("id", "title").get(pk=row.pk)
    partial.title = "changed"
    with django_assert_num_queries(0), pytest.raises(ValidationError, match="deferred"):
        partial.save()
    partial.save(expected_revision=1)
    row.refresh_from_db()
    assert (row.title, row.other, row.revision) == ("changed", "retained", 2)


@pytest.mark.parametrize("model", [RevisionRow, RevisionChild, RenamedRevisionRow])
def test_default_save_compares_the_loaded_counter_even_after_assignment(model):
    row = model.objects.create(**({"id": 11, "child_id": 77} if model is RevisionChild else {}))
    stale = model.objects.get(pk=row.pk)
    row.title = "winner"
    row.save(update_fields=["title"])
    setattr(stale, model.REVISION_FIELD, 2)
    with pytest.raises(StaleRevisionError) as caught:
        stale.save()
    assert (caught.value.expected, caught.value.current) == (1, 2)
    stale.refresh_from_db()
    stale.save()
    stale.save(update_fields=["title"])
    assert getattr(stale, model.REVISION_FIELD) == 4


def test_disjoint_partial_writes_share_one_revision():
    first = RevisionRow.objects.create()
    stale = RevisionRow.objects.get(pk=first.pk)
    first.title = "first"
    first.save(update_fields=["title"])
    stale.refresh_from_db(fields=["other"])
    stale.other = "second"
    with pytest.raises(StaleRevisionError):
        stale.save(update_fields=["other"])
    stale.save(update_fields=["other"], unconditional=True)
    stale.refresh_from_db()
    assert (stale.title, stale.other, stale.revision) == ("first", "second", 3)


@pytest.mark.parametrize("options", [{"unconditional": True}, {"expected_revision": 2}])
def test_overriding_one_field_cannot_certify_other_stale_fields(options):
    row = RevisionRow.objects.create()
    stale = RevisionRow.objects.get(pk=row.pk)
    row.title = "winner"
    row.save()
    stale.other = "deliberate"
    stale.save(update_fields=["other"], **options)
    assert stale.revision == 3
    with pytest.raises(StaleRevisionError):
        stale.save()
    stale.refresh_from_db()
    assert (stale.title, stale.other) == ("winner", "deliberate")
    stale.save()
    assert stale.revision == 4


def test_reading_the_counter_alone_does_not_certify_older_fields():
    row = RevisionRow.objects.create()
    stale = RevisionRow.objects.get(pk=row.pk)
    deferred = RevisionRow.objects.only("title").get(pk=row.pk)
    row.title = "winner"
    row.save()
    stale.refresh_from_db(fields=["revision"])
    assert deferred.revision == stale.revision == 2
    with pytest.raises(StaleRevisionError):
        stale.save()
    with pytest.raises(ValidationError, match="deferred"):
        deferred.save()
    assert RevisionRow.objects.get(pk=row.pk).title == "winner"


def test_bulk_results_need_a_stored_snapshot_before_ordinary_edits():
    row, = RevisionRow.objects.bulk_create([RevisionRow()])
    with pytest.raises(ValidationError, match="refresh"):
        row.save()
    row.refresh_from_db()
    row.save()
    assert row.revision == 2


def test_an_explicit_client_revision_overrides_the_fresh_instance():
    row = RevisionRow.objects.create()
    row.save()
    fresh = RevisionRow.objects.get(pk=row.pk)
    with pytest.raises(StaleRevisionError) as caught:
        fresh.save(expected_revision=1)
    assert (caught.value.expected, caught.value.current) == (1, 2)
    with pytest.raises(ValidationError):
        fresh.save(expected_revision=2, unconditional=True)
    fresh.save()
    assert fresh.revision == 3


@pytest.mark.parametrize("guarded", [False, True])
def test_a_renamed_counter_keeps_the_revision_contract(guarded):
    assert "revision" not in {field.name for field in RenamedRevisionRow._meta.fields}
    row = RenamedRevisionRow.objects.create()
    stale = RenamedRevisionRow.objects.get(pk=row.pk)
    row.title = "first"
    row.save(update_fields=["title"], expected_revision=1 if guarded else None, unconditional=not guarded)
    assert row.save_count == 2
    row.require_revision(2)
    stale.title = "second"
    with pytest.raises(StaleRevisionError) as caught:
        stale.save(expected_revision=1)
    assert (caught.value.expected, caught.value.current) == (1, 2)
    with pytest.raises(StaleRevisionError):
        stale.require_revision(2)
    row.refresh_from_db()
    assert (row.title, row.save_count) == ("first", 2)


def test_queryset_update_does_not_bump_revision():
    row = RevisionRow.objects.create()
    RevisionRow.objects.filter(pk=row.pk).update(title="bulk")
    row.refresh_from_db()
    assert (row.title, row.revision) == ("bulk", 1)


@pytest.mark.parametrize("model", [RevisionRow, RevisionChild])
def test_empty_partial_save_checks_committed_revision_without_writing(model, django_assert_num_queries):
    row = model.objects.create(**({"id": 11, "child_id": 77} if model is RevisionChild else {}))
    stale = model.objects.get(pk=row.pk)
    row.save()
    with django_assert_num_queries(0):
        stale.save(update_fields=[])
    with django_assert_num_queries(1), pytest.raises(StaleRevisionError) as caught:
        stale.save(update_fields=[], expected_revision=1)
    assert caught.value.current == 2
    with django_assert_num_queries(1):
        stale.save(update_fields=[], expected_revision=2)
    row.refresh_from_db()
    assert row.revision == 2


@pytest.mark.parametrize("model", [RevisionRow, RevisionChild])
@pytest.mark.parametrize("save_kwargs", [
    {}, {"unconditional": True}, {"expected_revision": 1}, {"expected_revision": 1, "update_fields": []},
])
def test_vanished_revision_owner_is_not_resurrected(model, save_kwargs):
    row = model.objects.create(**({"id": 11, "child_id": 77} if model is RevisionChild else {}))
    RevisionRow.objects.filter(pk=row.id).delete()
    with pytest.raises(StaleRevisionError) as caught:
        row.save(**save_kwargs)
    assert caught.value.current is None
    assert caught.value.expected == (None if save_kwargs.get("unconditional") else 1)
    assert not RevisionRow.objects.exists()
    assert not RevisionChild.objects.exists()


def test_preset_primary_key_inserts_but_cannot_overwrite_an_existing_row():
    first = RevisionRow(id=41, title="retained")
    first.save()
    with pytest.raises(IntegrityError), transaction.atomic():
        RevisionRow(id=41, title="overwrite").save()
    first.refresh_from_db()
    assert (first.title, first.revision) == ("retained", 1)


@pytest.mark.parametrize("value", [None, True, False, "1", 1.0, 0, -1, 2**31])
def test_revision_comparator_rejects_nonportable_values(value):
    with pytest.raises(ValidationError) as caught:
        require_revision(expected=value, current=1)
    assert "expected_revision" in caught.value.message_dict


@pytest.mark.parametrize("value", [1, 2**31 - 1])
def test_revision_comparator_accepts_portable_boundaries(value):
    require_revision(expected=value, current=value)


@pytest.mark.parametrize("value", [True, "1", 1.0, 0, -1, 2**31])
def test_invalid_save_expectation_cannot_mutate_the_stored_row(value, django_assert_num_queries):
    row = RevisionRow.objects.create()
    row.title = "refused"
    with django_assert_num_queries(0), pytest.raises(ValidationError):
        row.save(expected_revision=value)
    row.refresh_from_db()
    assert (row.title, row.revision) == ("original", 1)


def test_expected_revision_requires_a_persisted_row():
    with pytest.raises(ValidationError, match="existing row"):
        RevisionRow().save(expected_revision=1)
    assert not RevisionRow.objects.exists()


def test_parent_compare_and_swap_keeps_revision_predicate_on_one_update():
    row = RevisionChild.objects.create(id=11, child_id=77)
    row.detail = "updated"
    with CaptureQueriesContext(connection) as captured:
        row.save(update_fields=["detail"], expected_revision=1)
    updates = [q["sql"] for q in captured if statement_startswith(q["sql"], "UPDATE")]
    cas = [sql for sql in updates if '"revision" = (' in sql]
    assert len(cas) == 1
    assert '"scopedemo_revisionrow"' in cas[0]
    assert '"id" = 11' in cas[0] and '"revision" = 1' in cas[0]
    assert "SELECT" not in cas[0]
    row.refresh_from_db()
    assert (row.detail, row.revision, row.id, row.pk) == ("updated", 2, 11, 77)


def test_failed_child_save_rolls_back_the_parent_revision():
    row = RevisionChild.objects.create(id=11, child_id=77)
    row.detail = None
    with pytest.raises(IntegrityError), transaction.atomic():
        row.save(expected_revision=1)
    assert row.revision == 1
    row.refresh_from_db()
    assert (row.revision, row.detail) == (1, "child")


def test_unguarded_save_signals_receive_expression_then_committed_integer():
    row = RevisionRow.objects.create()
    observed = []

    def capture(sender, instance, **kwargs):
        observed.append(instance.revision)

    pre_save.connect(capture, sender=RevisionRow)
    post_save.connect(capture, sender=RevisionRow)
    try:
        row.save(unconditional=True)
    finally:
        pre_save.disconnect(capture, sender=RevisionRow)
        post_save.disconnect(capture, sender=RevisionRow)
    assert isinstance(observed[0], CombinedExpression)
    assert observed[1] == row.revision == 2


@POSTGRES_LOCK
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("model", [RevisionRow, RevisionChild])
@pytest.mark.parametrize("save_kwargs", [{}, {"expected_revision": 1}])
def test_two_writers_with_the_same_revision_commit_exactly_once(model, save_kwargs):
    row = model.objects.create(**({"id": 11, "child_id": 77} if model is RevisionChild else {}))
    start = Barrier(2)

    def write(title):
        close_old_connections()
        try:
            candidate = model.objects.get(pk=row.pk)
            candidate.title = title
            start.wait(timeout=5)
            try:
                candidate.save(**save_kwargs)
            except StaleRevisionError as error:
                return ("stale", error.expected, error.current)
            return ("saved", title, candidate.revision)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write, title) for title in ("first", "second")]
        results = [future.result(timeout=10) for future in futures]
    assert ("stale", 1, 2) in results
    [winner] = [result for result in results if result[0] == "saved"]
    row.refresh_from_db()
    assert (row.title, row.revision) == (winner[1], 2)


def test_explicit_save_database_is_not_replaced_by_the_default_router() -> None:
    row = RevisionRow(title="explicit-database")
    with pytest.raises(ConnectionDoesNotExist):
        row.save(using="unconfigured-explicit-database")
    assert not RevisionRow.objects.filter(title="explicit-database").exists()

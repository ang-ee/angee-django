from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from rebac import PermissionDenied, actor_context, system_context
from rebac.backends import reset_backend
from rebac.testing import install_schema

from angee.base.exceptions import StaleRevisionError

from .models import CounterRow, NamedCounter, OptimisticChild, OptimisticRow, VisibilityRow


class RevisionTests(TestCase):
    databases = {"default", "routed"}

    def test_partial_save_advances_once_and_preserves_omitted_fields(self) -> None:
        for model in (CounterRow, OptimisticRow):
            with self.subTest(model=model):
                row = model.objects.create(title="initial")
                self.assertEqual(row.revision, 1)
                row.title = "changed"
                row.other = "unsaved"
                row.save(update_fields=["title"])
                self.assertEqual(row.revision, 2)
                row.refresh_from_db()
                self.assertEqual((row.title, row.other, row.revision), ("changed", "retained", 2))

    def test_assigning_or_reloading_the_counter_cannot_certify_stale_fields(self) -> None:
        row = OptimisticRow.objects.create(title="initial")
        older = OptimisticRow.objects.get(pk=row.pk)
        row.title = "winner"
        row.save()
        older.revision = 2
        with self.assertRaises(StaleRevisionError) as caught:
            older.save()
        self.assertEqual((caught.exception.expected, caught.exception.current), (1, 2))
        older.refresh_from_db(fields=["revision"])
        with self.assertRaises(StaleRevisionError):
            older.save()
        older.refresh_from_db()
        self.assertEqual((older.title, older.revision), ("winner", 2))
        older.save()
        self.assertEqual(older.revision, 3)

    def test_partial_override_does_not_certify_unwritten_fields(self) -> None:
        for options in ({"unconditional": True}, {"expected_revision": 2}):
            row = OptimisticRow.objects.create(title="initial")
            stale = OptimisticRow.objects.get(pk=row.pk)
            row.title = "winner"
            row.save()
            stale.other = "intentional"
            stale.save(update_fields=["other"], **options)
            self.assertEqual(stale.revision, 3)
            with self.assertRaises(StaleRevisionError):
                stale.save()
            stale.refresh_from_db()
            self.assertEqual((stale.title, stale.other, stale.revision), ("winner", "intentional", 3))

    def test_explicit_expectations_and_empty_writes(self) -> None:
        row = OptimisticRow.objects.create(title="initial")
        row.save()
        with self.assertNumQueries(0):
            row.save(update_fields=[])
            for expected in (True, "2", 2.0, 0, 2**31):
                with self.assertRaises(ValidationError):
                    row.save(expected_revision=expected)
            with self.assertRaises(ValidationError):
                row.save(expected_revision=2, unconditional=True)
            with self.assertRaises(ValidationError):
                OptimisticRow().save(expected_revision=1)
        for fields in ([], ["title"]):
            with self.assertRaises(StaleRevisionError) as caught:
                row.save(update_fields=fields, expected_revision=1)
            self.assertEqual((caught.exception.expected, caught.exception.current), (1, 2))
        row.save(update_fields=[], expected_revision=2)
        row.refresh_from_db()
        self.assertEqual(row.revision, 2)

    def test_deferred_and_bulk_writes_need_an_original_expectation(self) -> None:
        row, = OptimisticRow.objects.bulk_create([OptimisticRow(title="first")])
        with self.assertRaisesRegex(ValidationError, "refresh"):
            row.save()
        partial = OptimisticRow.objects.only("title").get(pk=row.pk)
        with self.assertNumQueries(0), self.assertRaisesRegex(ValidationError, "deferred"):
            partial.save()
        self.assertEqual(partial.revision, 1)
        with self.assertRaises(ValidationError):
            partial.save()
        partial.title = "changed"
        partial.save(expected_revision=1)
        OptimisticRow.objects.filter(pk=row.pk).update(other="bulk")
        row.refresh_from_db()
        self.assertEqual((row.revision, row.title, row.other), (2, "changed", "bulk"))

    def test_routed_child_failure_rolls_back_parent_and_snapshot(self) -> None:
        row = OptimisticChild.objects.using("routed").create(id=11, child_id=77, title="parent")
        row.detail = None
        with self.assertRaises(IntegrityError):
            row.save(update_fields=["detail"])
        self.assertEqual(row.revision, 1)
        self.assertEqual(OptimisticRow.objects.using("routed").get(pk=11).revision, 1)
        row.detail = "updated"
        row.save(using="routed", update_fields=["detail"])
        row.refresh_from_db()
        self.assertEqual((row.detail, row.revision), ("updated", 2))

    def test_deleted_owners_are_never_inserted_again(self) -> None:
        row = OptimisticChild.objects.create(id=11, child_id=77, title="parent")
        OptimisticRow.objects.filter(pk=11).delete()
        for options in ({}, {"unconditional": True}, {"update_fields": [], "expected_revision": 1}):
            with self.assertRaises(StaleRevisionError) as caught:
                row.save(**options)
            self.assertIsNone(caught.exception.current)
        self.assertFalse(OptimisticRow.objects.exists())

    def test_renamed_counter_and_preset_keys(self) -> None:
        row = NamedCounter(id=41, title="initial")
        row.save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            NamedCounter(id=41, title="overwrite").save()
        row.save(update_fields=["title"])
        row.require_revision(2)
        with self.assertRaises(StaleRevisionError):
            row.require_revision(1)
        row.save(unconditional=True)
        row.refresh_from_db()
        self.assertEqual((row.save_count, row.title), (3, "initial"))

    def test_locked_counter_check_preserves_validation_code(self) -> None:
        row = CounterRow.objects.create(title="initial")
        locked = CounterRow.objects.select_for_update().get(pk=row.pk)
        with self.assertRaises(ValidationError) as caught:
            locked.require_revision(2)
        self.assertEqual(caught.exception.code, "stale")

    def test_counter_allows_an_older_copy_to_write(self) -> None:
        row = CounterRow.objects.using("routed").create(title="initial")
        older = CounterRow.objects.using("routed").get(pk=row.pk)
        row.save()
        older.title = "new"
        older.save()
        older.refresh_from_db()
        self.assertEqual((older.title, older.revision), ("new", 3))

    def test_optimistic_save_rejects_an_older_copy(self) -> None:
        row = OptimisticRow.objects.create(title="initial")
        older = OptimisticRow.objects.get(pk=row.pk)
        row.title = "winner"
        row.save()
        with self.assertRaises(StaleRevisionError) as caught:
            older.save()
        self.assertEqual((caught.exception.expected, caught.exception.current), (1, 2))
        row.refresh_from_db()
        self.assertEqual((row.title, row.revision), ("winner", 2))


class VisibilityTests(TestCase):
    def test_archive_and_trash_respect_actor_scope(self) -> None:
        self.addCleanup(reset_backend)
        install_schema("""
            definition auth/user {}
            definition contracts/row {
                relation owner: auth/user // rebac:field=owner
                permission read = owner
                permission write = owner
                permission delete = owner
            }
        """)
        with system_context(reason="visibility fixtures"):
            owner = get_user_model().objects.create(username="owner")
            other = get_user_model().objects.create(username="other")
            archived = VisibilityRow.objects.create(owner=owner, is_archived=True)
            row = VisibilityRow.objects.create(owner=owner)
            VisibilityRow.objects.create(owner=other)
            VisibilityRow.objects.create(owner=other, is_trashed=True)

        with actor_context(other):
            with self.assertRaises(PermissionDenied):
                row.save(unconditional=True)
        with actor_context(owner):
            row.refresh_from_db()
            self.assertEqual(row.revision, 1)
            row = VisibilityRow.objects.get(pk=row.pk)
            row.trash(reason="duplicate")
            self.assertEqual(list(VisibilityRow.objects.all()), [archived])
            self.assertEqual(list(VisibilityRow.objects.trashed()), [row])
            self.assertCountEqual(VisibilityRow.objects.including_trashed(), [archived, row])
            row.restore()
            self.assertCountEqual(VisibilityRow.objects.all(), [archived, row])

"""Sharing, concurrent edits, trash and stage moves working together on base's models."""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from rebac import PermissionDenied, actor_context, system_context
from rebac.backends import reset_backend
from rebac.testing import install_schema

from angee.base.exceptions import StaleRevisionError

from .models import Document, DocumentStage, VisibilityRow


class BaseWorkflowTests(TestCase):
    def test_delegated_sharing_and_concurrent_edits_across_trash_and_restore(self) -> None:
        self.addCleanup(reset_backend)
        install_schema("""
            definition auth/user {}
            definition contracts/row {
                relation owner: auth/user // rebac:field=owner
                relation editor: auth/user
                relation viewer: auth/user
                permission read = owner + editor + viewer
                permission write = owner + editor
                permission write__owner = owner
                permission delete = owner
                permission share = owner + editor
                permission manage = owner
            }
        """)
        with system_context(reason="create records for two owners"):
            users = get_user_model().objects
            owner = users.create(username="owner")
            editor = users.create(username="editor")
            viewer = users.create(username="viewer")
            row = VisibilityRow.objects.create(owner=owner)
            VisibilityRow.objects.create(owner=owner)
            VisibilityRow.objects.create(owner=viewer, is_trashed=True)

        with actor_context(owner):
            original = VisibilityRow.objects.get(pk=row.pk)
            original.grant_record_access("editor", editor)
        with actor_context(editor):
            shared = VisibilityRow.objects.get()
            shared.grant_record_access("viewer", viewer)
            with self.assertRaises(PermissionDenied):
                shared.grant_record_access("editor", viewer)
            shared.save_input({"is_archived": True})
        with actor_context(viewer):
            visible = VisibilityRow.objects.get()
            self.assertEqual(visible, row)
            self.assertTrue(visible.is_archived)
            with self.assertRaises(PermissionDenied):
                visible.save_input({"is_archived": False})

        with actor_context(owner):
            with self.assertRaises(StaleRevisionError):
                original.save_input({"is_archived": False})
            current = VisibilityRow.objects.get(pk=row.pk)
            self.assertTrue(current.is_archived)
            self.assertEqual(current.revision, original.revision + 1)
            current.trash(reason="duplicate")
        with actor_context(editor):
            self.assertFalse(VisibilityRow.objects.exists())
            trashed = VisibilityRow.objects.trashed().get()
            self.assertEqual((trashed.pk, trashed.trashed_by_id, trashed.trash_reason), (row.pk, owner.pk, "duplicate"))
            with self.assertRaises(PermissionDenied):
                trashed.restore()
        with actor_context(owner):
            VisibilityRow.objects.trashed().get().restore()
        with actor_context(editor):
            restored = VisibilityRow.objects.get()
            self.assertIsNone(restored.trashed_at)
            restored.revoke_record_access("viewer", viewer)
        with actor_context(viewer):
            self.assertFalse(VisibilityRow.objects.including_trashed().filter(pk=row.pk).exists())

    def test_stage_move_and_nested_input_commit_or_roll_back_together(self) -> None:
        self.addCleanup(reset_backend)
        install_schema("""
            definition auth/user {}
            definition contracts/document {
                relation owner: auth/user // rebac:field=owner
                permission read = owner
                permission write = owner
                permission write__owner = owner
                permission delete = owner
            }
        """)
        with system_context(reason="create a personal pipeline"):
            owner = get_user_model().objects.create(username="author")
            draft = DocumentStage.objects.create(owner=owner, name="Draft")
            document = Document(owner=owner).save_input({"items": [(None, {"text": "initial"})]})
            ready = DocumentStage.objects.create(owner=owner, name="Ready")

        with actor_context(owner):
            document = Document.objects.get(pk=document.pk)
            self.assertEqual(document.stage, draft)
            self.assertIsNotNone(document.stage_entered_at)
            line = document.lines.get()
            self.assertEqual(line.text, "initial")
            document.save_input({
                "stage": ready,
                "items": [(line.public_id, {"text": "edited"}), (None, {"text": "added"})],
            })
            document.refresh_from_db()
            self.assertEqual(document.stage, ready)
            entered = document.stage_entered_at
            committed = [(line.pk, "edited"), (document.lines.get(text="added").pk, "added")]
            self.assertCountEqual(document.lines.values_list("pk", "text"), committed)

            with self.assertRaises(ValidationError) as failure:
                document.save_input({
                    "stage": draft,
                    "items": [(line.public_id, {"text": "discard"}), (None, {"text": ""})],
                })
            self.assertIn("text", failure.exception.message_dict)
            document.refresh_from_db()
            self.assertEqual((document.stage, document.stage_entered_at), (ready, entered))
            self.assertCountEqual(document.lines.values_list("pk", "text"), committed)

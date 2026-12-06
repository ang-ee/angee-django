"""The optional proposals/work bridge on the native composed model graph."""

import tomllib
from datetime import timedelta
from pathlib import Path

from django.apps import apps
from django.core.exceptions import ValidationError
from django.utils import timezone
from packaging.requirements import Requirement
from rebac import (
    actor_context,
    system_context,
)

from angee.work.testing.fixtures import WorkCase


class ProposalsWorkTests(WorkCase):
    __test__ = True

    def setUp(self):
        super().setUp()
        self.Round = apps.get_model("proposals", "Round")
        self.Proposal = apps.get_model("proposals", "Proposal")
        self.asker = self.reader
        self.ready = self.stages["Ready"]
        with system_context(reason="tests.proposals_work.fixture"):
            self.project = self.Project.objects.create(title="Review", owner=self.manager)
            self.round = self.Round.objects.create(
                project=self.project, name="Review", facilitator=self.manager,
                call=apps.get_model("proposals", "Call").objects.create(name="Review", owner=self.manager),
                last_call_at=timezone.now() + timedelta(days=1),
                submission_deadline=timezone.now() + timedelta(days=2),
            )
            self.round.admit(self.asker)

    def private_track(self):
        with system_context(reason="tests.proposals_work.storage"):
            backend = apps.get_model("storage", "Backend").objects.create(slug="local", backend_class="local")
            apps.get_model("storage", "Drive").objects.create(
                slug="default", name="Default", prefix="default", backend=backend
            )
        self.enterContext(self.settings(ANGEE_STORAGE_DEFAULT_DRIVE="default"))
        with actor_context(self.asker):
            proposal = self.Proposal._base_manager.get(round=self.round, responder=self.asker).with_actor(self.asker)
            return proposal, proposal.create_track()

    def test_unpublished_track_rejects_shared_queue_by_every_placement(self):
        _proposal, track = self.private_track()
        with system_context(reason="tests.proposals_work.track_guard"):
            cycle = apps.get_model("work", "Cycle").objects.create(
                queue=self.queue,
                number=1,
                starts_on=timezone.localdate(),
                ends_on=timezone.localdate() + timedelta(days=7),
            )
            for fields in ({"queue": self.queue}, {"stage": self.ready}, {"cycle": cycle}):
                with self.subTest(fields=fields), self.assertRaisesMessage(ValidationError, "personal queue"):
                    self.Task.objects.create(project=track, title="Private work", **fields)
            self.assertFalse(self.Task._base_manager.filter(project=track).exists())
            for fields in ({"queue": self.queue}, {"stage": self.ready}, {"cycle": cycle}):
                task = self.Task.objects.create(project=track, title="Unqueued private work")
                for name, value in fields.items():
                    setattr(task, name, value)
                with self.subTest(fields=fields), self.assertRaisesMessage(ValidationError, "personal queue"):
                    task.save(update_fields=tuple(fields))
                stored = self.Task._base_manager.get(pk=task.pk)
                self.assertIsNone(stored.queue_id)
                self.assertIsNone(stored.stage_id)
                self.assertIsNone(stored.cycle_id)
            outside = self.Task.objects.create(project=self.project, title="Ordinary work", queue=self.queue)
            outside.project = track
            with self.assertRaisesMessage(ValidationError, "personal queue"):
                outside.save(update_fields=("project",))
            self.assertEqual(self.Task._base_manager.get(pk=outside.pk).project_id, self.project.pk)

    def test_personal_queue_holders_and_publication(self):
        proposal, track = self.private_track()
        # A round team moderator is a manager through the live graph, not a copied list.
        with system_context(reason="fixtures.load"):
            team = apps.get_model("spaces", "Group").objects.create(name="Review team", owner=self.manager)
            apps.get_model("spaces", "Membership").objects.create(
                group=team,
                party=apps.get_model("parties", "Person")._base_manager.get(user=self.member),
                role="moderator",
                is_confirmed=True,
            )
            round = self.Round._base_manager.get(pk=self.round.pk)
            round.team = team
            round.save(update_fields=("team",))
        for holder in (self.asker, self.manager, self.member):
            queue = self.Queue.objects.provision_personal(holder)
            with self.subTest(holder=holder), system_context(reason="tests.proposals_work.personal"):
                task = self.Task.objects.create(project=track, title="Private work", queue=queue)
                self.assertEqual(task.queue_id, queue.pk)
        outsider_queue = self.Queue.objects.provision_personal(self.outsider)
        with system_context(reason="tests.proposals_work.outsider"), self.assertRaisesMessage(
            ValidationError, "personal queue"
        ):
            self.Task.objects.create(project=track, title="Must not escape", queue=outsider_queue)
        with actor_context(self.outsider), system_context(reason="tests.proposals_work.implicit_outsider"):
            with self.assertRaisesMessage(ValidationError, "personal queue"):
                self.Task.objects.create(project=track, title="Implicit personal queue must not escape")
        with actor_context(self.asker), system_context(reason="tests.proposals_work.implicit_responder"):
            task = self.Task.objects.create(project=track, title="Implicit responder queue")
            self.assertEqual(task.queue_id, self.Queue.objects.personal_for(self.asker).pk)
        with actor_context(self.manager):
            self.as_user(proposal, self.manager).publish_track()
        with system_context(reason="tests.proposals_work.published"):
            task = self.Task.objects.create(project=track, title="Published work", queue=self.queue)
            self.assertEqual(task.queue_id, self.queue.pk)

    def test_track_guard_preserves_partial_and_deferred_saves(self):
        _proposal, track = self.private_track()
        queue = self.Queue.objects.provision_personal(self.asker)
        with system_context(reason="tests.proposals_work.partial"):
            task = self.Task.objects.create(project=track, title="Private work", queue=queue)
            task.project = self.project  # Not included in this write.
            task.title = "Renamed"
            task.save(update_fields=("title",))
            stored = self.Task._base_manager.get(pk=task.pk)
            self.assertEqual(stored.queue_id, queue.pk)
            self.assertEqual(stored.project_id, track.pk)
            deferred = self.Task._base_manager.defer("project", "created_at").get(pk=task.pk)
            self.assertTrue({"project_id", "created_at"} <= deferred.get_deferred_fields())
            deferred.title = "Deferred rename"
            deferred.save()
            # Save hooks may load deferred dependencies; they must preserve their values.
            saved = self.Task._base_manager.get(pk=task.pk)
            self.assertEqual((saved.project_id, saved.queue_id), (track.pk, queue.pk))
            self.assertEqual(saved.created_at, stored.created_at)
            self.assertEqual(saved.title, "Deferred rename")


def test_proposals_work_manifest():
    addon = Path(__file__).resolve().parents[1]
    manifest = tomllib.loads((addon / "pyproject.toml").read_text())
    assert {Requirement(requirement).name for requirement in manifest["project"]["dependencies"]} >= {
        "angee-proposals", "angee-work", "angee-web",
    }
    assert "resources" not in manifest.get("tool", {}).get("angee", {})
    assert not tuple(addon.glob("permissions*.zed"))
    proposals = tomllib.loads((addon.parent / "proposals/pyproject.toml").read_text())
    assert "angee-work" not in {Requirement(value).name for value in proposals["project"]["dependencies"]}
    assert "work." not in (addon.parent / "proposals/models.py").read_text()

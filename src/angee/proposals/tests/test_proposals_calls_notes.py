"""Call briefs, sealed notes, and clarification messages use separate owners."""

from datetime import timedelta
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.core.management import call_command
from django.test import TransactionTestCase
from django.utils import timezone
from rebac import PermissionDenied, actor_context, system_context, to_subject_ref
from rebac.errors import MissingActorError

from angee.iam.testing import stable_user_factory as stable_user_factory

Call = apps.get_model("proposals", "Call")
Note = apps.get_model("proposals", "Note")
Round = apps.get_model("proposals", "Round")
Topic = apps.get_model("proposals", "Topic")
Project = apps.get_model("projects", "Project")
Task = apps.get_model("projects", "Task")
pytestmark = pytest.mark.django_db


def test_member_creates_call_and_guest_needs_a_grant_to_read(stable_user_factory: Any) -> None:
    owner = stable_user_factory("owner")
    guest = stable_user_factory("guest", audience="guest")
    with actor_context(owner):
        call = Call.objects.create_brief(name="Design proposals", body="A shared brief")
        topic = Topic.objects.create(call=call, key="scope", name="Scope")
    assert call.owner_id == owner.pk
    assert not Call.objects.with_actor(guest).filter(pk=call.pk).exists()
    assert not Topic.objects.with_actor(guest).filter(pk=topic.pk).exists()
    with system_context(reason="fixtures.load"):
        call.system_grant_record_access("viewer", guest)
    assert Call.objects.with_actor(guest).get(pk=call.pk).body == "A shared brief"
    assert Topic.objects.with_actor(guest).get(pk=topic.pk).name == "Scope"
    with actor_context(guest), pytest.raises(PermissionDenied):
        Call.objects.create_brief(name="Guest call")
    with actor_context(guest), pytest.raises(PermissionDenied):
        Topic.objects.create(call=call, key="other", name="Other")
    with system_context(reason="fixtures.load"):
        other = Call.objects.create(name="Another call", owner=owner)
        with pytest.raises(ValidationError, match="binding"):
            Topic._base_manager.filter(pk=topic.pk).update(call=other)


def test_round_provisioning_replays_its_call_and_topics(stable_user_factory: Any) -> None:
    owner = stable_user_factory("owner")
    guest = stable_user_factory("guest", audience="guest")
    now = timezone.now()
    template = {
        "name": "Review", "tracks": False,
        "last_call_at": now, "submission_deadline": now + timedelta(days=1),
        "topics": [{"key": "scope", "name": "Scope"}],
    }
    with actor_context(owner):
        project = Project.objects.create(title="Review")
        round = Round.objects.provision(project, template, owner, [])
        replay = Round.objects.provision(project, template, owner, [])
    assert replay.pk == round.pk and replay.call_id == round.call_id
    for row in (round, replay):
        assert not row.is_sudo()
        assert row.actor() == to_subject_ref(owner)
        with pytest.raises(PermissionDenied):
            row.with_actor(guest).require_access("write")
    assert list(Topic.system_queryset().filter(call_id=round.call_id).values_list("key", flat=True)) == ["scope"]
    with system_context(reason="tests.proposals.actorless"), pytest.raises(MissingActorError):
        Round.objects.provision(project, template, owner, [])
    with actor_context(guest), pytest.raises(PermissionDenied):
        Round.objects.provision(project, {**template, "name": "Guest review"}, guest, [])
    assert not Call.system_queryset().filter(name="Guest review").exists()


def test_notes_require_round_manage_for_creation_and_read(stable_user_factory: Any) -> None:
    manager, reader = stable_user_factory("manager"), stable_user_factory("reader")
    with system_context(reason="tests.note.round"):
        project = Project.objects.create(title="Project", owner=manager)
        round = Round.objects.create(
            name="Review", project=project, facilitator=manager,
            call=Call.objects.create(name="Review", owner=manager),
            last_call_at=timezone.now() + timedelta(days=1),
            submission_deadline=timezone.now() + timedelta(days=2),
        )
    with system_context(reason="fixtures.load"):
        round.system_grant_record_access("viewer", reader)
    with actor_context(manager):
        note = Note.objects.record(round, body="Internal comparison")
        assert Note.objects.get(pk=note.pk).body == "Internal comparison"
    assert not Note.objects.with_actor(reader).filter(pk=note.pk).exists()
    with actor_context(reader), pytest.raises(PermissionDenied):
        Note.objects.record(round, body="Not a manager")


def test_clarifications_are_call_chatter_messages(stable_user_factory: Any) -> None:
    owner = stable_user_factory("owner")
    with actor_context(owner):
        call = Call.objects.create_brief(name="Scope")
        before = Task.system_queryset().count()
        message = call.message_post("What is included?", idempotency_key="clarification-1")
        replay = call.message_post("What is included?", idempotency_key="clarification-1")
    assert message.pk == replay.pk
    assert Task.system_queryset().count() == before
    for field in ("clarification_round", "clarification_asker", "clarification_passed_at"):
        with pytest.raises(FieldDoesNotExist):
            Task._meta.get_field(field)


class CallWithWorkTests(TransactionTestCase):
    """The shared composed runner also installs Work without the proposal bridge."""

    __test__ = False

    def test_call_chatter_creates_no_work_task(self):
        call_command("rebac", "sync", verbosity=0)
        owner = get_user_model().objects.create_person_as_system(
            username="call-owner", email="call-owner@example.com", audience="member",
            reason="tests.proposals.work_owner",
        )
        with actor_context(owner):
            call = Call.objects.create_brief(name="Review")
            before = Task.system_queryset().count()
            message = call.message_post("Please clarify the scope.")
        self.assertIsNotNone(message.pk)
        self.assertEqual(Task.system_queryset().count(), before)
        self.assertIn("work", apps.app_configs)

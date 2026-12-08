"""Native Celery registration and delivery of scheduled decision reminders."""

from datetime import UTC, datetime

import pytest
from django.apps import apps
from django.conf import settings
from rebac import RelationshipTuple, to_object_ref, to_subject_ref, write_relationships

from angee.decisions import tasks as legacy_tasks
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.decisions.signals import decision_reminder_due
from angee.iam.testing import create_user
from angee.jobs.celery import app
from angee.knowledge.testing import vault_for

Decision = apps.get_model("decisions", "Decision")


def test_celery_discovers_the_task_and_composes_its_minute_schedule():
    app.autodiscover_tasks(force=True)
    name = "decisions.remind_due"
    task = app.tasks[name]
    from angee.decisions_celery.tasks import remind_due

    assert legacy_tasks.remind_due is remind_due
    assert task.name == remind_due.name == name
    assert settings.CELERY_BEAT_SCHEDULE[name] == {"task": name, "schedule": 60.0, "options": {"expires": 60}}
    with pytest.raises(AttributeError):
        getattr(legacy_tasks, "unknown_task")


@pytest.mark.django_db
def test_the_periodic_task_runs_the_sweep_at_its_instant():
    requester, reviewer = (create_user(name) for name in ("reminder-requester", "reminder-reviewer"))
    subject = vault_for(requester, name="Catering order")
    write_relationships([RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(reviewer))])
    question = Decision.objects.ask(
        DecisionRequest(
            kind="order_review",
            records=(subject,),
            assignees=(reviewer,),
            proposal=DecisionProposal(alternatives=[{"key": "confirm", "label": "Confirm", "outcome": "confirmed"}]),
            remind_after=datetime(2027, 1, 1, tzinfo=UTC),
        ),
        actor=requester,
    )
    reminders = []

    def collect(sender, decision, **kwargs):
        reminders.append(decision.pk)

    app.autodiscover_tasks(force=True)
    remind_due = app.tasks["decisions.remind_due"]
    decision_reminder_due.connect(collect, weak=False)
    try:
        assert remind_due(timestamp=int(datetime(2026, 12, 31, tzinfo=UTC).timestamp())) == 0
        assert remind_due(timestamp=int(datetime(2027, 1, 2, tzinfo=UTC).timestamp())) == 1
        assert reminders == [question.pk]
    finally:
        decision_reminder_due.disconnect(collect)

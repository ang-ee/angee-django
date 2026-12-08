"""Work tasks and record activities keep separate compiled model and chatter contracts."""

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.messaging.testing.chatter.models import ChatterDoc
from angee.provenance.context import changeset
from angee.provenance.testing import load_statement_sources

Task = apps.get_model("projects", "Task")
Activity = apps.get_model("projects", "Activity")
ActivityType = apps.get_model("projects", "ActivityType")
Thread = apps.get_model("messaging", "Thread")
Message = apps.get_model("messaging", "Message")
Follower = apps.get_model("messaging", "ThreadFollower")
Notification = apps.get_model("messaging", "ThreadNotification")
Queue = apps.get_model("work", "Queue")


@pytest.mark.django_db(transaction=True)
def test_activities_schedule_and_log_without_creating_work_tasks() -> None:
    load_statement_sources()
    with system_context(reason='tests.task.fixture'), changeset(fresh=True):
        ActivityType.objects.create(key='call', name='Call')
        user = get_user_model().objects.create_user(username='actor', audience='member')
        reader = get_user_model().objects.create_user(username='reader', audience='member')
        record = ChatterDoc(pk=1, title='Record')
        record.save()
        write_relationships([
            RelationshipTuple(to_object_ref(record), 'manager', to_subject_ref(user)),
            RelationshipTuple(to_object_ref(record), 'reader', to_subject_ref(reader)),
        ])
    with actor_context(user):
        record = ChatterDoc._base_manager.get(pk=1)
        user = get_user_model()._base_manager.get(username='actor')
        reader = get_user_model()._base_manager.get(username='reader')
        with actor_context(user), changeset(fresh=True):
            direct = Task.objects.create(
                title='Direct task', assignee_id=user.pk,
                created_by_id=user.pk)
            assert direct._state.db == direct.queue._state.db == direct.stage._state.db == 'default'
            assert direct.queue.created_by_id == user.pk
            invalid = Task._base_manager.get(pk=direct.pk)
            original_queue_cache = invalid.queue
            invalid.stage_id = -1
            with pytest.raises(ValidationError):
                invalid.save()
            assert invalid.queue is original_queue_cache
            queue = Queue._base_manager.get(pk=direct.queue_id)
            queue.default_estimate = 0
            queue.estimate_allow_zero = False
            with pytest.raises(ValidationError):
                queue.save()
            cached_task = Task(title='Cached queue task', queue=direct.queue,
                               assignee_id=user.pk)
            cached_task.save()
            assert cached_task._state.db == cached_task.queue._state.db == 'default'
            assert cached_task.number == direct.number + 1
            uncached_task = Task(title='Uncached queue task', queue_id=direct.queue_id,
                                 assignee_id=user.pk)
            uncached_task.save()
            assert uncached_task._state.db == uncached_task.queue._state.db == 'default'
            assert uncached_task.number == cached_task.number + 1
            task = Activity.objects.schedule(record, title='Scheduled task', assignee=user, activity_type='call')
            logged = Activity.objects.log(
                record, activity_type='call', occurred_on=timezone.localdate(), note='Exchange')
            assert logged.state == Activity.State.DONE
            task.complete(feedback='completion')
            task.complete(feedback='replayed completion')
            assert task.state == Activity.State.DONE
            follower = record.message_subscribe(user=reader)
            assert follower._state.db == 'default'
            assert record.message_is_follower(user=reader)
            message = record.message_system_post(
                body='note', message_type=None, subtype_key='note',
                recipient_user_ids=(reader.pk,), autofollow_author=True, idempotency_key='note')
            replay = record.message_system_post(
                body='note', message_type=None, subtype_key='note',
                recipient_user_ids=(reader.pk,), autofollow_author=True, idempotency_key='note')
            assert replay.pk == message.pk
            thread = Thread.objects.chatter_for(record)
            assert thread.kind == Thread.Kind.CHATTER
            assert thread.pk == message.thread_id == follower.thread_id
            assert thread.record_ref.model_label == ChatterDoc._meta.label
            assert thread.record_ref.public_id == record.sqid
        assert Task._base_manager.count() == 3
        assert Activity._base_manager.count() == 2
        assert Message._base_manager.filter(preview__contains='Call done').exists()
        assert Message._base_manager.filter(preview='note').count() == 1
        assert Notification._base_manager.filter(message=message, user=reader).count() == 1
        assert Follower._base_manager.filter(last_read_message=message).exists()

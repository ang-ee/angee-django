"""Message source contracts exercised on generated workflow and messaging models."""

from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.test import TransactionTestCase, override_settings
from rebac import actor_context, system_context
from rebac.roles import grant as grant_role

from angee.base.fields.implementation import impl_choices_enum
from angee.base.querysets import AngeeQuerySet, row_lock_paths
from angee.graphql.deletion import DeletePreview
from angee.graphql.schema import GraphQLSchemas
from angee.jobs.enqueue import celery_app
from angee.messaging.backends import ParsedMessage, ParsedPart
from angee.messaging.events import message_ingested
from angee.workflows import triggers
from angee.workflows.runner import runner
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import load_workflow, register_steps, run_until
from angee.workflows_messaging.sources import MessageIngested

Channel = apps.get_model("messaging.Channel")
Message = apps.get_model("messaging.Message")
Trigger = apps.get_model("workflows.Trigger")
TriggerEvent = apps.get_model("workflows.TriggerEvent")
WorkflowRun = apps.get_model("workflows.WorkflowRun")
StepRun = apps.get_model("workflows.StepRun")
StepWatch = apps.get_model("workflows.StepWatch")


class AcceptMessage(Step[None, None, None]):
    """A neutral admission target that needs no domain mapping."""

    key = "test_accept_message"

    def run(self, ctx):
        """Complete the admitted message."""
        return ctx.done()


class WatchMessage(Step[None, None, None]):
    """Observe the fixed message source without a generic post-save opt-in."""

    key = "test_watch_message"
    subject = "messaging.message"

    def run(self, ctx):
        """Finish after one committed source event resumes the parked body."""
        if ctx.state.get("watching"):
            return ctx.done()
        ctx.watch(ctx.subject_for_update())
        return ctx.wait(state={"watching": True})


class RefinedMessageIngested(MessageIngested):
    """A refinement of the message source registered under its own key."""

    key = "refined_message_ingested"


class MessageTriggerTests(TransactionTestCase):
    """Scope, actor loss, transactional emission and channel protection compose."""

    def setUp(self):
        """Use real owners, restoring registry overrides and transport after each test."""
        self.enterContext(patch.object(celery_app, "send_task"))
        self.enterContext(override_settings(ANGEE_WORKFLOW_SCHEDULER="angee.workflows.testing.scheduling.FakeScheduler"))
        self.enterContext(register_steps(AcceptMessage, WatchMessage))
        call_command("rebac", "sync", verbosity=0)
        with system_context(reason="fixtures.load"):
            self.admin = get_user_model().objects.create_user(username="message-trigger-admin", audience="member")
            grant_role(actor=self.admin, role="angee/role:admin")
            self.owner = get_user_model().objects.create_user(username="message-trigger-owner", audience="member")
            self.other = get_user_model().objects.create_user(username="message-trigger-other", audience="member")
        self.workflow = load_workflow(
            {"nodes": {"accept": {"step": AcceptMessage.key}}, "results": [{"from": "accept"}]},
            key="message-admission", name="Message review", actor=self.admin, subject_model="messaging.Message",
        )
        self.channel = self.make_channel("message-source")

    def make_channel(self, key, *, backend_class="manual"):
        """Create the native channel connection without external transport."""
        with system_context(reason="fixtures.load"):
            vendor = apps.get_model("integrate.Vendor").objects.create(slug=key, display_name=key)
            return Channel.objects.create(
                vendor=vendor, owner=self.owner, backend_class=backend_class, lifecycle="connected",
            )

    def trigger(self, *, channel=None, actor=None, enabled=True):
        """Create disabled configuration, then use the server-owned enable verb."""
        with actor_context(self.admin):
            trigger = Trigger.objects.create(
                workflow=self.workflow, source="message_ingested",
                channel=channel or self.channel,
            )
        return Trigger.objects.enable(trigger, actor=actor or self.admin) if enabled else trigger

    def ingest(self, key="message-source-record", **kwargs):
        """Use the actual ingest writer and its existing in-transaction event."""
        parsed = ParsedMessage(
            external_id=key, platform="email", subject="Review requested",
            body=ParsedPart(type="text/plain", role="body", text="Ready for review."),
        )
        with system_context(reason="fixtures.load"):
            return Message.objects.ingest([parsed], channel=self.channel, **kwargs)[0]

    def test_scope_records_only_matching_enabled_triggers(self):
        """Different channel and disabled configurations never acquire ledger rows."""
        scoped = self.trigger()
        self.trigger(channel=self.make_channel("other-channel"))
        self.trigger(enabled=False)
        message = self.ingest()
        self.assertEqual(set(TriggerEvent.system_queryset().values_list("trigger_id", flat=True)), {
            scoped.pk,
        })
        self.assertEqual(
            set(TriggerEvent.system_queryset().values_list("record_object_id", flat=True)), {message.pk},
        )

    def test_channel_grant_is_listable_and_disable_revokes_it(self):
        """Message read flows through the channel's direct reader grant."""
        trigger = self.trigger()
        grants = trigger.granted_relationships(actor=self.admin)
        self.assertEqual(len(grants), 1)
        self.assertEqual((grants[0].resource_type, grants[0].resource_id, grants[0].relation), (
            "integrate/integration", str(self.channel.pk), "viewer",
        ))
        message = self.ingest()
        self.assertTrue(Message.objects.with_actor(self.workflow.user).filter(pk=message.pk).exists())
        self.assertTrue(self.channel.with_actor(self.workflow.user).has_access("read"))
        self.assertTrue(self.channel.integration_ptr.with_actor(self.workflow.user).has_access("read"))
        Trigger.objects.disable(trigger, actor=self.admin)
        trigger.refresh_from_db()
        self.assertFalse(trigger.enabled)
        self.assertEqual(trigger.granted_relationships(actor=self.admin), ())
        trigger.channel = self.make_channel("replacement-grant-scope")
        trigger.with_actor(self.admin)
        with actor_context(self.admin):
            trigger.save(update_fields=("channel",))
        trigger.refresh_from_db()
        self.assertFalse(trigger.enabled)

    def test_grant_target_label_follows_the_readers_channel_scope(self):
        """Workflow viewers see the tuple, but only channel readers see its label."""
        trigger = self.trigger()
        self.workflow.with_actor(self.admin).grant_record_access("viewer", self.other)
        schema = GraphQLSchemas.from_discovery().build("console")
        query = """query($id: String!) {
          trigger_by_pk(id: $id) { grants { resource_type resource_id relation target_label } }
        }"""
        for actor, label in ((self.admin, self.channel.record_display_label), (self.other, None)):
            with actor_context(actor):
                result = schema.execute_sync(
                    query, variable_values={"id": trigger.sqid},
                    context_value=SimpleNamespace(request=SimpleNamespace(user=actor)),
                )
            self.assertIsNone(result.errors, result.errors)
            self.assertEqual(result.data["trigger_by_pk"]["grants"], [{
                "resource_type": "integrate/integration", "resource_id": str(self.channel.pk),
                "relation": "viewer", "target_label": label,
            }])

    def test_non_admin_enable_requires_channel_read(self):
        """Workflow write alone cannot scope a source to an unreadable channel."""
        self.workflow.with_actor(self.admin).grant_record_access("editor", self.other)
        trigger = self.trigger(enabled=False)
        with self.assertRaisesMessage(PermissionDenied, "channel"):
            Trigger.objects.enable(trigger, actor=self.other)
        trigger = Trigger.system_queryset().get(pk=trigger.pk)
        self.assertFalse(trigger.enabled)
        self.workflow.with_actor(self.admin).grant_record_access("editor", self.owner)
        trigger = Trigger.objects.enable(trigger, actor=self.owner)
        self.assertTrue(trigger.enabled)

    def test_channel_reader_cannot_delegate_source_access(self):
        """Reading a channel does not authorize granting its reader tuple."""
        self.workflow.with_actor(self.admin).grant_record_access("editor", self.other)
        self.channel.integration_ptr.with_actor(self.owner).grant_record_access("viewer", self.other)
        trigger = self.trigger(enabled=False)
        with self.assertRaisesMessage(PermissionDenied, "cannot grant"):
            Trigger.objects.enable(trigger, actor=self.other)
        self.assertFalse(Trigger.system_queryset().get(pk=trigger.pk).enabled)
        granted = Trigger.objects.enable(trigger, actor=self.admin)
        with self.assertRaisesMessage(PermissionDenied, "cannot grant"):
            Trigger.objects.revoke_grant(
                granted, actor=self.other, resource_type="integrate/integration",
                resource_id=str(self.channel.pk), relation="viewer",
            )
        self.assertTrue(Trigger.system_queryset().get(pk=trigger.pk).enabled)

    def test_unscoped_message_trigger_cannot_enable_without_a_grant_target(self):
        """A message trigger must name the channel its principal may read."""
        with actor_context(self.admin):
            trigger = Trigger.objects.create(workflow=self.workflow, source="message_ingested", channel=None)
        with self.assertRaisesMessage(ValidationError, "channel grant scope"):
            Trigger.objects.enable(trigger, actor=self.admin)
        self.assertFalse(Trigger.system_queryset().get(pk=trigger.pk).enabled)

    def test_a_system_only_channel_is_refused_as_a_source_before_any_grant(self):
        """An administrator reads the system channel, yet cannot make it a trigger's source."""
        system = self.make_channel("system-source", backend_class="system")
        trigger = self.trigger(channel=system, enabled=False)
        with self.assertRaises(ValidationError) as refused:
            Trigger.objects.enable(trigger, actor=self.admin)
        self.assertEqual(refused.exception.error_dict["channel"][0].code, "system_only")
        trigger = Trigger.system_queryset().get(pk=trigger.pk)
        self.assertFalse(trigger.enabled)
        self.assertEqual(trigger.granted_relationships(actor=self.admin), ())
        self.assertFalse(system.with_actor(self.workflow.user).has_access("read"))

    def test_admission_rechecks_channel_read_under_workflow_principal(self):
        """The standing channel grant survives a change in the enabler's reach."""
        self.workflow.with_actor(self.admin).grant_record_access("editor", self.owner)
        self.trigger(actor=self.owner)
        message = self.ingest()
        with system_context(reason="fixtures.load"):
            self.channel.owner = self.other
            self.channel.save(update_fields=("owner",))
        # Attribution does not retain read access after channel ownership moves.
        self.assertFalse(Message.objects.with_actor(self.owner).filter(pk=message.pk).exists())
        for event in TriggerEvent.system_queryset():
            self.assertTrue(Trigger.objects.admit(event))
            event.refresh_from_db()
            self.assertIsNotNone(event.admitted_at)
            self.assertFalse(event.rejection)
        self.assertEqual(WorkflowRun.system_queryset().get().run_as_id, self.workflow.user_id)

    def test_readable_channel_admits_once_for_non_admin(self):
        """The workflow principal owns the run and retained admission survives replays."""
        self.workflow.with_actor(self.admin).grant_record_access("editor", self.owner)
        trigger = self.trigger(actor=self.owner)
        message = self.ingest()
        event = TriggerEvent.system_queryset().get(trigger=trigger)
        self.assertTrue(Trigger.objects.admit(event))
        self.assertFalse(Trigger.objects.admit(event))
        message_ingested.send(sender=Message, instance=message)
        self.assertFalse(Trigger.objects.admit(event))
        run = WorkflowRun.system_queryset().get()
        self.assertEqual(run.run_as_id, self.workflow.user_id)
        self.assertEqual(run.trigger_event_id, event.pk)
        self.assertEqual(run.record_ref.public_id, message.sqid)
        self.assertEqual(run.origin, "trigger")

    def test_scope_edit_requires_a_new_enabler(self):
        """A co-editor cannot borrow the enabling user's authority for another scope."""
        self.workflow.with_actor(self.admin).grant_record_access("editor", self.owner)
        self.workflow.with_actor(self.admin).grant_record_access("editor", self.other)
        trigger = self.trigger(actor=self.owner)
        original_channel = trigger.channel_id
        replacement = self.make_channel("replacement-scope")
        trigger.channel = replacement
        trigger.with_actor(self.other)
        with actor_context(self.other), self.assertRaisesMessage(ValidationError, "Disable the trigger before editing"):
            trigger.save(update_fields=("channel",))
        trigger.refresh_from_db()
        self.assertTrue(trigger.enabled)
        self.assertEqual(trigger.channel_id, original_channel)
        trigger = Trigger.objects.disable(trigger, actor=self.other)
        trigger.with_actor(self.other)
        trigger.channel = replacement
        with actor_context(self.other):
            trigger.save(update_fields=("channel",))
        trigger = Trigger.objects.enable(trigger, actor=self.admin)
        self.assertTrue(trigger.enabled)
        self.assertEqual(trigger.channel_id, replacement.pk)

    def test_a_changed_channel_is_a_changed_rule_so_a_reapplied_row_disables_the_trigger(self):
        """The channel is the message source's scope field: the rule a resource load or an edit compares."""
        trigger = self.trigger()
        stored = Trigger.system_queryset().get(pk=trigger.pk)
        trigger.channel = self.make_channel("replacement-rule")
        self.assertTrue(trigger.changes_rule_of(stored))
        trigger.channel_id = stored.channel_id
        self.assertFalse(trigger.changes_rule_of(stored))

    def test_message_channel_binding_cannot_bypass_trigger_scope(self):
        """A pending message cannot move out of its declared channel binding."""
        trigger = self.trigger()
        message = self.ingest()
        with system_context(reason="fixtures.load"), self.assertRaisesRegex(ValidationError, "binding changes"):
            Message.objects.filter(pk=message.pk).update(channel=self.make_channel("moved-channel"))
        event = TriggerEvent.system_queryset().get()
        self.assertTrue(Trigger.objects.admit(event))
        event.refresh_from_db()
        self.assertEqual(event.rejection, "")
        trigger.refresh_from_db()
        self.assertTrue(trigger.enabled)
        later = self.ingest("message-after-rejection")
        later_event = TriggerEvent.system_queryset().get(record_object_id=later.pk)
        self.assertTrue(Trigger.objects.admit(later_event))
        self.assertEqual(WorkflowRun.system_queryset().count(), 2)

    def test_protection_and_preview_name_the_retaining_trigger(self):
        """Disabled scopes retain their channel; names respect trigger visibility."""
        trigger = self.trigger(enabled=False)
        message = self.ingest()
        with actor_context(self.admin):
            preview = DeletePreview.from_counts(
                self.channel, Channel.objects.inventory(self.channel), blockers=self.channel.purge_blockers(),
            )
            self.assertTrue(preview.has_blockers)
            self.assertEqual(preview.total_deleted_count, 0)
            self.assertEqual(preview.root.children[0].children[0].object_label, str(trigger))
            self.assertEqual(preview.root.children[0].children[0].object_id, trigger.sqid)
            with self.assertRaises(ProtectedError):
                Channel.objects.purge(self.channel)
        self.assertTrue(Message.system_queryset().filter(pk=message.pk).exists())
        self.assertTrue(Channel.system_queryset().filter(pk=self.channel.pk).exists())
        with actor_context(self.owner):
            hidden = DeletePreview.from_counts(self.channel, {}, blockers=self.channel.purge_blockers())
        self.assertTrue(hidden.has_blockers)
        self.assertTrue(all(leaf.object_id is None for group in hidden.root.children for leaf in group.children))
        self.assertNotIn(str(trigger), [leaf.object_label for group in hidden.root.children for leaf in group.children])
        schema = GraphQLSchemas.from_discovery().build("console")
        for confirm in (False, True):
            with actor_context(self.admin):
                result = schema.execute_sync(
                    """mutation($id: ID!, $confirm: Boolean!) {
                      channels_delete(id: $id, confirm: $confirm) {
                        has_blockers root { children { children { object_id object_label } } }
                      }
                    }""",
                    variable_values={"id": self.channel.sqid, "confirm": confirm},
                    context_value=SimpleNamespace(request=SimpleNamespace(user=self.admin)),
                )
            self.assertIsNone(result.errors, result.errors)
            result_preview = result.data["channels_delete"]
            self.assertTrue(result_preview["has_blockers"])
            self.assertEqual(result_preview["root"]["children"][0]["children"], [{
                "object_id": trigger.sqid, "object_label": str(trigger),
            }])
        self.assertTrue(Message.system_queryset().filter(pk=message.pk).exists())

    def test_explicit_bulk_write_notification_rearms_the_same_ledger(self):
        """Queryset writes notify through the native source signal inside the write."""
        self.trigger()
        message = self.ingest()
        changed = TriggerEvent.system_queryset().get().changed_at
        with system_context(reason="fixtures.load"), transaction.atomic():
            Message.objects.filter(pk=message.pk).update(status="failed")
            message.refresh_from_db()
            message_ingested.send(sender=Message, instance=message)
        self.assertGreater(TriggerEvent.system_queryset().get().changed_at, changed)

    def test_native_message_event_feeds_ledger_and_watches_in_one_transaction(self):
        """The fixed source wakes once after commit; a rolled-back event is inert."""
        self.trigger()
        message = self.ingest()
        workflow = load_workflow(
            {"nodes": {"observe": {"step": WatchMessage.key}}, "results": [{"from": "observe"}]},
            key="message-watch", actor=self.admin, subject_model="messaging.Message",
        )
        workflow.with_actor(self.admin).grant_record_access("commenter", self.owner)
        run = WorkflowRun.objects.start(workflow, actor=self.owner, subject=message)
        run_until(run)
        step = StepRun.system_queryset().get(run=run)
        self.assertEqual((step.status, step.waiting_kind), ("waiting", "record"))
        self.assertEqual(StepWatch.system_queryset().get(step_run=step).record_ref.public_id, message.sqid)
        changed = TriggerEvent.system_queryset().get().changed_at

        with self.assertRaisesMessage(ValueError, "rollback"), transaction.atomic():
            message_ingested.send(sender=Message, instance=message)
            raise ValueError("rollback")
        self.assertEqual(runner.wake_records(), 0)
        self.assertEqual(TriggerEvent.system_queryset().get().changed_at, changed)

        with transaction.atomic():
            message_ingested.send(sender=Message, instance=message)
        self.assertEqual(TriggerEvent.system_queryset().count(), 1)
        self.assertGreater(TriggerEvent.system_queryset().get().changed_at, changed)
        self.assertEqual(runner.wake_records(), 1)
        self.assertEqual(runner.wake_records(), 0)
        run_until(run)
        self.assertEqual(run.status, "succeeded")
        self.assertFalse(StepWatch.system_queryset().filter(step_run=step).exists())

    def test_refined_source_shares_the_one_capture_of_each_ingested_message(self):
        """Source capture locks and observes an ingested message once while both keys admit it."""
        registry = {
            **settings.ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES,
            RefinedMessageIngested.key: f"{__name__}.RefinedMessageIngested",
        }
        self.enterContext(override_settings(ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES=registry))
        self.enterContext(patch.object(
            Trigger._meta.get_field("source"), "choices_enum", impl_choices_enum(triggers.TriggerSource),
        ))
        base = self.trigger()
        with actor_context(self.admin):
            refined = Trigger.objects.create(
                workflow=self.workflow, source=RefinedMessageIngested.key, channel=self.channel,
            )
        refined = Trigger.objects.enable(refined, actor=self.admin)
        locked = []
        lock = AngeeQuerySet.select_for_update

        def count_lock(rows, **kwargs):
            if rows.model is Message and kwargs.get("no_key"):
                locked.append(kwargs)
            return lock(rows, **kwargs)

        with (
            patch.object(AngeeQuerySet, "select_for_update", count_lock),
            patch.object(StepWatch.objects, "record_changes") as observed,
        ):
            self.ingest()
        # Source capture requests a no-key lock. Part writes check the original author's proof under a full lock.
        self.assertEqual(locked, [{"no_key": True, "of": row_lock_paths(Message)}])
        self.assertEqual(observed.call_count, 1)
        events = TriggerEvent.system_queryset().order_by("trigger_id")
        self.assertEqual([event.trigger_id for event in events], [base.pk, refined.pk])
        for event in events:
            self.assertTrue(Trigger.objects.admit(event))
        self.assertEqual(WorkflowRun.system_queryset().count(), 2)

    def test_live_signal_rolls_back_and_historical_replay_stays_silent(self):
        """Capture follows message commits and the messaging owner's replay rules."""
        self.trigger()
        with self.assertRaisesMessage(ValueError, "rollback"), transaction.atomic():
            self.ingest("rolled-back-message")
            self.assertEqual(TriggerEvent.system_queryset().count(), 1)
            raise ValueError("rollback")
        self.assertFalse(TriggerEvent.system_queryset().exists())
        self.ingest("historical-message", historical=True)
        self.assertFalse(TriggerEvent.system_queryset().exists())
        self.ingest()
        changed = TriggerEvent.system_queryset().get().changed_at
        self.ingest()
        self.assertEqual(TriggerEvent.system_queryset().get().changed_at, changed)

    def test_channel_scope_resource_composes_relation_write_filter_and_read(self):
        """The satellite's field declaration extends the canonical resource input."""
        schema = GraphQLSchemas.from_discovery().build("console")
        condition = {"channel": {"_eq": str(self.channel.sqid)}}
        query = """mutation($workflow: ID!, $channel: ID!, $condition: JSON!) {
          insert_trigger_one(object: {
            workflow: $workflow, channel: $channel, source: "message_ingested", condition: $condition
          }) {
            id channel { id }
          }
        }"""
        with actor_context(self.admin):
            result = schema.execute_sync(
                query, variable_values={
                    "workflow": self.workflow.sqid, "channel": self.channel.sqid, "condition": condition,
                },
                context_value=SimpleNamespace(request=SimpleNamespace(user=self.admin)),
            )
        self.assertIsNone(result.errors, result.errors)
        self.assertEqual(result.data["insert_trigger_one"]["channel"]["id"], self.channel.sqid)
        trigger_id = result.data["insert_trigger_one"]["id"]
        trigger = Trigger.objects.with_actor(self.admin).get(sqid=trigger_id)
        self.assertEqual(trigger.condition, condition)
        with actor_context(self.admin):
            filtered = schema.execute_sync(
                """query($channel: String!) {
                  trigger(where: {channel: {_eq: $channel}}) { id channel { id } }
                }""",
                variable_values={"channel": self.channel.sqid},
                context_value=SimpleNamespace(request=SimpleNamespace(user=self.admin)),
            )
        self.assertIsNone(filtered.errors, filtered.errors)
        self.assertEqual(filtered.data["trigger"], [{"id": trigger_id, "channel": {"id": self.channel.sqid}}])
        self.workflow.with_actor(self.admin).grant_record_access("viewer", self.other)
        with actor_context(self.other):
            hidden = schema.execute_sync(
                "query($id: String!) { trigger_by_pk(id: $id) { id channel { id } } }",
                variable_values={"id": trigger_id},
                context_value=SimpleNamespace(request=SimpleNamespace(user=self.other)),
            )
        self.assertIsNone(hidden.errors, hidden.errors)
        self.assertEqual(hidden.data["trigger_by_pk"], {"id": trigger_id, "channel": {"id": self.channel.sqid}})
        Trigger.objects.enable(trigger, actor=self.admin)
        message = self.ingest()
        self.assertEqual(Trigger.objects.drain(), 1)
        event = TriggerEvent.system_queryset().get(trigger=trigger)
        self.assertTrue(event.admitted_at)
        self.assertEqual(event.record_object_id, message.pk)

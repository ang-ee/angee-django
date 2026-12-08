"""Translate messaging's native event into workflow admission and watch changes."""

from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from rebac import PermissionDenied, to_object_ref

from angee.messaging.events import message_ingested
from angee.workflows.triggers import TriggerGrantTarget, TriggerSource


class MessageIngested(TriggerSource):
    """Admit messages from one readable, explicitly granted channel."""

    key = "message_ingested"
    label = "Message ingested"
    model_label = "messaging.Message"
    scope_fields = ("channel",)

    @classmethod
    def grant_targets(cls, trigger: Any) -> tuple[TriggerGrantTarget, ...]:
        """Grant viewer access on the Integration that owns the source channel's policy."""
        trigger.require_channel_id()
        integration = trigger.channel.integration_ptr
        return (TriggerGrantTarget(
            to_object_ref(integration), "viewer", type(integration).record_access_permission("viewer"),
        ),)

    @classmethod
    def matching_triggers(cls, queryset: Any, record: Any) -> Any:
        """Write no ledger row for a message outside an authored channel scope."""
        return queryset.filter(channel_id=record.channel_id)

    @classmethod
    def check_access(cls, trigger: Any, actor: Any, record: Any = None) -> None:
        """Check the channel when enabling and recheck current scope on admission.

        A channel the actor cannot read is refused as such; a readable system-only
        one (``Channel.system_only``, the system channel) is refused under
        ``channel``, before any grant.
        """
        channel_id = trigger.require_channel_id()
        if record is not None:
            if record.channel_id != channel_id:
                raise PermissionDenied("The message no longer belongs to the trigger's channel.")
        visible = apps.get_model("messaging", "Channel").objects.with_actor(actor).with_action("read")
        channel = visible.filter(pk=channel_id).first()
        if channel is None:
            subject = "The enabling user" if record is None else "The workflow principal"
            raise PermissionDenied(f"{subject} cannot read the channel.")
        if channel.system_only:
            raise ValidationError({"channel": ValidationError(
                "The system channel is never a trigger source.", code="system_only",
            )})

    @classmethod
    def connect(cls) -> None:
        """Connect once during the source registry's ready lifecycle."""
        message_ingested.connect(cls.record, dispatch_uid="workflows.message_ingested", weak=False)

    @classmethod
    def record(cls, sender: Any, instance: Any, **kwargs: Any) -> None:
        """Share durable source capture inside the message owner's transaction."""
        cls.dispatch(sender, instance)

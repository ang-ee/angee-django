"""Public event seams emitted by messaging write owners."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.apps import apps
from django.dispatch import Signal
from rebac import system_context

if TYPE_CHECKING:
    from angee.messaging.models import ThreadedModelMixin

message_ingested = Signal()
"""Sent inside the landing transaction for each new message activity.

Receivers get ``sender`` (the concrete Message model) and ``instance``. A
provider replay whose row and thread are unchanged emits nothing; a newly
created internal/external message, or an existing provider message newly moved
onto a thread, emits once. Composition addons may react transactionally without
being named by messaging.
"""


def end_unreadable_follows(*, instance: ThreadedModelMixin, **_kwargs: object) -> None:
    """End record follows synchronously after the access owner revokes a grant."""

    apps.get_model("messaging", "ThreadFollower").objects.end_unreadable_for_record(
        instance,
    )


def claim_channel_addresses(*, instance: Any, **_kwargs: object) -> None:
    """Claim a channel's account handles for its owner once its connection discovery commits.

    Integrate sends ``discovery_finished`` after the discovery transaction commits,
    so a parties failure never rolls back the connection; a non-channel
    integration claims nothing (``Channel.claim_own_addresses``).
    """

    with system_context(reason="messaging.channel.discovery_finished"):
        channel = apps.get_model("messaging", "Channel")._base_manager.filter(pk=instance.pk).first()
        if channel is not None:
            channel.claim_own_addresses()

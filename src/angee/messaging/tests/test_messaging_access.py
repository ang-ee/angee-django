"""Message visibility inherited from user-owned channels."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.core.exceptions import ObjectDoesNotExist
from rebac import (
    PermissionDenied,
    actor_context,
    system_context,
)

Channel = apps.get_model("messaging", "Channel")
Message = apps.get_model("messaging", "Message")
Tag = apps.get_model("tags", "Tag")
TagAssignment = apps.get_model("tags", "TagAssignment")
Vendor = apps.get_model("integrate", "Vendor")


def test_tag_attachment_requires_write_on_the_conversation(db: str) -> None:
    """Conversation writers tag active messages; viewers and hidden targets are refused."""

    del db
    with system_context(reason="tests.messaging.annotation_setup"):
        users = apps.get_model("iam", "User").objects
        owner = users.create_user(audience="member", username="annotation-owner")
        annotator = users.create_user(audience="member", username="annotation-worker", kind="service")
        vendor = Vendor.objects.create(slug="annotation-access", display_name="Annotation access")
        channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        other_channel = Channel.objects.create(vendor=vendor, owner=owner, backend_class="manual")
        message = Message.objects.create(channel=channel)
        hidden = Message.objects.create(channel=channel, is_trashed=True)
        unrelated = Message.objects.create(channel=other_channel)
        tag = Tag.objects.create(name="Review needed")
    channel.integration_ptr.with_actor(owner).grant_record_access("viewer", annotator)
    with actor_context(annotator), pytest.raises(PermissionDenied):
        TagAssignment.objects.attach("messaging/message", message.sqid, [tag.sqid])
    channel.integration_ptr.with_actor(owner).grant_record_access("editor", annotator)
    with actor_context(annotator):
        assert len(TagAssignment.objects.attach("messaging/message", message.sqid, [tag.sqid])) == 1
        assert TagAssignment.objects.detach("messaging/message", message.sqid, [tag.sqid]) == 1
        with pytest.raises(ObjectDoesNotExist, match="tag target not found"):
            TagAssignment.objects.attach("messaging/message", hidden.sqid, [tag.sqid])
        with pytest.raises(ObjectDoesNotExist):
            TagAssignment.objects.attach("messaging/message", unrelated.sqid, [tag.sqid])
    channel.integration_ptr.with_actor(owner).revoke_record_access("editor", annotator)
    with actor_context(annotator), pytest.raises(PermissionDenied):
        TagAssignment.objects.attach("messaging/message", message.sqid, [tag.sqid])

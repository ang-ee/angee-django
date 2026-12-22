"""An account merge moves the merged account's inbox to the account kept."""

from typing import Any

from django.apps import apps
from django.utils import timezone
from rebac import actor_context, system_context

from angee.iam.testing import create_platform_admin
from angee.messaging.testing.campaign import make_user
from angee.messaging.testing.chatter.models import ChatterDoc

Message = apps.get_model("messaging", "Message")
Thread = apps.get_model("messaging", "Thread")
ThreadNotification = apps.get_model("messaging", "ThreadNotification")


def test_an_account_merge_moves_its_inbox_and_keeps_one_item_per_message(db: Any) -> None:
    """An item only the merged account had moves; one told to both stays one, read if either read it."""

    kept, merged = make_user("inbox-kept"), make_user("inbox-merged")
    read = timezone.now()
    with system_context(reason="test.messaging.account_merge"):
        chatter = Thread.objects.ensure_chatter(ChatterDoc.objects.create(title="Merge inbox"))
        shared, own = Message.objects.create(thread=chatter), Message.objects.create(thread=chatter)
        kept_shared = ThreadNotification.objects.create(message=shared, thread=chatter, user=kept)
        ThreadNotification.objects.create(message=shared, thread=chatter, user=merged, read_at=read)
        moved = ThreadNotification.objects.create(message=own, thread=chatter, user=merged)
    admin = create_platform_admin("inbox-merge-admin")

    with actor_context(admin):
        kept.with_actor(admin).merge(records=[merged.public_id])

    items = ThreadNotification._base_manager.filter(message__in=(shared, own))
    assert sorted(items.values_list("pk", "user_id")) == sorted([(kept_shared.pk, kept.pk), (moved.pk, kept.pk)])
    assert items.get(pk=kept_shared.pk).read_at == read

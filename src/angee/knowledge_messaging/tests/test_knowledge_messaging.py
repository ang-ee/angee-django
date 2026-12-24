"""A page's comment thread: the page's own permissions admit it, and it follows the page into the trash."""

from __future__ import annotations

import pytest
from django.apps import apps
from rebac import PermissionDenied, actor_context

from angee.base.testing.permissions import grant_test_relation
from angee.iam.testing import create_user
from angee.knowledge.testing import assert_page_trash_gates, vault_for

Message = apps.get_model("messaging", "Message")
Page = apps.get_model("knowledge", "Page")
Thread = apps.get_model("messaging", "Thread")

pytestmark = pytest.mark.django_db


def test_a_page_commenter_posts_and_its_readers_read_but_do_not_post(db: None) -> None:
    """Posting takes the page's ``comment``; reading its ``read``; an outsider sees neither."""

    owner = create_user("page-thread-owner")
    commenter, reader, outsider = (create_user(f"page-thread-{name}") for name in ("commenter", "reader", "outsider"))
    vault = vault_for(owner)
    with actor_context(owner):
        page = Page.objects.create_in(vault, title="Plan", body="Draft")
    grant_test_relation(vault, "commenter", commenter)
    grant_test_relation(vault, "viewer", reader)

    with actor_context(commenter):
        message = page.as_user(commenter).message_post("Looks right.")
    assert message.thread_id == Thread.objects.chatter_for(page).pk
    with actor_context(reader):
        assert Message.objects.filter(pk=message.pk).exists()
        with pytest.raises(PermissionDenied):
            page.as_user(reader).message_post("Me too.")
    with actor_context(outsider):
        assert not Message.objects.filter(pk=message.pk).exists()


@pytest.mark.parametrize("grant_on", ["vault", "ancestor", "page"])
def test_a_pages_comment_thread_follows_the_page_into_the_trash_and_back(
    db: None, subtests: pytest.Subtests, grant_on: str,
) -> None:
    """Trash withholds the thread from all but the page's managers; restore gives each seat its rights back."""

    owner = create_user("page-trash-owner")
    seats = {role: create_user(f"page-trash-{role}") for role in ("commenter", "editor", "manager")}
    vault = vault_for(owner)
    with actor_context(owner):
        ancestor = Page.objects.create_in(vault, title="Folder", kind=Page.PageKind.FOLDER)
        page = Page.objects.create_in(vault, title="Page", parent=ancestor, body="Original")
        target = {"vault": vault, "ancestor": ancestor, "page": page}[grant_on]
        for role, actor in seats.items():
            grant_test_relation(target, role, actor)
        thread = Thread.objects.ensure_chatter(page)

    assert_page_trash_gates(page, thread, seats, subtests)

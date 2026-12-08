"""Messaging campaign fixtures on the suite's canonical source compositions."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import system_context

from angee.base.signals import mute_changes
from angee.base.testing.permissions import grant_test_relation as grant

__all__ = ["add_member", "audience_record", "comment_record", "fanout", "grant", "make_user"]


def make_user(name):
    """Create accounts without password hashing or transport work."""
    with system_context(reason="test.messaging.campaign.account"):
        return get_user_model().objects.create_user(username=f"{name}-{uuid4().hex}", audience="member")


@pytest.fixture
def audience_record(db):
    """Exercise declarations on existing project columns and tables.

    This test-owned donor names ``team`` and ``lead`` solely to exercise messaging's
    extension contract; it does not stand in for the unmerged task-assignee owner.
    All membership, identity, permissions, and delivery behavior stays real.
    """
    Project = apps.get_model("projects", "Project")
    Party = apps.get_model("parties", "Party")
    Group = apps.get_model("spaces", "Group")
    ThreadAttachment = apps.get_model("messaging", "ThreadAttachment")
    with system_context(reason="test.messaging.campaign.audience"), mute_changes():
        author = make_user("audience-author")
        recipient = make_user("audience-recipient")
        party = Party.objects.for_user(recipient)
        team = Group.objects.create(name="Campaign team", slug="campaign-team")
        record = Project.objects.create(title="Campaign record", team=team, created_by=author)
        attachment = ThreadAttachment.objects.ensure_for_record(record)
    return SimpleNamespace(author=author, recipient=recipient, party=party, team=team,
                           record=record, attachment=attachment)


def add_member(case, *, policy="inbox", **values):
    """Use the live spaces roster; no follower mirror is created."""
    Membership = apps.get_model("spaces", "Membership")
    with system_context(reason="fixtures.load"):
        return Membership.objects.create(group=case.team, party=case.party, is_confirmed=True,
                                         notification_policy=policy, **values)


def fanout(case, *, direct=False):
    """Create one message and call the same delivery owner as posting."""
    Message = apps.get_model("messaging", "Message")
    ThreadNotification = apps.get_model("messaging", "ThreadNotification")
    with system_context(reason="test.messaging.campaign.fanout"), mute_changes():
        message = Message.objects.create(thread=case.attachment.thread, message_type="comment",
                                         direction="internal", created_by=case.author)
        ThreadNotification.objects.fanout_for_message(
            message, attachment=case.attachment, created_by_id=case.author.pk,
            recipient_user_ids=(case.recipient.pk,) if direct else (),
        )
    return message


@pytest.fixture
def comment_record(db, monkeypatch):
    """A real REBAC record with read-only commenters and separate writers."""
    ChatterDoc = apps.get_model("chatterdemo", "ChatterDoc")
    monkeypatch.setattr(ChatterDoc, "thread_post_access", "read")
    with system_context(reason="test.messaging.campaign.comment"), mute_changes():
        author = make_user("comment-author")
        peer = make_user("comment-peer")
        writer = make_user("comment-writer")
        outsider = make_user("comment-outsider")
        record = ChatterDoc.objects.create(title="Comment contract")
    grant(record, "reader", author)
    grant(record, "reader", peer)
    grant(record, "writer", writer)
    return SimpleNamespace(record=record, author=author, peer=peer, writer=writer, outsider=outsider)

"""Chatter follower state follows its record's authorization."""

import pytest
from django.apps import apps
from rebac import (
    PermissionDenied,
    RelationshipTuple,
    backend,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)

from angee.messaging.testing.chatter.models import ChatterDoc

Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
Project = apps.get_model("projects", "Project")
ThreadFollower = apps.get_model("messaging", "ThreadFollower")


def test_accountless_party_can_follow_without_read(db: None) -> None:
    """An external delivery route is outside the person-account read rule."""

    del db
    with system_context(reason="tests.people.external_follow"):
        record = ChatterDoc.objects.create(title="External delivery")
        party = Party.objects.create(display_name="External")
        record.message_subscribe(party=party)
        assert record.message_is_follower(party=party)


def test_follow_requires_read_and_revoking_read_ends_follow(db: None) -> None:
    """Following is notification state; removing it leaves access untouched."""

    del db
    users = apps.get_model("iam", "User")
    with system_context(reason="tests.people.follow_read"):
        reader = users.objects.create_user(audience="member", username="follow-reader", kind="person")
        outsider = users.objects.create_user(audience="member", username="follow-outsider", kind="person")
        record = ChatterDoc.objects.create(title="Readable conversation")
        grant = RelationshipTuple(to_object_ref(record), "reader", to_subject_ref(reader))
        write_relationships([grant])
        with pytest.raises(PermissionDenied, match="read access"):
            record.message_subscribe(user=outsider)
        assert not Person._base_manager.filter(user=outsider).exists()
        record.message_subscribe(user=reader)
        assert record.message_is_follower(user=reader)
        assert record.message_unsubscribe(user=reader)
        assert backend().check_access(
            subject=to_subject_ref(reader), action="read", resource=to_object_ref(record),
        ).allowed
        record.message_subscribe(user=reader)
        delete_relationship(grant)
        ThreadFollower.objects.end_unreadable_for_record(record)
        assert list(ThreadFollower.objects.for_record(record)) == []
        assert not record.message_is_follower(user=reader)


def test_direct_revoke_ends_unreadable_follow(db: None) -> None:
    """The record's revoke verb ends a follow in its own transaction."""


    del db
    users = apps.get_model("iam", "User")
    with system_context(reason="tests.people.direct_revoke"):
        reader = users.objects.create_user(audience="member", username="share-follow-reader", kind="person")
        record = Project.objects.create(title="Shared project")
        record.grant_record_access("viewer", reader)
        record.message_subscribe(user=reader)
        assert record.message_is_follower(user=reader)
        record.revoke_record_access("viewer", reader)
        assert not record.message_is_follower(user=reader)


def test_post_skips_nonreader_recipient_autofollow(db: None) -> None:
    """Direct delivery does not turn a nonreading person into a follower."""


    del db
    users = apps.get_model("iam", "User")
    with system_context(reason="tests.people.autofollow_skip"):
        recipient = users.objects.create_user(audience="member", username="unreadable-recipient", kind="person")
        record = ChatterDoc.objects.create(title="Direct delivery")
        record.message_post("Please review", recipient_user_ids=(recipient.pk,), autofollow_recipients=True)
        assert not record.message_is_follower(user=recipient)
        assert not Person._base_manager.filter(user=recipient).exists()

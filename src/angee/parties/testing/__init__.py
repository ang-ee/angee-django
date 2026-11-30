"""Reusable setup for contacts imported through a real directory."""

from typing import Any

from django.apps import apps as django_apps


def existing_contact(creator: Any, *, email: str = "ada@example.com", **fields: Any) -> tuple[Any, Any]:
    """A person ``creator`` owns, holding ``email`` by a rule at full confidence, as another importer mints one."""

    person_model = django_apps.get_model("parties", "Person")
    handle_model = django_apps.get_model("parties", "Handle")
    party_model = django_apps.get_model("parties", "Party")
    person = person_model.objects.create(display_name="Ada (existing)", created_by=creator, **fields)
    handle = handle_model.objects.upsert(platform="email", value=email, created_by_id=creator.pk)
    rule = party_model.objects.rule_source("source_sender")
    party_model.objects.assert_handle(person, handle, asserted_by=rule, confidence=1.0)
    handle.refresh_from_db()
    assert handle.party_id == person.pk
    return person, handle

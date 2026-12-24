"""A directory mapping writes a source's text about a person as a note in their folder of the people vault."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import pytest
from django.apps import apps

from angee.parties.backends import MAPPINGS, DirectoryMapping
from angee.parties.tests.test_parties_directory_backend import _ADA, Pull, PullDirectoryBackend
from angee.parties.tests.test_parties_directory_backend import pull as pull
from angee.parties.tests.test_parties_directory_mapping import _checked, _person, _register
from angee.parties_knowledge.models import PEOPLE_VAULT

MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
RecordBinding = apps.get_model("knowledge", "RecordBinding")
RecordLink = apps.get_model("integrate", "RecordLink")
Resource = apps.get_model("resources", "Resource")
Vault = apps.get_model("knowledge", "Vault")

pytestmark = pytest.mark.django_db(transaction=True)


class RememberMapping(DirectoryMapping):
    """A source's free text about a person, written as a note in their folder of the people vault."""

    key = "remember"
    backend = PullDirectoryBackend.key
    fields = ("remember",)

    def project(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return {"remember": str(row.get("remember") or "")}

    def apply_record(self, person: Any, values: Mapping[str, Any], *, link: Any) -> None:
        person.write_sourced_page(
            vault=Vault.objects.for_resource(PEOPLE_VAULT),
            role="remember",
            folder_title=f"{person.display_name} ({person.sqid})",
            title=f"{person.display_name}: remember ({person.sqid})",
            body=values["remember"],
            written=self.applied(link).get("remember"),
        )


def test_a_mapping_writes_a_sourced_note_that_follows_the_source_until_a_person_edits_it(
    pull: Pull, settings: Any
) -> None:
    """The link remembers what the mapping last wrote; an edited note keeps its text and the newer one below."""

    Resource.objects.load_addons((apps.get_app_config("parties_knowledge"),), tiers=[Resource.Tier.INSTALL])
    pull.source.fields["ada"] = {"remember": "Prefers tea."}
    assert _checked(settings, RememberMapping) == []
    pull.reopen()
    pull.sync()
    person = _person(pull, "ada")

    def note() -> Any:
        (binding,) = RecordBinding.objects.for_record(person, role="remember")
        return MarkdownPage.objects.get(pk=binding.page_id)

    assert note().body == "Prefers tea."
    revisions = MarkdownPage.history.filter(id=note().pk).count()
    pull.source.changed.update(pull.source.contacts)
    assert pull.sync().count == 0
    pull.source.put("ada", replace(_ADA, notes="Moved"), fields={"remember": "Prefers tea."})
    assert pull.sync().count == 1
    assert MarkdownPage.history.filter(id=note().pk).count() == revisions

    pull.source.put("ada", _ADA, fields={"remember": "Prefers green tea."})
    pull.sync()
    assert note().body == "Prefers green tea."

    MarkdownPage.objects.write_body(note(), "Prefers green tea. Ask about the garden.")
    pull.source.put("ada", _ADA, fields={"remember": "Prefers coffee."})
    assert pull.sync().count == 1
    assert note().body.startswith("Prefers green tea. Ask about the garden.")
    assert "> Prefers coffee." in note().body
    history = RecordLink.history.filter(id=pull.link("ada").pk).values_list("source_payload", flat=True)
    assert any(payload[MAPPINGS]["remember"]["remember"] == "Prefers coffee." for payload in history if payload)

    # The note stays when the mapping goes.
    _register(settings)
    pull.reopen()
    pull.sync()
    assert note().body.startswith("Prefers green tea. Ask about the garden.")

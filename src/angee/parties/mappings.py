"""Configured pull mappings into the native Party contact and claim owners."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast, override

from django.apps import apps
from import_export.fields import Field
from pydantic import BaseModel, ConfigDict
from pydantic import Field as ConfigField
from rebac.resources import model_resource_type

from angee.base.email_addresses import ADDRESS_WHITESPACE
from angee.base.lineage import concrete_child
from angee.base.serialization import canonical_json_sha256
from angee.integrate.mappings import FieldMapping, MappingProjection, ReplicaPartition
from angee.parties.backends import ParsedContact, ParsedOrganization

if TYPE_CHECKING:
    from django.db.models import Model

    from angee.integrate.models import Integration, RecordLink

type PartyKind = Literal["person", "organization"]


class PartyMappingConfig(BaseModel):
    """Decide kind by record key or configured choice, and attach existing tags."""

    model_config = ConfigDict(extra="forbid")

    default_kind: PartyKind = "person"
    kind_by_key: dict[str, PartyKind] = ConfigField(default_factory=dict)
    kind_by_option: dict[str, PartyKind] = ConfigField(default_factory=dict)
    company_source: ReplicaPartition | None = None
    tags: list[str] = ConfigField(default_factory=list)
    option_tags: dict[str, str] = ConfigField(default_factory=dict)


_PARTY_TEXT_FIELDS = (
    "display_name", "given_name", "family_name", "legal_name", "domain",
    "notes", "position", "role", "birthday", "occupation", "source_users", "source_login",
)
_CONTACT_SLOTS = {
    "email": ("", True),
    "work_email": ("work", True),
    "personal_email": ("home", False),
    "phone": ("", True),
    "work_phone": ("work", True),
    "personal_phone": ("home", False),
}
_CHOICE_FIELDS = ("kind_options", "groups", "party_groups", "services", "role_type")
_NOTE_FIELDS = (
    ("location", "Location"),
    ("website", "Website"),
    ("working_hours", "Working hours"),
    ("work_preferences", "Work preferences"),
)
_ORGANIZATION_NOTES = (
    ("organization_description", "Service description"),
    ("company", "Company"),
)


class PartyFieldMapping(FieldMapping):
    """Land one pull replica on a stable Person or Organization through Parties.

    A ``location`` the address owner reads (``AddressManager.from_text``) is also
    the replica's address; its line stays in the notes either way.
    """

    key = "party"
    version = 4
    target_model = "parties.Party"
    config_model = PartyMappingConfig
    fields: ClassVar[dict[str, Field]] = {
        slot: Field(column_name=slot)
        for slot in (
            *_PARTY_TEXT_FIELDS, *_CONTACT_SLOTS, *_CHOICE_FIELDS, "company_relation",
            *(name for name, _label in (*_NOTE_FIELDS, *_ORGANIZATION_NOTES)), "active_provider",
        )
    }
    required_fields = frozenset({"display_name"})

    @staticmethod
    def _kind(
        config: PartyMappingConfig, external_key: str, choices: list[Mapping[str, str]],
    ) -> PartyKind:
        if external_key in config.kind_by_key:
            return config.kind_by_key[external_key]
        kinds = {config.kind_by_option[x["id"]] for x in choices if x["id"] in config.kind_by_option}
        if len(kinds) > 1:
            raise ValueError("The mapped source options specify conflicting Party kinds.")
        return next(iter(kinds), config.default_kind)

    @staticmethod
    def _notes(row: Mapping[str, Any], kind: PartyKind) -> str | None:
        """Compose supplied contact text; an unbound aspect has no source stance."""
        labels = (*_ORGANIZATION_NOTES, *_NOTE_FIELDS) if kind == "organization" else _NOTE_FIELDS
        if not any(slot in row for slot in ("notes", "active_provider", *(name for name, _ in labels))):
            return None
        notes = row.get("notes")
        if notes is not None and not isinstance(notes, str):
            raise ValueError("A Party notes input must contain text.")
        parts = [notes] if notes else []
        for name, label in labels:
            if (value := row.get(name)) is None:
                continue
            if not isinstance(value, str):
                raise ValueError("A Party notes input must contain text.")
            if value.strip():
                parts.append(f"{label}: {value}")
        if (active := row.get("active_provider")) is not None:
            if not isinstance(active, bool):
                raise ValueError("A Party active provider input must be a boolean.")
            parts.append(f"Active provider: {'Yes' if active else 'No'}")
        return "\n\n".join(parts)

    @override
    def project(
        self, row: Mapping[str, Any], *, integration: Integration, external_key: str, config: BaseModel | None,
    ) -> MappingProjection:
        config = cast(PartyMappingConfig, config)
        options = {}
        for slot in _CHOICE_FIELDS:
            value = row.get(slot)
            if value is None:
                continue
            choices = value if isinstance(value, list) else [value]
            if any(not isinstance(choice, Mapping) or not isinstance(choice.get("id"), str) for choice in choices):
                raise ValueError("A Party choice input must include its stable option ID.")
            options[slot] = choices
        kind = self._kind(config, external_key, options.get("kind_options", []))
        tags = set(config.tags)
        tags.update(
            config.option_tags[x["id"]] for items in options.values() for x in items
            if x["id"] in config.option_tags
        )
        values = {**row, "kind": kind, "tags": sorted(tags)}
        if (notes := self._notes(row, kind)) is not None:
            values["notes"] = notes
        if "company_relation" not in row or kind != "person":
            return MappingProjection(values)
        keys = ReplicaPartition.relation_keys(row["company_relation"])
        company = self._company(integration, config.company_source, keys[0]) if len(keys) == 1 else None
        employer = company.pk if company is not None else None
        review = []
        if keys and employer is None:
            review.append({
                "field": "company_relation", "reason": "missing" if len(keys) == 1 else "multiple",
                "source_keys": keys,
            })
        values.update(employer=employer, review=review)
        return MappingProjection(values, dependency_digest=canonical_json_sha256([employer, review]))

    @staticmethod
    def _company(integration: Integration, scope: ReplicaPartition | None, key: str) -> Model | None:
        target = scope.target(integration, key) if scope is not None else None
        if not isinstance(target, apps.get_model("parties", "Party")):
            return None
        if target.is_trashed or target.merged_into_id is not None:
            return None
        return concrete_child(target, apps.get_model("parties", "Organization"))

    @staticmethod
    def _contact_points(
        values: Mapping[str, Any], platform: str, slots: tuple[str, ...],
    ) -> tuple[tuple[str, str, bool], ...]:
        handle = apps.get_model("parties", "Handle")
        by_spelling: dict[str, tuple[str, str, bool]] = {}
        for slot in slots:
            value = values.get(slot)
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError("A contact point must contain text.")
            if value := value.strip(ADDRESS_WHITESPACE):
                key = handle.spelling_key_of(platform, value) or value
                by_spelling.setdefault(key, (value, *_CONTACT_SLOTS[slot]))
        return tuple(by_spelling.values())

    @override
    def apply_record(
        self, values: Mapping[str, Any], *, link: RecordLink, owner: Any, config: BaseModel | None,
    ) -> Model:
        manager = apps.get_model("parties", "Party").objects
        name = values.get("display_name") or ""
        emails = self._contact_points(values, "email", ("work_email", "personal_email", "email"))
        phones = self._contact_points(values, "phone", ("work_phone", "personal_phone", "phone"))
        address = apps.get_model("parties", "Address").objects.from_text(values.get("location") or "")
        addresses = (address,) if address is not None else ()
        parsed: ParsedContact | ParsedOrganization
        if values["kind"] == "organization":
            parsed = ParsedOrganization(
                display_name=name, legal_name=values.get("legal_name") or "",
                domain=values.get("domain") or "", emails=emails, phones=phones, addresses=addresses,
            )
        else:
            birthday = values.get("birthday")
            parsed = ParsedContact(
                display_name=name,
                given_name=values.get("given_name") or "",
                family_name=values.get("family_name") or "",
                notes=values.get("notes") or "",
                organization=values.get("company") or "",
                title=values.get("position") or "",
                role=values.get("role") or "",
                birthday=date.fromisoformat(birthday["start"][:10]) if birthday else None,
                emails=emails,
                phones=phones,
                addresses=addresses,
            )
        company_id = values.get("employer")
        employer = (
            apps.get_model("parties", "Organization")._base_manager.get(pk=company_id)
            if company_id is not None else None
        )
        party = manager.ingest_linked_party(
            parsed, link=link, created_by_id=owner.pk, employer=employer, contact_bound="notes" in values,
        )
        target = link.target
        assert target is not None
        source = link.asserting_source()
        if isinstance(parsed, ParsedOrganization):
            if "notes" in values:
                target.statements.set(
                    aspect="contact", values={"notes": values["notes"] or "", "avatar": None},
                    asserted_by=source, link=link,
                )
            else:
                target.statements.withdraw_unsupported(source, [], aspect="contact", link=link)
        else:
            if "occupation" in values:
                party.statements.set(
                    aspect="occupation", values={"occupation": values["occupation"] or ""},
                    asserted_by=source, link=link,
                )
            else:
                party.statements.withdraw_unsupported(source, [], aspect="occupation", link=link)
        if values["tags"]:
            tags = apps.get_model("tags", "TagAssignment").objects
            resource_type = model_resource_type(type(target))
            assert resource_type is not None
            tags.attach(resource_type, str(target.sqid), values["tags"])
        return target

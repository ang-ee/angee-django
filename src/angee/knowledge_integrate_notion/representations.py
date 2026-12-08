"""Typed reads of the Notion evidence already applied to native Knowledge pages."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Case, Exists, F, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Cast, JSONObject
from pydantic import ValidationError
from rebac import current_actor

from angee.base.models.identity import public_id_for
from angee.integrate.states import LinkStatus
from angee.knowledge_integrate_notion.backend import NotionNode
from angee.knowledge_integrate_notion.properties import PropertyPresentation, notion_url, present_properties


class NotionPageKind(StrEnum):
    DATABASE = "database"
    ROW = "row"


@dataclass(frozen=True)
class NotionPageRepresentation:
    kind: NotionPageKind
    data_source_id: str
    connection_id: str
    source_url: str
    stale: bool
    properties_truncated: bool
    properties: list[PropertyPresentation]

    @classmethod
    def from_evidence(cls, evidence: dict[str, Any] | None) -> NotionPageRepresentation | None:
        """Distinguish a source schema and database row at their native identity."""
        if evidence is None:
            return None
        try:
            node = NotionNode.model_validate(evidence["node"])
        except (KeyError, ValidationError):
            return None
        if node.is_trashed or str(node.id) != evidence["key"]:
            return None
        is_database = node.object == "data_source"
        source_id = node.id if is_database else node.parent.data_source_id
        if not is_database and (node.parent.type != "data_source_id" or source_id is None):
            return None
        properties, truncated = present_properties(node.properties, schema=is_database)
        model = apps.get_model("knowledge_integrate_notion", "NotionConnection")
        return cls(
            kind=NotionPageKind.DATABASE if is_database else NotionPageKind.ROW,
            data_source_id=str(source_id),
            connection_id=public_id_for(model, evidence["connection_pk"]),
            source_url=notion_url(node.id),
            stale=bool(evidence["stale"]),
            properties_truncated=truncated,
            properties=properties,
        )


def applied_notion_evidence() -> models.Expression:
    """Annotate one actor-scoped Page batch with exact, unambiguous applied source evidence.

    Page query admission remains with Knowledge. RecordLink and stream query
    admission remains with Integrate, including the stream's owner permissions.
    Select only node identity and properties, never Markdown or failure details.
    """
    actor = current_actor()
    pages = apps.get_model("knowledge", "Page")
    page_type = ContentType.objects.get_for_model(pages)
    bridge_model = apps.get_model("knowledge_integrate_notion", "NotionConnection")
    streams = apps.get_model("integrate", "SyncStream").objects.with_actor(actor)
    links = apps.get_model("integrate", "RecordLink").objects.with_actor(actor)
    bridges_for_page = bridge_model.objects.with_actor(actor).of_concrete_type().filter(
        pk=OuterRef("stream__integration_id"), vault_id=OuterRef(OuterRef("vault_id")),
    )
    candidates = (
        links.filter(
            links.observing_rule(),
            Exists(bridges_for_page),
            stream_id__in=streams.filter(key="pages", partition="").latest_generations().values("pk"),
            target_content_type_id=page_type.pk,
            target_object_id=Cast(OuterRef("pk"), models.CharField()),
            applied_base__target_content_type_id=F("target_content_type_id"),
            applied_base__target_object_id=F("target_object_id"),
            applied_base__external_key=F("external_key"),
            # A new epoch moves links while the applied snapshot still names
            # its predecessor. Carry only the same logical stream forward.
            applied_base__stream__integration_id=F("stream__integration_id"),
            applied_base__stream__key="pages",
            applied_base__stream__partition="",
        )
        .order_by("pk")
    )
    observed_since_application = (
        ~Q(status=LinkStatus.CURRENT)
        | ~Q(source_hash=F("applied_base__source_hash"))
        | ~Q(stream__mapping_version=F("applied_base__mapping_version"))
        | ~Q(stream_id=F("applied_base__stream_id"))
    )
    evidence = candidates.annotate(
        evidence=JSONObject(
            node=F("applied_base__source_payload__node"),
            key=F("external_key"),
            connection_pk=F("stream__integration_id"),
            stale=Case(When(observed_since_application, then=Value(True)), default=Value(False)),
        ),
    ).values("evidence")[:1]
    return Case(
        When(Exists(candidates[1:2]), then=Value(None)),
        default=Subquery(evidence),
        output_field=models.JSONField(),
    )

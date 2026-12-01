"""Native resource declarations for Notion connections."""

from typing import TYPE_CHECKING, cast

import strawberry
import strawberry_django
from django.apps import apps
from strawberry import auto
from strawberry.scalars import JSON

from angee.graphql.actions import ActionResult, action_guard, authorized_action_target
from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.ids import PublicID
from angee.graphql.node import AngeeNode
from angee.graphql.subscriptions import changes
from angee.integrate.schema import (
    BridgeTypeMixin,
    CredentialType,
    IntegrationWriteBackend,
    VendorType,
    integration_input_extensions,
)
from angee.knowledge.schema import VaultType
from angee.knowledge_integrate_notion.properties import PropertyPresentation, PropertyStatus, PropertyValue
from angee.knowledge_integrate_notion.representations import (
    NotionPageKind,
    NotionPageRepresentation,
    applied_notion_evidence,
)

if TYPE_CHECKING:
    from angee.knowledge.models import Page as PageModel

NotionConnection = apps.get_model("knowledge_integrate_notion", "NotionConnection")


@strawberry_django.type(NotionConnection)
class NotionConnectionType(BridgeTypeMixin, AngeeNode):
    """Connection identity and health; credential material stays write-only."""

    vendor: VendorType
    credential: CredentialType | None
    vault: VaultType | None
    config: JSON
    rewrite_page_links: auto
    last_error: auto


Page = apps.get_model("knowledge", "Page")
strawberry.enum(PropertyStatus, name="NotionPropertyStatus")
strawberry.enum(NotionPageKind)
strawberry.type(PropertyValue, name="NotionPropertyValue")
strawberry.type(PropertyPresentation, name="NotionProperty")
strawberry.type(NotionPageRepresentation)


@strawberry_django.type(Page, name="PageType", extend=True)
class NotionPageExtension:
    @strawberry_django.field(
        annotate={"_notion_applied_evidence": lambda info: applied_notion_evidence()},
        only=["is_trashed", "vault_id"],
    )
    def notion(self) -> NotionPageRepresentation | None:
        """The applied Notion database schema or row values, when readable."""
        page = cast("PageModel", self)
        if page.is_trashed:
            return None
        evidence = page.__dict__.get("_notion_applied_evidence")
        if "_notion_applied_evidence" not in page.__dict__:
            evidence = (
                Page.objects.filter(pk=page.pk)
                .annotate(notion_evidence=applied_notion_evidence())
                .values_list("notion_evidence", flat=True)
                .first()
            )
        return NotionPageRepresentation.from_evidence(evidence)


_CONNECTION_RESOURCE = hasura_model_resource(
    NotionConnectionType,
    model=NotionConnection,
    name="notion_connections",
    filterable=["id", "display_name", "lifecycle", "runtime_status"],
    sortable=["display_name", "lifecycle", "runtime_status", "created_at", "updated_at"],
    aggregatable=["id"],
    insertable=["display_name", "credential", "rewrite_page_links", "config"],
    updatable=["display_name", "credential", "rewrite_page_links", "config"],
    delete=True,
    write_backend=IntegrationWriteBackend(NotionConnection, public_id_fields=("credential", "owner")),
)


@strawberry.type
class NotionMutation:
    """Dispatch to the existing authorized, queued bridge-sync operation."""

    @strawberry.mutation
    @action_guard("Unable to synchronize Notion.")
    def sync_notion_connection(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Queue one resumable import from the saved connection."""
        connection = authorized_action_target(info, NotionConnection, id, "write")
        queued = connection.request_sync()
        return ActionResult(ok=True, message="Queued Notion synchronization." if queued else "Sync already running.")


schemas = {
    "console": {
        "types": [NotionConnectionType, *_CONNECTION_RESOURCE.types],
        "query": [_CONNECTION_RESOURCE.query],
        "mutation": [_CONNECTION_RESOURCE.mutation, NotionMutation],
        "subscription": [changes(NotionConnection, field="notionConnectionChanged")],
        "input_extensions": integration_input_extensions(_CONNECTION_RESOURCE),
        "type_extensions": [NotionPageExtension],
    },
}

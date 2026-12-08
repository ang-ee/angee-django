"""Console resource for the deployment's Tavily integration."""

from __future__ import annotations

import strawberry_django
from django.apps import apps
from strawberry import auto

from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.node import AngeeNode
from angee.graphql.subscriptions import changes
from angee.iam.schema import UserType
from angee.integrate.schema import (
    CredentialType,
    IntegrationLabelMixin,
    IntegrationWriteBackend,
    VendorType,
    integration_input_extensions,
)

TavilyIntegration = apps.get_model("mcp_integrate_tavily", "TavilyIntegration")


@strawberry_django.type(TavilyIntegration)
class TavilyIntegrationType(IntegrationLabelMixin, AngeeNode):
    """Operator projection of Tavily connection state; credential material stays write-only."""

    vendor: VendorType
    credential: CredentialType | None
    owner: UserType | None
    backend_class: auto
    lifecycle: auto
    runtime_status: auto
    created_at: auto
    updated_at: auto


_TAVILY_INTEGRATION_RESOURCE = hasura_model_resource(
    TavilyIntegrationType,
    model=TavilyIntegration,
    name="tavily_integrations",
    filterable=["id", "display_name", "lifecycle", "runtime_status", "updated_at"],
    sortable=["display_name", "lifecycle", "runtime_status", "created_at", "updated_at"],
    aggregatable=["id"],
    insertable=["display_name", "credential", "lifecycle"],
    updatable=["display_name", "credential", "lifecycle"],
    delete=True,
    write_backend=IntegrationWriteBackend(TavilyIntegration, public_id_fields=("credential", "owner")),
)


schemas = {
    "console": {
        "types": [TavilyIntegrationType, *_TAVILY_INTEGRATION_RESOURCE.types],
        "query": [_TAVILY_INTEGRATION_RESOURCE.query],
        "mutation": [_TAVILY_INTEGRATION_RESOURCE.mutation],
        "subscription": [changes(TavilyIntegration, field="tavilyIntegrationChanged")],
        "input_extensions": integration_input_extensions(_TAVILY_INTEGRATION_RESOURCE),
    },
}

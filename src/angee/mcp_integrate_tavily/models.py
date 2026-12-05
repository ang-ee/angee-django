"""The deployment-level Tavily integration that owns web-search credentials."""

from __future__ import annotations

from typing import ClassVar

from django_compose.models import Composable
from rebac.mixins import RebacModelBase

from angee.base.fields.implementation import ImplClassField
from angee.base.models.implementations import ImplDefaultsMixin
from angee.integrate.models import IntegrationCreateMode
from angee.mcp_integrate_tavily.backend import TavilyBackend


class TavilyIntegration(
    ImplDefaultsMixin,
    Composable,
    metaclass=RebacModelBase,
    inherits="integrate.Integration",
):
    """A configured Tavily account available to the deployment's search tool."""

    integration_create_mode: ClassVar[IntegrationCreateMode | None] = IntegrationCreateMode.FORM
    backend_class = ImplClassField(TavilyBackend, default="tavily", create_only=True)

    class Meta:
        """Compose a native integration child with inherited lifecycle and access."""

        abstract = True
        verbose_name = "Tavily web search"
        rebac_resource_type = "mcp_integrate_tavily/tavily_integration"

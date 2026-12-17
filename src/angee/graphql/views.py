"""The HTTP endpoint that serves each named GraphQL schema."""

from __future__ import annotations

from functools import cache
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.http import Http404, HttpRequest, HttpResponse
from strawberry.django.views import GraphQLView

from angee.graphql.schema import build_schema


@cache
def _view(schema_name: str) -> Any:
    return GraphQLView.as_view(schema=build_schema(schema_name))


def graphql_endpoint(request: HttpRequest, schema_name: str) -> HttpResponse:
    """Serve one schema by name. An unknown name is a 404."""

    try:
        view = _view(schema_name)
    except ImproperlyConfigured as error:
        raise Http404(str(error)) from error
    return view(request)

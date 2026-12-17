"""URL routes for the GraphQL runtime."""

from __future__ import annotations

from django.urls import path

from angee.graphql.views import graphql_endpoint

urlpatterns = [
    path("graphql/<str:schema_name>/", graphql_endpoint),
]

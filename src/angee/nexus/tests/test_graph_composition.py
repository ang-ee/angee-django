"""Nexus can compose its relationship graph without the optional Evidence addon."""

from pathlib import Path

from django_compose.components import enabled_apps
from graphql import concat_ast, validate

from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import authored_documents
from angee.web.build import WebRuntime


def test_nexus_alone_composes_its_relationship_documents() -> None:
    closure = enabled_apps(("angee.nexus",), group="angee.addons")
    runtime = WebRuntime(closure.app_configs, dependencies=closure.dependencies)
    fragments = {entry["app"] for entry in runtime.manifest["addonPackages"]}
    assert "angee.nexus" in fragments
    assert "angee.nexus_knowledge_graph" not in fragments
    schema = GraphQLSchemas(closure.app_configs).graphql_schema("console")
    assert schema.query_type is not None
    assert "graph_search" not in schema.query_type.fields
    documents = Path(__file__).resolve().parents[1] / "web" / "src" / "documents.ts"
    assert not validate(schema, concat_ast(authored_documents(documents)))

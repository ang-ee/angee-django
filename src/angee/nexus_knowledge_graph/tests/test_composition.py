"""The optional Nexus integration supplies its complete document and web closure."""

from pathlib import Path

from django_compose.components import enabled_apps
from graphql import validate

from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import authored_documents
from angee.web.build import WebRuntime


def test_evidence_mode_composes_its_console_operation() -> None:
    closure = enabled_apps(("angee.nexus_knowledge_graph",), group="angee.addons")
    runtime = WebRuntime(closure.app_configs, dependencies=closure.dependencies)
    addon = next(
        entry for entry in runtime.manifest["addonPackages"]
        if entry["app"] == "angee.nexus_knowledge_graph"
    )
    assert "angee.nexus" in addon["dependsOn"]
    assert addon["package"] == "@angee/nexus-knowledge-graph"
    schema = GraphQLSchemas(closure.app_configs).graphql_schema("console")
    documents = Path(__file__).resolve().parents[1] / "web" / "src" / "documents.ts"
    (operation,) = authored_documents(documents)
    assert not validate(schema, operation)

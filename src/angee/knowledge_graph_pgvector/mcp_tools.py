"""MCP evidence reads use actor-scoped GraphQL operations."""

from fastmcp import FastMCP

from angee.mcp.graphql import GraphQLTool, register_graphql_tools


def register(server: FastMCP) -> None:
    register_graphql_tools(
        server,
        [
            GraphQLTool(
                operation="graph_search",
                schema="console",
                name="graph_search",
                args=("query",),
                limit_arg="first",
                fields=(
                    (
                        "hits",
                        (
                            "id",
                            "rank",
                            "kind",
                            "text",
                            "field",
                            "heading_path",
                            "start",
                            "end",
                            ("citation", ("model", "id", "title")),
                        ),
                    ),
                    ("nodes", ("id", "kind", "label", ("citation", ("model", "id", "title")))),
                    ("edges", ("id", "source", "target", "predicate", ("citations", ("model", "id", "title")))),
                    "truncated",
                    ("failures", ("backend", "arm", "message")),
                ),
                description=(
                    "Rank readable passages with full-text and vector search and show a graph of supporting evidence."
                ),
            ),
            GraphQLTool(
                operation="related_pages",
                name="related_pages",
                fields=("sqid", "title", "kind"),
                args=("page",),
                limit_arg="first",
                description="Find readable pages related by passage embeddings and one-hop wikilinks. "
                "page is a public page id in a vault selecting pgvector.",
            ),
        ],
    )

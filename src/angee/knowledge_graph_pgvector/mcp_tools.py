"""MCP evidence reads use actor-scoped GraphQL operations."""

from fastmcp import FastMCP

from angee.mcp.graphql import GraphQLTool, register_graphql_tools


def register(server: FastMCP) -> None:
    register_graphql_tools(
        server,
        [
            GraphQLTool(
                operation="search_sources",
                schema="console",
                name="search_sources",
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
                    "truncated",
                    ("failures", ("backend", "arm", "message")),
                ),
                description="Search current readable source passages by full-text and embedding similarity.",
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

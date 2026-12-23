"""Knowledge tools for the MCP server — curated GraphQL operations over the public bucket.

Each tool runs the same actor-scoped GraphQL operation a browser would, so the
schema's ``permission_classes`` and ``RebacManager`` scoping do the authorization — no
hand-rolled ORM access or projection. The :mod:`angee.mcp.graphql` engine derives each
tool's input schema, response projection, and operation document from the schema; this
module only declares which knowledge operations to expose and how to project them.

ids are the public ``sqid``; agent field and argument names are snake_case (the compiler
maps them to the schema's wire names). Reads are outline- and backlink-aware via the
nested projection grammar; the body writes return the shared :class:`PageBodyPayload`
(``ok``/``error``/``error_code`` + the fresh ``body_hash`` for the next CAS edit).
"""

from __future__ import annotations

from django.apps import apps
from fastmcp import FastMCP
from rebac.resources import model_resource_type

from angee.knowledge.models import MAX_SEARCH_VAULTS
from angee.mcp.graphql import GraphQLTool, register_graphql_tools
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG

# Backlinks resolve to the linking page's sqid, title, and the link's display text.
_BACKLINKS = ("backlinks", ("page", "title", "display_text"))

# Outline-aware body read: the markdown child (nullable) with its heading outline.
_MARKDOWN = ("markdown", ("body", "body_hash", "word_count", ("outline", ("level", "text", "slug"))))

# Without a vault argument, a search runs in the vault the conversation last attached (its own route),
# when the agent reads it; an explicit null still searches every readable vault.
_VAULT_SCOPE = (
    "Omitted, vault is the vault this conversation last attached, when you can read it; "
    f"pass null, or no vault attached, to search the first {MAX_SEARCH_VAULTS} readable vaults in name and id order. "
)

# Every body write returns the shared payload; project the fresh hash for the next edit.
_BODY_RESULT = ("ok", "error", "error_code", ("markdown", ("body_hash",)))


def register(server: FastMCP) -> None:
    """Register the knowledge tools (GraphQL-backed) on the MCP server."""

    vault_type = model_resource_type(apps.get_model("knowledge", "Vault"))
    assert vault_type is not None  # Vault declares its REBAC resource type.
    viewed_vault = {"vault": vault_type}
    register_graphql_tools(
        server,
        [
            GraphQLTool(
                operation="create_page",
                name="create_page",
                fields=("sqid", "title", "kind", "write_operation", _MARKDOWN),
                source_label="title",
                writes="created_or_changed",
                args=("vault", "title", "body", "if_exists"),
                description="Create a page in a writable vault. Supply the vault public id and title, "
                "and optionally its Markdown body. A page with that title already in the vault is refused, "
                "unless if_exists is 'update': then its body is replaced.",
            ),
            GraphQLTool(
                operation="vaults",
                name="list_vaults",
                fields=("sqid", "name", "description"),
                args=("offset",),
                limit_arg="limit",
                tags=frozenset({ALWAYS_LOADED_TOOL_TAG}),
                description="List readable knowledge vaults in name and id order. "
                "Advance offset by the number returned to discover more vaults for a scoped search.",
            ),
            GraphQLTool(
                operation="pages_by_pk",
                name="read_page",
                fields=("sqid", "title", "kind", _MARKDOWN, _BACKLINKS),
                source_label="title",
                id_arg="id",
                tags=frozenset({ALWAYS_LOADED_TOOL_TAG}),
                description="Read one page by its public id (sqid): title, kind, the markdown body with its "
                "heading outline, and the pages that link to it.",
            ),
            GraphQLTool(
                operation="search_pages",
                name="search_pages",
                fields=("sqid", "title", "kind"),
                source_label="title",
                args=("vault", "query"),
                limit_arg="first",
                tags=frozenset({ALWAYS_LOADED_TOOL_TAG}),
                view_defaults=viewed_vault,
                description="Search readable pages. Supply a vault public id to restrict the search. "
                + _VAULT_SCOPE
                + "Use list_vaults to discover vault ids. first bounds the total result count.",
            ),
            GraphQLTool(
                operation="search_passages",
                name="search_passages",
                fields=(
                    ("hits", (
                        ("page", ("sqid", "title", "kind")), "heading_path", "start", "end", "text", "rank", "score",
                    )),
                    ("failures", ("backend", "arm", "vaults", "message")),
                ),
                args=("vault", "query"),
                limit_arg="first",
                view_defaults=viewed_vault,
                description="Search readable knowledge and return each page's best passage with source offsets. "
                "Lexical vaults return page-only hits. "
                + _VAULT_SCOPE
                + "Use list_vaults to discover vault ids for a scoped search.",
            ),
            GraphQLTool(
                operation="patch_page_section",
                name="patch_page_section",
                fields=_BODY_RESULT,
                args=("page", "heading_path", "op", "content", "expected_hash"),
                description="Replace, append to, or prepend to the section at heading_path (the heading's "
                "ancestor titles) in a page body. op is REPLACE/APPEND/PREPEND; pass expected_hash from a "
                "prior read to guard against a stale overwrite.",
            ),
            GraphQLTool(
                operation="replace_page_text",
                name="replace_page_text",
                fields=_BODY_RESULT,
                args=("page", "old", "new", "expected_hash"),
                description="Replace the single occurrence of an exact string in a page body. Fails if old is "
                "absent or appears more than once; pass expected_hash to guard against a stale overwrite.",
            ),
            GraphQLTool(
                operation="append_to_page",
                name="append_to_page",
                fields=_BODY_RESULT,
                args=("page", "content", "expected_hash"),
                description="Append content to the end of a page body, one blank line after the existing text. "
                "Pass expected_hash from a prior read to guard against a stale overwrite.",
            ),
            GraphQLTool(
                operation="pages_by_pk",
                name="page_backlinks",
                fields=("sqid", "title", _BACKLINKS),
                id_arg="id",
                description="List the pages that link to a page, by its public id (sqid).",
            ),
        ],
    )

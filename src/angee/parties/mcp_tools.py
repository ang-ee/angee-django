"""Parties tools for the MCP server — curated actor-scoped GraphQL operations.

The tools run the same public GraphQL fields as the browser and use the
:class:`~angee.mcp.graphql.GraphQLTool` compiler for input schemas, documents,
projection, and permission enforcement. Agent-facing names are snake_case and
every id is an opaque public sqid (prefixes are called out per tool).
"""

from __future__ import annotations

from fastmcp import FastMCP

from angee.mcp.graphql import GraphQLTool, register_graphql_tools

_PARTY_SUMMARY = ("sqid", "display_name")
_HANDLE_SUMMARY = ("sqid", "platform", "value", "label", "is_preferred")
_RELATIONSHIP = (
    "sqid",
    ("kind", ("sqid", "name", "inverse_name")),
    ("other_party", _PARTY_SUMMARY),
    "other_name",
    "title",
    "started_at",
    "ended_at",
    "notes",
)
_REVIEW_PARTY = (*_PARTY_SUMMARY, "concrete_kind")
_HANDLE_STATEMENT = (
    "sqid",
    ("subject", _REVIEW_PARTY),
    ("handle", ("sqid", "platform", "value")),
    "confidence",
    "source_kind",
    "asserted_by",
    "is_confirmed",
    "is_dismissed",
)


def register(server: FastMCP) -> None:
    """Register the GraphQL-backed parties tools on the MCP server."""

    register_graphql_tools(
        server,
        [
            GraphQLTool(
                operation="search_parties",
                name="search_parties",
                fields=("sqid", "display_name", "given_name", "family_name", "nickname"),
                args=("query",),
                limit_arg="limit",
                description="Find people whose display name contains query. Returns public party ids "
                "(pty_ sqids); use this before reads, relationships, or merges.",
            ),
            GraphQLTool(
                operation="parties_by_pk",
                name="read_party",
                fields=(
                    "sqid",
                    "display_name",
                    "notes",
                    ("handles", _HANDLE_SUMMARY),
                    ("relationships", _RELATIONSHIP),
                ),
                id_arg="id",
                description="Read one party by its public pty_ sqid, including contact handles and typed "
                "relationships.",
            ),
            GraphQLTool(
                operation="party_statements",
                name="list_review_queue",
                fields=_HANDLE_STATEMENT,
                limit_arg="limit",
                args=("offset",),
                fixed={
                    "where": {
                        "to_review": {"_eq": True},
                    }
                },
                description="List low-confidence undecided handle statements for human "
                "review. Statement ids are pst_ sqids used by the confirm/dismiss tools; asserted_by "
                "names the rule or source that stated each. Two statements of one handle (hdl_ sqid) "
                "for two different parties may mean the parties are duplicates, or a shared line: "
                "present them once as a candidate pair, not two links. Page with offset until a page "
                "comes back short.",
            ),
            GraphQLTool(
                operation="confirm_party_statement",
                name="confirm_party_statement",
                fields=_HANDLE_STATEMENT,
                id_arg="id",
                description="Confirm one review statement by pst_ sqid when the handle truly belongs to "
                "the proposed party; confirmation becomes the strongest identity signal. Writes as the "
                "calling person: call it only after they approved this statement in the conversation.",
            ),
            GraphQLTool(
                operation="dismiss_party_statement",
                name="dismiss_party_statement",
                fields=_HANDLE_STATEMENT,
                id_arg="id",
                description="Dismiss one review statement by pst_ sqid when the proposed identity is wrong; "
                "the durable anti-link prevents the same statement being suggested again. Writes as the "
                "calling person: call it only after they explicitly approved the dismissal in the conversation.",
            ),
            GraphQLTool(
                operation="merge_parties",
                name="merge_parties",
                fields=("sqid", "display_name", "notes"),
                args=("into_id", "from_id", "field_overrides"),
                description="Merge from_id into survivor into_id (both pty_ sqids). The survivor keeps its own "
                "values unless field_overrides, an optional object of approved scalar fields such as "
                "display_name, names the person's choice. Undone only by history revert: call it only "
                "after the calling person explicitly approved this pair, its survivor and its name.",
            ),
            GraphQLTool(
                operation="same_as_pairs",
                name="list_same_as_pairs",
                fields=("id", ("left", _REVIEW_PARTY), ("right", _REVIEW_PARTY), "normalized_value"),
                limit_arg="limit",
                args=("after",),
                description="List open same-person pairs (two parties sharing one normalized address) "
                "awaiting a survivor choice, in review order; pass the last pair's id as after for the "
                "next page. Merge a pair with merge_parties or keep it separate with dismiss_same_as.",
            ),
            GraphQLTool(
                operation="dismiss_same_as",
                name="dismiss_same_as",
                fields=("sqid", "rank", "snak", "status"),
                args=("a_id", "b_id"),
                description="Keep two parties (pty_ sqids a_id and b_id) separate: the durable "
                "keep-separate decision stops the pair being proposed again. Writes as the calling "
                "person: call it only after they explicitly approved keeping this pair apart.",
            ),
            GraphQLTool(
                operation="update_parties_by_pk",
                name="update_party",
                fields=_PARTY_SUMMARY,
                id_arg="pk_columns",
                flatten="_set",
                description="Update a writable party's updatable fields (such as display_name) by pty_ sqid. "
                "Writes as the calling person: call it only after they gave the new value in the "
                "conversation.",
            ),
            GraphQLTool(
                operation="insert_party_relationships_one",
                name="create_relationship",
                fields=_RELATIONSHIP,
                flatten="object",
                description="Create a typed relationship anchored at party=pty_ sqid. Supply kind=rkd_ "
                "sqid and either other_party=pty_ sqid or other_name for an untracked counterparty.",
            ),
        ],
    )

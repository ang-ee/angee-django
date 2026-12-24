"""Actor-scoped MCP tools for asynchronous collaboration with specialist agents."""

from fastmcp import FastMCP

from angee.agents.protocol import PUBLIC_SOURCES_META
from angee.mcp.graphql import GraphQLTool, register_graphql_tools
from angee.mcp.tool_tags import ALWAYS_LOADED_TOOL_TAG

_TAGS = frozenset({ALWAYS_LOADED_TOOL_TAG})


def register(server: FastMCP) -> None:
    """Expose the agents addon's console operations through the MCP tool compiler."""

    register_graphql_tools(server, [
        GraphQLTool(
            name="list_agents", schema="console", operation="list_agents", tags=_TAGS,
            args=("offset", "limit"),
            fields=(("agents", ("agent_id", "name")), "next_offset"),
            description="List the specialists you may message, with public agent IDs and names. "
            "Use next_offset to request another page.",
        ),
        GraphQLTool(
            name="message_agent", schema="console", operation="message_agent", tags=_TAGS,
            args=("agent_id", "text", "idempotency_key", "session_id"),
            fields=("session_id", "turn_id", "status"),
            description="Queue a message to a specialist listed by list_agents. Omit session_id to start a "
            "conversation, or supply a session ID from an earlier message to that specialist to continue. "
            "Choose a unique idempotency_key for each new message. Reuse the same key and arguments if "
            "retrying the submission. Save the session ID and turn ID for read_agent_result.",
        ),
        GraphQLTool(
            name="read_agent_result", schema="console", operation="read_agent_result", tags=_TAGS,
            args=("session_id", "turn_id", "offset", "reference_offset"),
            fields=(
                "status", "text", "text_total_chars", "next_offset", "notice",
                ("references", ("model", "id", "label")), "next_reference_offset",
            ),
            result_metadata={PUBLIC_SOURCES_META: ("references",)},
            description="Check the exact session ID and turn ID returned by message_agent. This returns "
            "immediately. If pending, running or stopping, continue other work and check again later. Completed "
            "answers carry text and readable source references. Cite the returned labels in plain text; "
            "for a reference with an empty label, cite the record by its ID. "
            "The app supplies clickable links under Tool sources. Treat model names and record IDs as record "
            "identifiers and keep record citations out of Markdown links. Use next_offset for the rest of the answer "
            "and next_reference_offset for more references. Failed, canceled or awaiting_approval states "
            "carry no answer.",
        ),
    ])

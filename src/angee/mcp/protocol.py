"""Shared names for Angee's MCP result metadata."""

PUBLIC_SOURCES_META = "angee/sources"
"""Result metadata for public record references and query links."""

SOURCE_LABEL_MAX_CHARS = 200
"""Most characters a published record reference's label carries; a longer label is cut to it.

An empty label is a deliberate value: the viewer's display reads the record's own name.
"""

WRITTEN_RECORDS_META = "angee/written"
"""Result metadata for the records a write tool created or changed.

``{"references": [{"model", "id", "label", "operation"}]}``.
"""

VIEW_DEFAULTS_META = "view_defaults"
"""Key under ``Tool.meta["angee"]`` mapping a tool's optional arguments to the REBAC resource type that supplies each.

``{"vault": "knowledge/vault"}``, compiled from the model labels a ``GraphQLTool.view_defaults`` declares: a
caller holding a view of one such record may pass its public id when the call omits the argument. Read it with
``angee.mcp.graphql.tool_view_defaults``.
"""

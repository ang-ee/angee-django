"""Shared names for Angee's MCP result metadata."""

PUBLIC_SOURCES_META = "angee/sources"
"""Result metadata for public record references and query links."""

WRITTEN_RECORDS_META = "angee/written"
"""Result metadata for the records a write tool created or changed.

``{"references": [{"model", "id", "label", "operation"}]}``.
"""

VIEW_DEFAULTS_META = "view_defaults"
"""Key under ``Tool.meta["angee"]`` mapping a tool's optional arguments to the record type that supplies each.

``{"vault": "knowledge/vault"}``: a caller holding a view of one such record may pass its public id when
the call omits the argument (``GraphQLTool.view_defaults``).
"""

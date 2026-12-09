"""Shared names for Angee's MCP result metadata."""

PUBLIC_SOURCES_META = "angee/sources"
"""Result metadata for public record references and query links."""

WRITTEN_RECORDS_META = "angee/written"
"""Result metadata for the records a write tool created or changed.

``{"references": [{"model", "id", "label", "operation"}]}``.
"""

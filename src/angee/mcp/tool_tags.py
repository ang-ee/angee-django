"""FastMCP tool tags the MCP addon reserves, importable without the GraphQL tool compiler."""

RESOURCE_READER_TOOL_TAG = "angee:resource_reader"
"""Registration marker on generated resource readers, consumed by the built-in grant-catalogue sync."""

ALWAYS_LOADED_TOOL_TAG = "angee:always_loaded"
"""Registration marker for built-in tools visible before discovery when granted."""

"""Register the Workers cache warning on the server's parsed command context."""

from typing import TypedDict

_Settings = TypedDict("_Settings", {"ANGEE_SERVER_COMMAND_CONTEXT:append": list[str]})

SETTINGS: _Settings = {
    "ANGEE_SERVER_COMMAND_CONTEXT:append": ["angee.operator_jobs.context.command_context"],
}

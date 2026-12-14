"""Names shared by the ACP route, endpoint and message projections."""

from angee.mcp.protocol import PUBLIC_SOURCES_META as PUBLIC_SOURCES_META

ACP_PATH = "/acp/agents/"
ANGEE_META_KEY = "angee"
TURN_FAILED_STOP_REASON = "_angee/failed"
TURN_FAILURE_CODE = "AGENT_TURN_FAILED"
TURN_FAILURE_MESSAGE = "The agent turn failed."
TURN_INTERRUPTED_MESSAGE = "The agent turn was interrupted."
TURN_LOST_MESSAGE = "The agent stopped responding, so its turn was ended."
TURN_RUNTIME_FAILURE_MESSAGE = "Agent runtime failed."
TURN_ACCESS_LOST_MESSAGE = "The agent lost access to the running turn."
TURN_PROGRESS_UNSAVED_MESSAGE = "The agent's progress could not be saved, so its turn was ended."


def message_id(turn: object, part: str) -> str:
    """Return the stable id used by acknowledgments, echoes and replay upserts."""

    return f"{turn}:{part}"

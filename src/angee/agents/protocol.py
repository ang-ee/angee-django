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
TURN_REVOKED_MESSAGE = "The workflow that started this turn has ended."
TURN_EFFECT_UNKNOWN_NOTE = (
    "Some tool calls may have taken effect without a confirmed result; check them before repeating this request."
)
TOOL_OUTCOME_META = "angee/outcome"
TOOL_OUTCOME_UNKNOWN = "unknown"
TOOL_PAYLOAD_OMITTED = "Omitted: larger than an agent turn's journal keeps."
TOOL_RESULT_UNKNOWN = "The turn ended before this call reported its result; it may have taken effect."
TOOL_NOT_APPLIED = "The turn ended before this call took effect."
TOOL_EFFECT_UNCONFIRMED = (
    "This call may have taken effect, but its result could not be confirmed. Check before repeating it."
)
TOOL_BUSY = "The conversation is busy, so this change was not made. Try again."
TURN_ACCESS_LOST_MESSAGE = "The agent lost access to the running turn."
TURN_PROGRESS_UNSAVED_MESSAGE = "The agent's progress could not be saved, so its turn was ended."


def message_id(turn: object, part: str) -> str:
    """Return the stable id used by acknowledgments, echoes and replay upserts."""

    return f"{turn}:{part}"

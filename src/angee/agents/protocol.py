"""Names shared by the ACP route, endpoint and message projections."""

from typing import Any

from angee.mcp.protocol import PUBLIC_SOURCES_META as PUBLIC_SOURCES_META

ACP_PATH = "/acp/agents/"
ANGEE_META_KEY = "angee"
TURN_FAILED_STOP_REASON = "_angee/failed"
TURN_FAILURE_CODE = "AGENT_TURN_FAILED"
TURN_FAILURE_MESSAGE = "The agent turn failed."
TURN_INTERRUPTED_MESSAGE = "The agent turn was interrupted."
_LOST = "The agent stopped responding, so its turn was ended."
_SHUTDOWN = "The server restarted during this turn, so it was ended."
_RESEND = "Check the conversation for anything it already did, then send your message again if you still need it."
TURN_LOST_MESSAGE = f"{_LOST} {_RESEND}"
TURN_SHUTDOWN_MESSAGE = f"{_SHUTDOWN} {_RESEND}"
TURN_RUNTIME_FAILURE_MESSAGE = "Agent runtime failed."
TURN_REVOKED_MESSAGE = "The workflow that started this turn has ended."
TURN_EFFECT_UNKNOWN_NOTE = (
    "Some tool calls may have taken effect without a confirmed result; check them before repeating this request."
)
TURN_JOURNAL_MAX_BYTES = 4 * 1024 * 1024
"""PostgreSQL text bytes for stored updates, pending updates and reserved results."""
TURN_PAYLOAD_MAX_BYTES = 3 * 1024 * 1024
"""Keep optional payloads up to this journal size, leaving the last MiB for evidence."""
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


def turn_recovery_message(*, governed: bool, shutdown: bool = False) -> str:
    """A workflow step owns any retry of a prompt it posted."""
    if governed:
        return f"{_SHUTDOWN if shutdown else _LOST} Check the workflow step and the conversation before retrying."
    return TURN_SHUTDOWN_MESSAGE if shutdown else TURN_LOST_MESSAGE


def minimal_tool_update(event: dict[str, Any]) -> dict[str, Any]:
    """Keep a validated tool record's exact identity, status and outcome without optional payloads."""
    if "title" in event:
        return {**event, "rawInput": TOOL_PAYLOAD_OMITTED}
    update = {**event, "rawOutput": TOOL_PAYLOAD_OMITTED}
    if TOOL_OUTCOME_META in update.pop("_meta", {}):
        update["_meta"] = {TOOL_OUTCOME_META: TOOL_OUTCOME_UNKNOWN}
    return update


def message_id(turn: object, part: str) -> str:
    """Return the stable id used by acknowledgments, echoes and replay upserts."""

    return f"{turn}:{part}"

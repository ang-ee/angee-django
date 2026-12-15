"""Console-safe Slack JSON to neutral messaging identity translation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from angee.messaging.backends import MediaItem, ParsedHandle, ParsedMessage, ParsedThread, body_part

PLATFORM = "slack"

_ALLOWED_SUBTYPES = frozenset({"", "me_message", "thread_broadcast", "file_share", "bot_message"})
_NOISE_SUBTYPES = frozenset(
    {
        "channel_join",
        "channel_leave",
        "channel_topic",
        "channel_purpose",
        "channel_name",
    }
)
_MRKDWN_TOKEN = re.compile(r"<([^<>]*)>")
"""One Slack ``mrkdwn`` control sequence: a user/channel mention, a special mention, or a link."""
_MENTIONED_USER = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^<>]*)?>")
_SPECIAL_MENTIONS = {"here": "@here", "channel": "@channel", "everyone": "@everyone"}


def response_data(response: Any) -> Mapping[str, Any]:
    """Return the JSON mapping from a SlackResponse or a test mapping."""

    # Slack SDK callers supply either SlackResponse or an already-decoded response mapping.
    data = getattr(response, "data", response)
    return data if isinstance(data, Mapping) else {}


def parsed_message(
    raw: Mapping[str, Any],
    *,
    conversation: Mapping[str, Any],
    team_id: str,
    own_id: str,
    users: Mapping[str, Mapping[str, Any]],
    channels: Mapping[str, Mapping[str, Any]] | None = None,
    media: tuple[MediaItem, ...] = (),
) -> ParsedMessage | None:
    """Map one Slack history/reply item onto its conversation's thread.

    The conversation is the Angee thread; a Slack thread reply (``thread_ts``
    naming another message) answers its parent through ``in_reply_to``. Text
    renders Slack's ``mrkdwn`` mentions and links with the names ``users`` and
    ``channels`` hold.
    """

    current, event_subtype = current_message(raw)
    subtype = str(current.get("subtype") or "")
    if event_subtype != "message_changed" and (subtype in _NOISE_SUBTYPES or subtype not in _ALLOWED_SUBTYPES):
        return None

    channel_id = str(conversation.get("id") or "")
    timestamp = str(current.get("ts") or raw.get("ts") or "")
    if not channel_id or not timestamp:
        return None
    text = mrkdwn_text(str(current.get("text") or ""), users=users, channels=channels or {})
    body = body_part(text, media)
    has_files = any(isinstance(item, Mapping) for item in current.get("files") or ())
    if body is None and not has_files:
        return None

    sender_id = str(current.get("user") or current.get("bot_id") or "")
    sender = handle_for_user(
        sender_id,
        team_id=team_id,
        users=users,
        fallback=current,
    )
    thread_ts = str(current.get("thread_ts") or "")
    metadata: dict[str, Any] = {
        "slack_channel_id": channel_id,
        "slack_ts": timestamp,
    }
    if thread_ts:
        metadata["thread_ts"] = thread_ts
    in_reply_to = f"{channel_id}/{thread_ts}" if thread_ts and thread_ts != timestamp else ""
    if event_subtype or subtype:
        metadata["subtype"] = event_subtype or subtype
    if isinstance(current.get("edited"), Mapping):
        edited = current["edited"]
        metadata["edited"] = {key: str(edited.get(key) or "") for key in ("user", "ts") if edited.get(key)}

    return ParsedMessage(
        external_id=f"{channel_id}/{timestamp}",
        platform=PLATFORM,
        direction="outbound" if sender_id and sender_id == own_id else "inbound",
        sender=sender,
        sent_at=_sent_at(timestamp),
        in_reply_to=in_reply_to,
        thread=ParsedThread(
            external_id=channel_id,
            modality=_modality(conversation),
            title=_conversation_title(conversation, users, own_id=own_id),
        ),
        body=body,
        metadata=metadata,
    )


def handle_for_user(
    user_id: str,
    *,
    team_id: str,
    users: Mapping[str, Mapping[str, Any]],
    fallback: Mapping[str, Any] | None = None,
) -> ParsedHandle | None:
    """Return a workspace-scoped Slack handle with users-list display copy."""

    if not user_id or not team_id:
        return None
    user = users.get(user_id) or {}
    fallback_values: Mapping[str, Any] = fallback or {}
    fallback_profile = fallback_values.get("bot_profile")
    if not isinstance(fallback_profile, Mapping):
        fallback_profile = {}
    display_name = str(
        user_display_name(user) or fallback_values.get("username") or fallback_profile.get("name") or user_id
    )
    username = str(user.get("name") or "").strip()
    raw_profile = user.get("profile")
    email = str(raw_profile.get("email") or "").strip() if isinstance(raw_profile, Mapping) else ""
    return ParsedHandle(
        platform=PLATFORM,
        external_id=f"{team_id}:{user_id}",
        value=f"@{username}" if username else user_id,
        display_name=display_name,
        # ``users:read.email`` lets Slack include the profile's address; it stays evidence on the handle.
        metadata={"email": email} if email else {},
    )


def user_display_name(user: Mapping[str, Any] | None) -> str:
    """Return the name Slack shows for a ``users.list``/``users.info`` member, or ``""``.

    Slack's own order: the profile's display name, then the full name, then the username.
    """

    user = user or {}
    raw_profile = user.get("profile")
    profile: Mapping[str, Any] = raw_profile if isinstance(raw_profile, Mapping) else {}
    return str(
        profile.get("display_name") or profile.get("real_name") or user.get("real_name") or user.get("name") or ""
    ).strip()


def referenced_users(raw: Mapping[str, Any], conversation: Mapping[str, Any]) -> set[str]:
    """Return the Slack user ids a message's mapping names: its author, its mentions and its conversation's people."""

    current = current_message(raw)[0]
    ids = set(_MENTIONED_USER.findall(str(current.get("text") or "")))
    ids.update(str(item) for item in conversation.get("members") or () if item)
    for value in (current.get("user"), conversation.get("user")):
        if value:
            ids.add(str(value))
    return ids


def mrkdwn_text(
    text: str,
    *,
    users: Mapping[str, Mapping[str, Any]],
    channels: Mapping[str, Mapping[str, Any]],
) -> str:
    """Render Slack ``mrkdwn`` control sequences as the plain text Slack displays.

    ``<@U1>`` becomes ``@Name``, ``<#C1|general>`` ``#general``, ``<!here>``
    ``@here``, and a link its label followed by its URL; Slack's three escaped
    characters (``&lt;``, ``&gt;``, ``&amp;``) are restored last.
    """

    def render(match: re.Match[str]) -> str:
        target, _separator, label = match.group(1).partition("|")
        if target.startswith("@"):
            user_id = target[1:]
            return f"@{user_display_name(users.get(user_id)) or label.lstrip('@') or user_id}"
        if target.startswith("#"):
            channel_id = target[1:]
            return f"#{label or str((channels.get(channel_id) or {}).get('name') or '') or channel_id}"
        if target.startswith("!"):
            special = target[1:].partition("^")[0]
            return label or _SPECIAL_MENTIONS.get(special, "")
        shown = target.removeprefix("mailto:")
        if not label or label in {target, shown, target.partition("://")[2]}:
            return label or shown
        return f"{label} ({shown})"

    rendered = _MRKDWN_TOKEN.sub(render, text)
    return rendered.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def current_message(raw: Mapping[str, Any]) -> tuple[Mapping[str, Any], str]:
    """Unwrap a live-layer ``message_changed`` event to its current message and event subtype.

    Polling already returns current messages, which come back unchanged with an
    empty event subtype.
    """

    subtype = str(raw.get("subtype") or "")
    current = raw.get("message")
    if subtype == "message_changed" and isinstance(current, Mapping):
        return current, subtype
    return raw, ""


def _modality(conversation: Mapping[str, Any]) -> str:
    return "direct" if conversation.get("is_im") or conversation.get("is_mpim") else "group"


def _conversation_title(
    conversation: Mapping[str, Any],
    users: Mapping[str, Mapping[str, Any]],
    *,
    own_id: str,
) -> str:
    """Title a conversation as Slack lists it.

    A direct message is its peer's name; a group DM names its other members
    (``members``, as the backend read them), else Slack's ``mpdm-`` handle; a
    channel is ``#name``.
    """

    if conversation.get("is_im"):
        return user_display_name(users.get(str(conversation.get("user") or "")))
    name = str(conversation.get("name_normalized") or conversation.get("name") or "")
    if conversation.get("is_mpim"):
        others = sorted(str(item) for item in conversation.get("members") or () if item and str(item) != own_id)
        names = [found for user_id in others if (found := user_display_name(users.get(user_id)))]
        return ", ".join(names) if names else name
    return f"#{name}" if name else ""


def _sent_at(timestamp: str) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(timestamp), tz=UTC)
    except OSError, OverflowError, TypeError, ValueError:
        return None

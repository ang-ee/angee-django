"""Slack channel connection services with network preflight before persistence."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.db import transaction
from django.views.decorators.debug import sensitive_variables
from rebac import system_context
from slack_sdk.errors import SlackApiError

from angee.integrate.credentials import CredentialKind
from angee.messaging_integrate_slack.backend import APP_TOKEN_KEY, SlackChannelBackend
from angee.messaging_integrate_slack.identity import response_data

Channel = apps.get_model("messaging", "Channel")
Credential = apps.get_model("integrate", "Credential")

_CREDENTIAL_NAME_MAX_LENGTH = 255


@sensitive_variables("token", "clean_token", "app_token", "clean_app_token")
def create_slack_channel(user: Any, *, name: str, token: str, app_token: str = "") -> Any:
    """Probe a Slack user token (and an optional app-level token), then atomically persist its workspace channel."""

    clean_token = str(token).strip()
    if not clean_token:
        raise ValueError("A Slack User OAuth token is required.")
    requested_name = str(name).strip()
    clean_app_token = _probed_app_token(app_token) if str(app_token).strip() else ""

    # The SDK call is deliberately outside both system_context and transaction:
    # failed auth must leave no credential/channel rows and hold no database lock.
    probe_credential = Credential.objects.prepare_local_credential(
        user,
        kind=CredentialKind.STATIC_TOKEN,
        name="Slack connection probe",
        material={"api_key": clean_token},
    )
    try:
        response = SlackChannelBackend.client_class(token=probe_credential.secret_value()).auth_test()
    except SlackApiError as error:
        raise ValueError("Slack rejected the token or it lacks the required scopes.") from error
    data = response_data(response)
    team_id = str(data.get("team_id") or "").strip()
    own_id = str(data.get("user_id") or "").strip()
    workspace_name = str(data.get("team") or requested_name or team_id).strip()
    if not team_id or not own_id:
        raise ValueError("Slack auth.test returned no workspace or authenticated user id.")

    credential_name = _credential_name(requested_name or workspace_name, team_id)
    with system_context(reason="messaging_integrate_slack.create"), transaction.atomic():
        credential = Credential.objects.create_local_credential(
            user,
            kind=CredentialKind.STATIC_TOKEN,
            name=credential_name,
            material={"api_key": clean_token, **({APP_TOKEN_KEY: clean_app_token} if clean_app_token else {})},
        )
        channel = Channel.objects.create_disconnected(
            user,
            name=workspace_name,
            backend_class=SlackChannelBackend.key,
            subscription_state={"team_id": team_id, "own_id": own_id},
        )
        channel.connect(credential=credential)
    return channel


@sensitive_variables("app_token", "clean_app_token")
def set_slack_app_token(channel: Any, *, app_token: str) -> Any:
    """Probe and store a Slack channel's app-level token, or clear it with ``""``; restart its session.

    The running session reads the token when it opens its connection, so it is
    stopped and started again: with a token it listens over Socket Mode, without
    one it only runs the timed sync.
    """

    if channel.backend_class != SlackChannelBackend.key:
        raise ValueError("Only a Slack channel takes a Slack app-level token.")
    clean_app_token = _probed_app_token(app_token) if str(app_token).strip() else ""
    with system_context(reason="messaging_integrate_slack.set_app_token"):
        credential = channel.fresh_credential()
        if credential is None:
            raise ValueError("This Slack channel has no credential; connect it again.")
        credential.update_material(**{APP_TOKEN_KEY: clean_app_token or None})
        if channel.subscription_state.get("desired") == channel.LiveState.LIVE:
            channel.stop_live()
            channel.start_live()
    return channel


@sensitive_variables("app_token", "clean")
def _probed_app_token(app_token: str) -> str:
    """Return the app-level token once Slack confirms it may open a Socket Mode connection."""

    clean = str(app_token).strip()
    if not clean.startswith("xapp-"):
        raise ValueError("A Slack app-level token starts with xapp-.")
    try:
        SlackChannelBackend.client_class(token=clean).apps_connections_open(app_token=clean)
    except SlackApiError as error:
        raise ValueError(
            "Slack rejected the app-level token; enable Socket Mode and generate a token with connections:write.",
        ) from error
    return clean


def _credential_name(name: str, team_id: str) -> str:
    """Return a stable workspace-scoped local credential name."""

    suffix = f" ({team_id})"
    prefix = f"Slack — {name}"
    return f"{prefix[: _CREDENTIAL_NAME_MAX_LENGTH - len(suffix)]}{suffix}"

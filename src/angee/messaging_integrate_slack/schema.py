"""GraphQL connect and app-token actions for the Slack channel backend."""

from __future__ import annotations

from typing import cast

import strawberry
from django.apps import apps
from django.views.decorators.debug import sensitive_variables

from angee.graphql.actions import ActionResult, authorized_action_target, session_user
from angee.graphql.ids import PublicID
from angee.iam.permissions import ADMIN_PERMISSION_CLASSES
from angee.messaging.schema import ChannelType
from angee.messaging_integrate_slack.connect import create_slack_channel, set_slack_app_token

Channel = apps.get_model("messaging", "Channel")


@strawberry.type
class MessagingSlackMutation:
    """Console action for connecting Slack workspace channels."""

    @strawberry.mutation(permission_classes=ADMIN_PERMISSION_CLASSES)
    def connect_slack_channel(
        self,
        info: strawberry.Info,
        name: str,
        token: str,
        app_token: str = "",
    ) -> ChannelType:
        """Verify a Slack user token, and an optional app-level token for live events, then create its channel."""

        return cast(
            ChannelType,
            create_slack_channel(session_user(info), name=name, token=token, app_token=app_token),
        )

    @strawberry.mutation(permission_classes=ADMIN_PERMISSION_CLASSES)
    @sensitive_variables("app_token")
    def update_slack_app_token(self, info: strawberry.Info, id: PublicID, app_token: str) -> ActionResult:
        """Set a Slack channel's app-level token for live Socket Mode events, or clear it with ``""``.

        The channel's writer verifies the token with Slack before it is stored;
        the running session notices the change and restarts to open (or drop)
        its Socket Mode connection.
        """

        channel = authorized_action_target(info, Channel, id, "write")
        set_slack_app_token(channel, app_token=app_token)
        if app_token.strip():
            return ActionResult(ok=True, message="Slack messages arrive live once the channel's session restarts.")
        return ActionResult(
            ok=True, message="Slack messages arrive on the channel's sync interval once its session restarts."
        )


schemas = {
    "console": {
        "mutation": [MessagingSlackMutation],
    },
}

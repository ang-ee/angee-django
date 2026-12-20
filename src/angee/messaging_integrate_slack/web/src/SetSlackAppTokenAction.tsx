import { ConditionalMutationButton, isConnectedOrPaused } from "@angee/integrate";
import { useMessagingT } from "@angee/messaging";
import * as React from "react";

/** The record field {@link SetSlackAppTokenAction} waits for: the lifecycle verb's eligibility. */
export const SET_SLACK_APP_TOKEN_FIELDS = ["can_disconnect"] as const;

/**
 * Set or clear a Slack channel's app-level token (`update_slack_app_token`).
 *
 * With a token, Slack pushes messages over Socket Mode and they land within
 * seconds; an empty token returns the channel to its timed sync alone. The
 * server verifies the token with Slack before storing it; the running session
 * notices the change and restarts with it.
 */
export function SetSlackAppTokenAction(): React.ReactElement {
  const t = useMessagingT();
  return (
    <ConditionalMutationButton
      field="update_slack_app_token"
      label={t("channel.slack.appTokenButton")}
      glyph="auth"
      when={isConnectedOrPaused}
      transient
      args={[
        {
          name: "app_token",
          label: t("channel.slack.appToken"),
          widget: "password",
          autoComplete: "new-password",
          placeholder: t("channel.slack.appTokenPlaceholder"),
          description: t("channel.slack.appTokenHelp"),
          optional: true,
        },
      ]}
    />
  );
}

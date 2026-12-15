export const enMessagingSlackMessages: Record<string, string> = {
  "channel.slack.button": "Connect Slack",
  "channel.slack.title": "Connect Slack",
  "channel.slack.description":
    "Create an internal Slack app from the manifest shipped with this addon, choose your workspace, install it, then paste its User OAuth token and, for live messages, an app-level token.",
  "channel.slack.namePlaceholder": "Acme workspace",
  "channel.slack.token": "User OAuth token",
  "channel.slack.tokenPlaceholder": "xoxp-…",
  "channel.slack.tokenHelp":
    "At Slack Apps, choose Create New App → From an app manifest, paste slack-app-manifest.yaml, install the app to your workspace, and copy the User OAuth token.",
  "channel.slack.appsLink": "Open Slack Apps",
  "channel.slack.appToken": "App-level token (optional)",
  "channel.slack.appTokenPlaceholder": "xapp-…",
  "channel.slack.appTokenHelp":
    "For messages that arrive within seconds: in the app's Basic Information, generate an app-level token with connections:write. Without one, the channel reads Slack on its sync interval.",
  "channel.slack.appToken.button": "Set app token",
};

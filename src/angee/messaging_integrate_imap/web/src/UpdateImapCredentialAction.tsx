import { ConditionalMutationButton, isConnectedOrPaused, type ConditionalMutationButtonContext } from "@angee/integrate";
import { useMessagingT } from "@angee/messaging";
import * as React from "react";

/**
 * The record fields {@link UpdateImapCredentialAction} waits for: the lifecycle
 * verb's eligibility, and whether the session user chooses what the channel signs in with.
 */
export const UPDATE_IMAP_CREDENTIAL_FIELDS = ["can_disconnect", "can_choose_credential"] as const;

/**
 * Whether the server admits signing this channel in with a password: a connected
 * or paused channel (`can_disconnect`) whose owner, holding `write`, is the session
 * user (`can_choose_credential`, the rule `sign_in_with_password` enforces).
 */
export const canSignInWithPassword = (context: ConditionalMutationButtonContext): boolean =>
  isConnectedOrPaused(context) && context.record.can_choose_credential === true;

/**
 * Sign an IMAP channel in with a username and password: re-entered in place, or
 * switched to from an OAuth account (`update_imap_channel_credential`, the
 * channel's `sign_in_with_password`).
 *
 * The IMAP vendor owns the credential shape (Basic auth) and the verb; the shared
 * conditional button owns the record-chrome dispatch, and its typed-args dialog
 * collects the login and binds the server's in-band refusal. It shows only where
 * the server admits it ({@link canSignInWithPassword}). Follow it with the shared
 * Test connection.
 */
export function UpdateImapCredentialAction(): React.ReactElement {
  const t = useMessagingT();
  return (
    <ConditionalMutationButton
      field="update_imap_channel_credential"
      label={t("channel.imap.credential.button")}
      glyph="auth"
      when={canSignInWithPassword}
      transient
      args={[
        { name: "username", label: t("channel.imap.username") },
        { name: "password", label: t("channel.imap.password"), widget: "password", autoComplete: "new-password" },
      ]}
    />
  );
}

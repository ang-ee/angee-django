# Register the deployment's Microsoft client

One Microsoft OAuth client per deployment connects personal Microsoft accounts:
Outlook.com, Hotmail and Live mailboxes. The `integrate_microsoft` addon seeds it
as the `microsoft` OAuth client with the Microsoft identity platform's endpoints
for personal accounts (the `consumers` authority), its claims and scope catalogue,
and leaves its client id and secret blank. Each deployment registers its own
application in Microsoft Entra and pastes the two values into that row.

Outlook.com refuses password and app-password sign-in from other mail apps, so an
Outlook mailbox connects with an account. The Microsoft preset declares Outlook's
IMAP server and scope (`MicrosoftType.imap_access`): on **Messaging > Channels**,
**Connect with a Microsoft account** opens Microsoft's account chooser asking for
mail access, and the mailbox becomes its own channel reading
`outlook.office365.com` with that account, as a Gmail mailbox does with Google.

Every grant asks for `openid email profile offline_access`: Microsoft issues a
refresh token only for `offline_access`, and replaces it on every refresh.

## Register the application

1. In the [Microsoft Entra admin center](https://entra.microsoft.com/), open
   **App registrations > New registration**.
2. Name it, and under **Supported account types** choose **Personal Microsoft
   accounts only**. The preset signs in through the personal-accounts authority;
   a work or school tenant sets its own authority's endpoints on the client row.
3. Add a redirect URI of platform **Web**:
   `https://<console-host>/integrate/oauth/callback`. Microsoft accepts HTTPS
   redirects, and `http://localhost` for a local stack.
4. Copy the **Application (client) ID** from the overview.
5. Under **Certificates & secrets**, create a client secret and copy its
   **Value** when Microsoft shows it: it is displayed only once. Note its expiry
   date (at most 24 months); see [Keep the client alive](#keep-the-client-alive).
6. Optionally, under **API permissions > Microsoft Graph > Delegated
   permissions**, add `IMAP.AccessAsUser.All`, `offline_access`, `openid`,
   `email` and `profile`. Personal accounts grant these when they connect, so
   listing them only shows them on the registration; no admin consent is
   needed.

## Configure the deployment

Paste the client id and secret into the `microsoft` OAuth client in the console
(**Integrations > OAuth > OAuth providers**), exactly as Microsoft shows them; the
same rules as for [Google's client](google-oauth-client.md#configure-the-deployment)
apply to stray characters. The row reads `needs_client` until a well-formed client
id is set, and `ready` afterwards. A host that keeps secrets in its environment
declares the client in `ANGEE_INTEGRATE_OAUTH_CLIENTS` instead and syncs it with
`manage.py oauth_clients`.

## Keep the client alive

- A client secret expires on the date chosen when it was created. Create a new
  secret before then and paste it into the row; until a new secret is set, every
  token refresh fails and each connection asks to reconnect.
- Rotate the secret on the existing registration; never replace the
  registration. Microsoft identifies a personal account (`sub`) per
  registration, so a new registration gives every connected account a new id,
  and reconnecting it adds a second account instead of renewing the first.
- A refresh token stops working when the user revokes the application's access
  at [account.live.com/consent/Manage](https://account.live.com/consent/Manage),
  or has not used it for 90 days. The connection then asks the user to reconnect.

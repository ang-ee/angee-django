import { createNamespaceT } from "@angee/ui/i18n";

// English fallback strings for the integrate addon's hard-coded UI copy. The host
// runtime owns the active translations; these are the defaults used when a key is
// missing — model-driven `<Column>`/`<Field>` labels stay metadata-driven and are
// not listed here. Keys are dotted within the `integrate` namespace.
// The addon that owns a vendor owns its connect label; this addon supplies
// optional generic defaults and the shared authorization dialog copy.
export const enIntegrateMessages: Record<string, string> = {
  "credentials.action.replaceSecret": "Replace secret",
  "credentials.replace.confirmTitle": "Replace this credential's secret?",
  "credentials.replace.confirmBody": "Attached integrations will use the new material. Cached tokens will be discarded.",
  "connect.action": "Connect",
  "connect.reconnect": "Reconnect",
  "connect.connected": "Connection saved",
  "connect.startError": "Could not start authorization",
  "connectWithAccount.account": "Account",
  "connectWithAccount.use": "Use this account",
  "connectWithAccount.empty": "No connected account can read this source yet.",
  "connectWithAccount.unconfigured": "This connection isn't configured yet. An administrator must set up its OAuth client.",
  "connectWithAccount.configure": "Set up OAuth providers",
  "connectWithAccount.connect": "Connect another account",
  "connectWithAccount.submit": "Connect",
  "connectWithAccount.submitting": "Connecting…",
  "connection.retryDiscovery": "Retry discovery",
  "connection.test": "Test connection",
  "sync.status": "Sync status",
  "sync.activity": "Current activity",
  "sync.observedCount": "Records observed",
  "sync.currentCount": "Records current",
  "sync.nextSync": "Next scheduled sync",
  "sync.runStage": "Run stage",
  "sync.lastRunItems": "Items in last successful run",
  "sync.lastCompleted": "Last successful sync",
  "sync.diagnostics": "Diagnostics",
  "streams.source": "Source",
  "streams.problem": "Problem",
  "sources.connection": "Connection",
  "streams.title": "Streams",
  "streams.openFailures": "Open failures",
  "streams.links": "Links",
  "streams.openLinks": "Open links",
  "streams.history": "History",
  "streams.pin": "Pin",
  "streams.unpin": "Unpin",
  "streams.resync": "Resync",
  "streams.resyncConfirm.title": "Resync this stream?",
  "streams.resyncConfirm.body":
    "The next sync cycle starts a new generation and verifies a fresh baseline. Existing links are retained.",
  "streams.resolve": "Resolve",
  "streams.keepRemote": "Keep remote",
  "streams.keepLocal": "Keep local",
  "streams.keepRemoteConfirm.title": "Keep the remote record?",
  "streams.keepRemoteConfirm.body": "The remote record will overwrite local changes. This cannot be undone.",
  "streams.keepLocalConfirm.title": "Keep the local record?",
  "streams.keepLocalConfirm.body": "The local record will overwrite remote changes. This cannot be undone.",
  "streams.retry": "Retry",
  "streams.target": "Target",
  "streams.openTarget": "Open target",
  "streams.targetUnavailable": "Target unavailable",
  "sources.title": "Sources",
  "sources.loading": "Loading sources…",
  "sources.empty": "No sources are attached to this record.",
  "sources.never": "Never",
  "streams.back": "Back to streams",
  "streams.scope": "{key} · {partition}",
  "streams.cursor.items_one": "{count} item",
  "streams.cursor.items_other": "{count} items",
  "streams.cursor.object": "Object",
  "streams.cursor.empty": "—",
  "lifecycle.pause": "Pause",
  "lifecycle.resume": "Resume",
  "lifecycle.reconnect": "Reconnect",
  "lifecycle.disconnect": "Disconnect",
  "lifecycle.disconnectConfirm.title": "Disconnect this integration?",
  "lifecycle.disconnectConfirm.body":
    "It stops syncing and its live session ends. Its configuration is kept, so you can connect it again later.",

  // Shared list/group column labels.
  "col.type": "Type",
  "col.vendor": "Vendor",
  "col.credential": "Credential",
  "col.lastError": "Last error",

  // Integrations page.
  "integrations.typeGroup": "Type",
  "integrations.targetState": "Availability",
  "integrations.record.loading": "Opening integration…",
  "integrations.record.unavailable": "Integration unavailable",
  "integrations.add.loading": "Loading integration types…",
  "integrations.add.loadError": "Could not load integration types.",
  "integrations.add.title": "Add integration",
  "integrations.add.description": "Choose the kind of integration to add.",
  "integrations.add.none": "No integration types are available to you.",
  "integrations.add.connectDescription": "Continue to its connection setup.",
  "integrations.add.back": "Back",
  "integrations.add.choose": "Choose",
  "integrations.add.continue": "Continue",
  // Webhooks page.
  "webhooks.filters": "Filters",
  "webhooks.sendTest": "Send test event",
  "webhooks.rotateSecret": "Rotate secret",
  "webhooks.rotateConfirmBody": "This replaces the signing secret. Update your receivers with the new secret so they can verify future deliveries.",
  "webhooks.rotateFailed": "Could not rotate the signing secret.",
  "webhooks.newSecretTitle": "New signing secret",
  "webhooks.newSecretBody": "Copy this now — it is shown only once.",
  "webhooks.signingSecret": "Signing secret",
  "webhooks.rotated": "Signing secret rotated.",
  // --- Connect surface (outbound OAuth: providers, accounts, credentials) ---
  // Integrate owns outbound account connection; login copy belongs to its login addon.
  // OAuth providers page — form-section labels and actions.
  "providers.group.client": "Client",
  "providers.clientCredentialProblem": "Why this client cannot connect",
  "providers.group.endpoints": "Endpoints",
  "providers.group.behavior": "Behavior",
  "providers.group.scopes": "Scopes",
  "providers.group.claims": "Claims",
  "providers.group.oauthMetadata": "OAuth metadata",
  "providers.action.connect": "Connect account",
  "providers.action.discover": "Discover endpoints",
  "providers.discover.done": "Discovered endpoints.",
  "providers.connect.startError": "Could not start account connection.",
  "providers.connect.redirecting": "Redirecting…",
  "providers.connect.openAuthorize": "Open the authorization page",
  "providers.connect.instructions": ", approve, then paste the code it shows below.",
  "providers.connect.codeLabel": "Authorization code",
  "providers.connect.codePlaceholder": "code#state",
  "providers.connect.codeIncomplete":
    "That code looks incomplete — paste the full value the page showed.",
  "providers.connect.codeMismatch":
    "That code is from a different attempt — start the connection again.",
  "providers.connect.stateIncomplete":
    "Connection state is incomplete — start the connection again.",
  "providers.connect.connected": "Account connected.",

  // Credentials page — form-section labels and actions.
  "credentials.create.namePlaceholder": "e.g. GitHub PAT",
  "credentials.create.kind": "Kind",
  "credentials.create.kind.staticToken": "Static token",
  "credentials.create.kind.sshKey": "SSH key",
  "credentials.create.kind.jwtBearer": "JWT bearer (signing key)",
  "credentials.create.apiToken": "API token",
  "credentials.create.username": "Username",
  "credentials.create.password": "Password",
  "credentials.create.appId": "Application ID",
  "credentials.create.appSecret": "Application secret",
  "credentials.create.apiTokenPlaceholder": "Paste the static token",
  "credentials.create.privateKey": "Private key",
  "credentials.create.privateKeyPlaceholder": "Paste the private key (PEM)",
  "credentials.create.keyFile": "Key file",
  "credentials.create.keyFilePlaceholder":
    "Paste the provider's JSON key file, such as a Google service-account key",
  "credentials.group.health": "Health",
  "credentials.action.refresh": "Refresh token",
  "credentials.refresh.done": "Token refreshed.",
  "credentials.action.reveal": "Reveal secret",
  "credentials.reveal.noSecret": "This credential has no stored secret to reveal.",
  "credentials.reveal.title": "Credential secret",
  "credentials.reveal.body":
    "Copy it now — it is shown on request only and never kept in the form.",
  "credentials.reveal.secretLabel": "Secret",

  // External accounts page — form-section labels.
  "externalAccounts.group.identity": "Identity",
  "externalAccounts.provider": "Provider",

  // Account-connect callback page.
  "connectCallback.completing": "Connecting account…",
  "connectCallback.confirming": "Your account connection is being confirmed.",
  "connectCallback.failedTitle": "Could not connect account",
  "connectCallback.backToProviders": "Back to providers",
  "connectCallback.browserOnly":
    "The account callback can only be completed in a browser.",
  "connectCallback.missingInfo":
    "The account callback is missing required information.",
  "connectCallback.completeError": "Could not connect account.",
};

// A translator bound to the `integrate` namespace: resolves against the host
// runtime's merged i18n first, then falls back to the bundled English. Thin alias
// over the shared `createNamespaceT` owner, so the copy still renders provider-less.
export const useIntegrateT = createNamespaceT("integrate", enIntegrateMessages);

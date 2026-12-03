// English message bundle for the `agents` namespace. Components resolve these
// through `useAgentsT()` (below); the addon manifest contributes the bundle under
// `i18n.agents`. Keys are dotted by page. Metadata-driven field/column labels
// live in the SDL, not here — only bespoke component copy is routed.

import { createNamespaceT } from "@angee/ui/i18n";

export const enAgentsMessages: Record<string, string> = {
  // AgentsPage — bespoke column and form-section labels and record tabs.
  "agent.eyebrow": "Agent",
  "agent.eyebrowTemplate": "Agent template",
  "agent.columnRuntime": "Runtime",
  "agent.modelTemplates": "Model & operator templates",
  "agent.modelPrivate": "Model configured (details restricted)",
  "agent.tools": "Tools",
  "agent.toolRuntimeEligibility": "The runtime determines which selected tools can run.",
  "agent.nativeReadToolsOnly": "This runtime accepts only selected native read tools.",
  "agent.toolDataAccess": "Angee data access follows the agent’s permissions.",
  "agent.mcpServersDescription": "Connect MCP servers to the agent.",
  "agent.resourceReaderDescription": "Enable the generated resource readers.",
  "agent.provisioningInputs": "Provisioning inputs",
  "agent.tabService": "Service",
  "agent.tabWorkspace": "Workspace",
  "agent.tabChat": "Chat",
  "agent.chatUnavailable": "This agent is currently unavailable for chat.",
  "agent.noChatAgent": "No agent yet",
  "agent.rosterFailed": "Could not load the agents available to chat.",
  "agent.browseTemplates": "Browse agent templates",
  "agent.createFromTemplate": "Create my agent",

  "home.greeting": "What do you want to do, {name}?",
  "home.greetingAnonymous": "What do you want to do?",
  "home.intro": "I'm {name}, your chief of staff. Let's make progress on what matters to you.",
  "home.setup": "Choose a model and provision Angee to start a conversation.",
  "home.unavailable": "Choose from the templates available to you to create your assistant.",
  "home.setupAction": "Set up Angee",
  "home.configure": "Configure Angee",
  "home.loadFailed": "Could not load your assistant.",

  // AgentChat — the live ACP chat surface (header, composer, conversation menu).
  "chat.title": "Agent",
  "chat.resolving": "Connecting to your agent…",
  "chat.empty": "Ask the agent about your work.",
  "chat.placeholder": "Message the agent…",
  "chat.namedPlaceholder": "Message {name}…",
  "chat.send": "Send",
  "chat.stop": "Stop",
  "chat.copy": "Copy",
  "chat.tool": "Tool",
  "chat.toolSources": "Tool sources",
  "chat.toolInterrupted": "Interrupted",
  "chat.scrollToBottom": "Scroll to latest",
  "chat.commands": "Slash commands",
  "chat.commandsEmpty": "No matching commands",
  "chat.attach": "Attach image",
  "chat.removeAttachment": "Remove attachment",
  "chat.viewAttachment": "Current view",
  "chat.attachView": "Attach current view",
  "chat.inspectContext": "View context",
  "chat.newConversation": "New conversation",
  "chat.closeConversation": "Close conversation",
  "chat.closeTitle": "Close this conversation?",
  "chat.readOnlySession": "Read-only conversation",
  "chat.closedSession": "This conversation is closed.",
  "chat.reconnect": "Reconnect",
  "chat.settings": "Session settings",
  // Dense top bar: the agent (session/thread) chooser + the ⋯ overflow menu.
  "chat.switchAgent": "Switch agent",
  "chat.chooseAgent": "Choose an agent",
  "chat.agentWithOwner": "{name} · {owner}",
  "chat.conversationOptions": "Conversation options",
  "chat.model": "Model",
  "chat.sessionTools": "Tools",
  "chat.chooseTools": "Choose tools",
  "chat.searchTools": "Search tools",
  "chat.noMatchingTools": "No matching tools",
  "chat.settingsUpdateFailed": "Could not update the session settings.",
  "chat.viewLabel": "View",
  "chat.viewOf": "{kind} · {type}",
  "chat.mcpServers": "MCP servers",
  "chat.context": "System context",
  "chat.contextLoading": "Loading view context…",
  "chat.contextEmpty": "There is no context preview for this view.",
  "chat.contextFailed": "Could not load the view context.",
  "access.title": "Data access",
  "access.scope": "Access changes apply to {name} across all conversations.",
  "access.currentView": "Current view",
  "access.startFailed": "Could not start a conversation.",
  "access.noSession": "Start a conversation to check the agent’s access.",
  "access.checking": "Checking the agent’s access…",
  "access.failed": "Could not check the agent’s data access.",
  "access.unavailable": "The current view or conversation is unavailable to check.",
  "access.restricted": "Deployment policy blocks this agent from using the current view.",
  "access.collection": "No specific records are attached. Open a record to check whether the agent can read it.",
  "access.readable": "The agent can read this record.",
  "access.denied": "The agent cannot read this record.",
  "access.selectionReadable": "The agent can read the selected records.",
  "access.selectionDenied": "The agent lacks read access to one or more selected records.",
  "access.inventory": "Visible direct and group grants",
  "access.inventoryDescription": "The agent may also have access through inherited permissions.",
  "access.noVisibleGrants": "No direct or group grants are visible to you.",
  "access.inventoryUnavailable": "Only agent managers can view its grants.",
  "access.refresh": "Refresh access",
  "access.previousGrants": "Previous grants",
  "access.nextGrants": "Next grants",
  "chat.status.idle": "Idle",
  "chat.status.connecting": "Connecting…",
  "chat.status.ready": "Ready",
  "chat.status.error": "Error",
  "chat.status.closed": "Disconnected",
  "chat.connectFailed": "Failed to connect to the agent.",
  "chat.responseFailed": "The agent did not respond.",
  "chat.unsupportedProtocol": "This agent uses an unsupported chat protocol.",
  "chat.turnFailed": "The agent could not complete this turn. You can send another message.",
  "chat.failed": "Failed",
  "chat.turnStopped": "The agent stopped before completing this turn. You can send another message.",
  "chat.messageNotSent": "Your message was not sent. Try again when the agent is connected.",
  "chat.modelUnavailable": "The selected model {model} is unavailable in this session.",
  "permission.title": "Tool permission",
  "permission.approve": "Approve",
  "permission.approveAlways": "Always approve",
  "permission.reject": "Reject",
  "permission.rejectAlways": "Always reject",
  "permission.reason": "Reason (optional)",

  // AgentSessionsPage — the full-page sessions view (left rail + conversation).
  "sessions.railLabel": "Available agents",
  "sessions.chooseConversation": "Open a conversation",
  "sessions.sessionsLabel": "Sessions",
  "sessions.create": "New session",
  "sessions.loadMore": "Load more sessions",
  "sessions.live": "Live session",
  "sessions.untitled": "Untitled session",
  "sessions.selectionUnavailable": "This session is unavailable.",
  "sessions.opening": "Opening conversation…",
  "sessions.unavailable": "This agent does not support session history.",
  "sessions.listFailed": "Could not load this agent's sessions.",
  "sessions.retry": "Retry",

  // Collection facets shared by the agents catalogue surfaces.
  "facet.vendor": "Vendor",
  "facet.source": "Source",
  "facet.repository": "Repository",
  "facet.server": "Server",

  // McpPage — bespoke form-section labels.
  "mcp.endpoint": "Endpoint",

  // InferencePage — actions and bespoke form-section labels.
  "inference.refreshModels": "Refresh models",
  "inference.backend": "Backend",
  "inference.catalogue": "Catalogue",
  "inference.provider": "Provider",
  "inference.credential": "Credential",
  "inference.connect.action": "Connect",
  "inference.connect.startError": "Could not start provider connection.",
  "inference.connect.connected": "Provider connected.",

  // AgentProvisioning — the embedded provisioning panel.
  "provisioning.loading": "Loading…",
  "provisioning.saveFirst": "Save the agent to provision it.",
  "provisioning.intro":
    "Render this agent into an operator workspace and service from its templates.",
  "provisioning.provision": "Provision",
  "provisioning.deprovision": "Deprovision",
  "provisioning.reprovision": "Reprovision",
  "provisioning.needsTemplate": "Set a workspace template on this agent first.",
  "provisioning.activityWaiting": "Waiting for the operator to create a workspace.",
  "provisioning.activityWaitingService": "Waiting for the operator to create a service.",
  "provisioning.workspaceSources": "Sources",
  "provisioning.workspaceSourcesEmpty": "No workspace sources reported yet.",
  "provisioning.serviceLogs": "Service logs",
  "provisioning.none": "None",
  "provisioning.deprovisionTitle": "Deprovision agent?",
  "provisioning.deprovisionBody":
    "The operator workspace and its services will be destroyed. This cannot be undone.",
  "provisioning.deprovisionBody.workspace":
    "The operator workspace “{name}” and the service mounting it are destroyed if they check out as this agent's; otherwise they are left in place and only this agent's record of them is cleared. This cannot be undone.",
  "provisioning.deprovisionBody.service":
    "This agent's workspace is destroyed, and the operator service “{name}” with it if the service mounts that workspace; otherwise the service is left in place. This cannot be undone.",
  "provisioning.reprovisionTitle": "Rebuild the agent's service?",
  "provisioning.reprovisionBody":
    "The service is destroyed and rendered again from this agent's current settings and credentials. The workspace and its files are kept.",
  "provisioning.adopt": "Adopt existing",
  "provisioning.adoptTitle.workspace": "Adopt the existing workspace?",
  "provisioning.adoptTitle.service": "Adopt the existing service?",
  "provisioning.adoptBody.workspace":
    "This agent takes over the operator workspace “{name}” and the service mounting it. The container is kept as it is, with the configuration and credentials it was created with, and started only if stopped. Reprovision afterwards to rebuild the service from this agent's current settings. The operator does not report which agent created a service, so the service is taken over because it mounts this workspace.",
  "provisioning.adoptBody.service":
    "This agent takes over the operator service “{name}”, which mounts this agent's workspace. The container is kept as it is, with the configuration and credentials it was created with, and started only if stopped. Reprovision afterwards to rebuild it from this agent's current settings. The operator does not report which agent created a service, so it is taken over because it mounts this workspace.",
  "provisioning.replace": "Replace existing",
  "provisioning.replaceTitle.workspace": "Replace the existing workspace?",
  "provisioning.replaceTitle.service": "Replace the existing service?",
  "provisioning.replaceBody.workspace":
    "The operator workspace “{name}”, its files and the service mounting it are destroyed, then this agent is provisioned afresh. This cannot be undone.",
  "provisioning.replaceBody.service":
    "The operator service “{name}” and this agent's workspace are destroyed, then this agent is provisioned afresh. This cannot be undone.",
  "provisioning.conflict.workspace":
    "The operator already has a workspace named “{name}” that this agent does not record: adopt it, replace it, or deprovision to clear the record.",
  "provisioning.conflict.service":
    "The operator already has a service named “{name}” that this agent does not record: adopt it, replace it, or deprovision to clear the record.",
  "provisioning.conflictSources": "Sources of the existing workspace",
  "provisioning.conflictLogs": "Logs of the existing service",

  // SourcesPage — skill-source form.
  "sources.pointer": "Pointer",
  "sources.refreshSkills": "Refresh skills",
};

// A translator bound to the `agents` namespace: resolves against the host
// runtime's merged i18n first, then falls back to the bundled English. Thin alias
// over the shared `createNamespaceT` owner, so the copy still renders provider-less.
export const useAgentsT = createNamespaceT("agents", enAgentsMessages);

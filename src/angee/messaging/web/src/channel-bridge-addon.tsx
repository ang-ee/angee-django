import { defineBaseAddon } from "@angee/app";
import {
  ConditionalMutationButton,
  INTEGRATION_DISCONNECT_ACTION_ID,
  INTEGRATION_RESUME_ACTION_ID,
  integrationLifecycleIs,
  isConnectedOrPaused,
  type IntegrationLifecycleToken,
} from "@angee/integrate";
import type { ContainersDeclaration } from "@angee/ui/runtime";
import type { ReactNode } from "react";

import { CHANNEL_MODEL } from "./documents";
import { useMessagingT } from "./i18n";
import { ChannelPairingAction } from "./PairingDialog";

/**
 * One vendor-owned record verb in the channel form's overflow menu, shown only
 * on the vendor's own rows (`impl`). The vendor renders the verb itself —
 * typically `ConditionalMutationButton` over its own generated action, with
 * `args` when the verb collects input (re-entering a login).
 */
export interface ChannelRecordAction {
  /** Child id in the vendor addon's namespace (`<addon id>.<verb>`). */
  id: string;
  /** Order among the record verbs; messaging's shared lifecycle verbs sit at 10–14. */
  sequence: number;
  content: ReactNode;
  requiredFields?: readonly string[];
}

/** One more vendor-owned connect verb on the Channels toolbar, its own child so others can order or narrow it. */
export interface ChannelConnectAction {
  /** Child id in the vendor addon's namespace (`<addon id>.<verb>`). */
  id: string;
  /** Order on the toolbar, beside the vendor's main connect verb. */
  sequence: number;
  content: ReactNode;
}

export interface ChannelPollBridgeAddonOptions {
  /** Stable addon id; also owns the connect contribution id. */
  id: string;
  /** Channel backend registry key. */
  key: string;
  /** Toolbar contribution order. */
  sequence: number;
  /** Vendor-owned channel creation action. */
  connectAction: ReactNode;
  /** Further vendor-owned creation verbs, each a toolbar child of its own (a mailbox read with an account). */
  connectActions?: readonly ChannelConnectAction[];
  /** Explicit messaging-namespace contribution. */
  i18n: { messaging: Record<string, string> };
  /** Vendor-owned record verbs, rendered only on this backend's channel rows. */
  recordActions?: readonly ChannelRecordAction[];
}

export interface ChannelBridgeAddonOptions extends ChannelPollBridgeAddonOptions {
  /** Messaging-namespace QR instruction key. */
  instructionKey?: string;
  /** Optional specialization of the generic retained-material disconnect verb. */
  disconnectAction?: ReactNode;
}

/**
 * Declare one live channel vendor's complete rendered-addon manifest.
 *
 * Messaging owns the channel model, pairing dialog, lifecycle verb layout, and
 * channel navigation. A vendor supplies only its identifiers, create action,
 * copy, and scan instruction; every record verb is scoped to the vendor's impl
 * key so it specializes the shared Integration actions for those rows only.
 */
export function defineChannelBridgeAddon({
  id,
  key,
  sequence,
  connectAction,
  connectActions = [],
  i18n,
  instructionKey,
  disconnectAction = <ChannelDisconnectAction />,
  recordActions = [],
}: ChannelBridgeAddonOptions) {
  const pairingAction = (
    lifecycle: IntegrationLifecycleToken,
    labelKey: string,
    resumeOnOpen?: boolean,
  ): ReactNode => (
    <ChannelPairingAction
      labelKey={labelKey}
      {...(instructionKey ? { instructionKey } : {})}
      {...(resumeOnOpen ? { resumeOnOpen: true } : {})}
      when={integrationLifecycleIs(lifecycle)}
    />
  );

  return defineBaseAddon({
    id,
    i18n,
    containers: channelContainers({ id, sequence, connectAction, connectActions, key, recordActions, toolbar: {
      // Pairing replaces Integration's resume and disconnect on this vendor's rows only.
      [`${id}.connect`]: { impl: key, sequence: 10, content: pairingAction("disconnected", "channel.pairing.connect", true) },
      [`${id}.pairing`]: { impl: key, sequence: 10, content: pairingAction("connected", "channel.pairing.status") },
      [`${id}.resume`]: {
        variant: { of: INTEGRATION_RESUME_ACTION_ID, impl: key },
        sequence: 12,
        content: pairingAction("paused", "channel.pairing.resume", true),
      },
    }, menu: {
      [`${id}.disconnect`]: { variant: { of: INTEGRATION_DISCONNECT_ACTION_ID, impl: key }, sequence: 13, requiredFields: ["can_disconnect"], content: disconnectAction },
    } }),
  });
}

/** Declare one poll channel vendor's connect and record-action contributions. */
export function defineChannelPollBridgeAddon({
  id,
  key,
  sequence,
  connectAction,
  connectActions = [],
  i18n,
  recordActions = [],
}: ChannelPollBridgeAddonOptions) {
  return defineBaseAddon({
    id,
    i18n,
    containers: channelContainers({ id, sequence, connectAction, connectActions, key, recordActions }),
  });
}

type ChannelActionChildren = Record<`${string}.${string}`, { content: ReactNode; sequence: number; requiredFields?: readonly string[]; impl?: string; variant?: { of: string; impl: string } }>;

interface ChannelContainersOptions {
  id: string;
  sequence: number;
  connectAction: ReactNode;
  connectActions: readonly ChannelConnectAction[];
  key: string;
  recordActions: readonly ChannelRecordAction[];
  /** The vendor's own form verbs. */
  toolbar?: ChannelActionChildren;
  /** The vendor's menu verbs besides its record actions. */
  menu?: ChannelActionChildren;
}

/**
 * One vendor's channel children: its connect verbs on the Channels toolbar, its
 * own form verbs, and its menu verbs scoped to its rows. A further connect verb
 * whose id is already a child (the main connect verb's, another's) is refused,
 * never replacing it.
 */
function channelContainers({
  id,
  sequence,
  connectAction,
  connectActions,
  key,
  recordActions,
  toolbar = {},
  menu = {},
}: ChannelContainersOptions): ContainersDeclaration {
  const vendorVerbs = Object.fromEntries(recordActions.map(({ id: verb, sequence: order, content, requiredFields }) => [verb, { impl: key, sequence: order, content, ...(requiredFields ? { requiredFields } : {}) }]));
  const connectVerbs: Record<string, { sequence: number; content: ReactNode }> = { [`${id}.connect`]: { sequence, content: connectAction } };
  for (const { id: verb, sequence: order, content } of connectActions) {
    if (verb in connectVerbs) {
      throw new Error(`Channel bridge "${id}" declares the connect verb "${verb}" twice.`);
    }
    connectVerbs[verb] = { sequence: order, content };
  }
  return {
    "messaging.channels#toolbar": connectVerbs,
    ...(Object.keys(toolbar).length ? { [`${CHANNEL_MODEL}#actions`]: toolbar } : {}),
    [`${CHANNEL_MODEL}#actions-menu`]: { ...menu, ...vendorVerbs },
  } as ContainersDeclaration;
}

/** Default disconnect for live channels whose reusable pairing material remains. */
function ChannelDisconnectAction() {
  const t = useMessagingT();

  return (
    <ConditionalMutationButton
      field="disconnect_channel"
      label={t("channel.pairing.disconnect")}
      variant="danger"
      when={isConnectedOrPaused}
      confirm={{
        title: t("channel.pairing.disconnectConfirm.title"),
        body: t("channel.pairing.disconnectConfirm.body"),
        danger: true,
      }}
    />
  );
}

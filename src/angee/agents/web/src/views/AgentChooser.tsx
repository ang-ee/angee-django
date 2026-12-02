import * as React from "react";
import { SelectPrimitive, StatusDot, statusLabel as formatStatus, useStatusTone } from "@angee/ui";

import { useAgentsT } from "../i18n";
import type { AcpStatus } from "../useAcpRuntime";
import type { AgentRosterItem } from "../documents";
import { agentRosterLabel } from "./useChatAgents";

/** Switch between callable agents. The trigger displays the active ACP connection. */
export function AgentChooser({
  agents,
  value,
  onSelect,
  triggerRef,
  handoffFocusOnSelect = triggerRef !== undefined,
  status,
  statusLabel,
  modelHandle,
}: {
  agents: readonly AgentRosterItem[];
  value: string | null;
  onSelect: (id: string) => void;
  /** The drawer focuses the selected trigger when it becomes visible. */
  triggerRef?: React.Ref<HTMLButtonElement>;
  /** The caller focuses the chosen chat when selection replaces this chooser. */
  handoffFocusOnSelect?: boolean;
  status?: AcpStatus;
  statusLabel?: string;
  modelHandle?: string;
}): React.ReactElement {
  const statusTone = useStatusTone();
  const t = useAgentsT();
  const switching = React.useRef(false);
  const items = React.useMemo(
    () => agents.map((agent) => ({ agent, value: agent.agent_id, label: agentRosterLabel(agent, t) })),
    [agents, t],
  );
  const selected = items.find((item) => item.value === value);
  const handle = modelHandle || selected?.agent.model_handle;

  return (
    <SelectPrimitive.Root
      items={items}
      value={value}
      onValueChange={(next) => {
        if (!next || next === value) return;
        switching.current = handoffFocusOnSelect;
        onSelect(next);
      }}
    >
      <SelectPrimitive.Trigger
        ref={triggerRef}
        size="sm"
        aria-label={selected ? t("chat.switchAgent") : t("chat.chooseAgent")}
        aria-description={selected?.label}
        className="w-auto max-w-[18rem] gap-1.5 border-transparent bg-transparent hover:border-transparent hover:bg-inset"
        title={selected?.label}
      >
        {status && statusLabel ? <StatusDot
          tone={statusTone(status, { closed: "danger" })}
          label={statusLabel}
          className={status === "connecting" ? "motion-safe:animate-pulse" : undefined}
        /> : null}
        <span className="min-w-0 flex-1 truncate text-left text-13 font-medium text-fg">
          {selected?.label ?? t("chat.chooseAgent")}
          {handle ? <span className="font-normal text-fg-muted"> · {handle}</span> : null}
        </span>
        <SelectPrimitive.Icon />
      </SelectPrimitive.Trigger>
      <SelectPrimitive.Portal>
        <SelectPrimitive.Positioner sideOffset={4} align="start">
          <SelectPrimitive.Content
            size="sm"
            className="min-w-[18rem]"
            finalFocus={() => {
              // Base UI may close before a newly selected chat has mounted.
              const returnToTrigger = !switching.current;
              switching.current = false;
              return returnToTrigger;
            }}
          >
            <SelectPrimitive.List>
              {items.map(({ agent, value, label }) => (
                <SelectPrimitive.Item key={value} value={value} label={label} size="sm">
                  <StatusDot
                    tone={statusTone(agent.status)}
                    label={formatStatus(agent.status)}
                  />
                  <SelectPrimitive.ItemText>
                    {label}
                    {agent.model_handle ? ` · ${agent.model_handle}` : ""}
                  </SelectPrimitive.ItemText>
                  <SelectPrimitive.ItemIndicator />
                </SelectPrimitive.Item>
              ))}
            </SelectPrimitive.List>
          </SelectPrimitive.Content>
        </SelectPrimitive.Positioner>
      </SelectPrimitive.Portal>
    </SelectPrimitive.Root>
  );
}

/** Focus the chosen agent's chat after its destination mounts or becomes visible. */
export function useAgentChooserFocus(
  selectedId: string | null | undefined,
  onSelect: (id: string) => void,
) {
  const pendingId = React.useRef<string | null>(null);
  const selectAgent = React.useCallback((id: string) => {
    pendingId.current = id;
    onSelect(id);
  }, [onSelect]);
  const destinationRef = React.useCallback((element: HTMLElement | null) => {
    if (!element || pendingId.current !== selectedId) return;
    // Let the Select popup finish closing before focusing the destination.
    queueMicrotask(() => {
      if (pendingId.current === selectedId && element.isConnected && !element.closest("[hidden]")) {
        pendingId.current = null;
        element.focus({ preventScroll: true });
      }
    });
  }, [selectedId]);
  return { selectAgent, destinationRef };
}

import * as React from "react";
import { SelectPrimitive, StatusDot, statusLabel as formatStatus, useStatusTone } from "@angee/ui";

import { useAgentsT } from "../i18n";
import type { AcpStatus } from "../useAcpRuntime";
import type { AgentRosterItem } from "../documents";

/** Switch between callable agents. The trigger displays the active ACP connection. */
export function AgentChooser({
  agents,
  value,
  onSelect,
  triggerRef,
  status,
  statusLabel,
  modelHandle,
}: {
  agents: readonly AgentRosterItem[];
  value: string;
  onSelect: (id: string) => void;
  /** The drawer focuses the selected trigger when it becomes visible. */
  triggerRef?: React.Ref<HTMLButtonElement>;
  status: AcpStatus;
  statusLabel: string;
  modelHandle?: string;
}): React.ReactElement {
  const statusTone = useStatusTone();
  const t = useAgentsT();
  const switching = React.useRef(false);
  const selected = agents.find((agent) => agent.agent_id === value);
  const handle = modelHandle || selected?.model_handle;
  const items = React.useMemo(
    () => agents.map((agent) => ({ value: agent.agent_id, label: agent.agent_name })),
    [agents],
  );

  return (
    <SelectPrimitive.Root
      items={items}
      value={value}
      onValueChange={(next) => {
        if (!next || next === value) return;
        switching.current = triggerRef !== undefined;
        onSelect(next);
      }}
    >
      <SelectPrimitive.Trigger
        ref={triggerRef}
        size="sm"
        aria-label={t("chat.switchAgent")}
        className="w-auto max-w-[18rem] gap-1.5 border-transparent bg-transparent hover:border-transparent hover:bg-inset"
      >
        <StatusDot
          tone={statusTone(status, { closed: "danger" })}
          label={statusLabel}
          className={status === "connecting" ? "motion-safe:animate-pulse" : undefined}
        />
        <span className="min-w-0 flex-1 truncate text-left text-13 font-medium text-fg">
          {selected?.agent_name}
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
              {agents.map((agent) => (
                <SelectPrimitive.Item key={agent.agent_id} value={agent.agent_id} label={agent.agent_name} size="sm">
                  <StatusDot
                    tone={statusTone(agent.status)}
                    label={formatStatus(agent.status)}
                  />
                  <SelectPrimitive.ItemText>
                    {agent.agent_name}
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

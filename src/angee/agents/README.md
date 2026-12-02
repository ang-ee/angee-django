# Agents and Angee home

The Agents addon installs **Angee**, a configurable chief-of-staff assistant,
and contributes `/home` as the first navigation destination. A person's saved
home/default app and a selected app's declared home retain precedence. Dashboards
remain available in navigation.

Home uses the signed-in person's display name and the existing ACP chat and
conversation history. It resolves the assistant through the stable
`agents.angee` install resource, so renaming it or updating a specialist does not
change which assistant opens. General home conversations attach no current view.

Installation leaves the model and runtime unconfigured and grants no business
or chat access. An administrator opens **Set up Angee**, chooses the runtime and
model, selects the intended tools, provisions it, and shares Chat access with
the intended people. Prefer the read-as-caller runtime with an explicitly
approved local deployment for protected business reads. The native agent form
owns configuration and provisioning. Install reloads preserve these edits and
the assistant's customized name and instructions.

Home presents setup only to editors and chat only to admitted callers. It never
falls back to an unrelated agent when Angee is unavailable. The default prompt
describes a chief of staff; actual capabilities are the configured tools and
grants, and unavailable actions are not presented as completed work.

See the [agent composition guide](skills/agent-composition/SKILL.md) for runtimes,
models, tool selection, permissions and resource declarations.

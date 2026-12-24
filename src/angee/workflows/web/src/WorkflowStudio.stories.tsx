import * as React from "react";
import * as v from "valibot";
import { Link } from "@tanstack/react-router";
import { GraphQLError, storyAppearance, type RuntimeFixtureProps, RoutedRuntimeFixture, storySchema, type GraphQLWireRequest } from "@angee/storybook/testing";
import { ChatterTabsTestHost, ShellPageTestProviders } from "@angee/app/testing";
import { Button, defaultWidgets, useChatter } from "@angee/ui";
import { jsonSchemaFieldsWidget } from "@angee/ui/views/json-schema";
import { WorkflowStudio } from "./WorkflowStudio";
import { runSubjectFixture, workflowResourceFixture } from "./testing";
import { onePagerFixture } from "./studio-story-fixture";

export default { title: "Workflows/Studio", parameters: { angeeOwnRuntime: true, layout: "fullscreen" }, excludeStories: ["StudioStory"] };
export const Draft = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <StudioStory appearance={storyAppearance(globals)} /> };
/** Select a step: the inspector's Next section routes each outcome; Second reads its input from Entry. */
export const Linked = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <StudioStory appearance={storyAppearance(globals)} linked /> };
/** The design boards' daily digest: six steps from the real catalogue, laid out automatically. */
export const OnePager = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <StudioStory appearance={storyAppearance(globals)} onePager emptyLayout /> };
export const Conflict = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <StudioStory appearance={storyAppearance(globals)} conflict /> };
/** Change the draft (Auto-layout) and press Save draft: the save is refused for the entry step's threshold, the banner says so and takes focus. */
export const SaveRefused = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <StudioStory appearance={storyAppearance(globals)} saveInvalid /> };
export const LocatedIssues = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <StudioStory appearance={storyAppearance(globals)} invalid /> };
export const UnrenderedIssues = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <StudioStory appearance={storyAppearance(globals)} unrenderedIssues /> };
export const ReadOnly = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <StudioStory appearance={storyAppearance(globals)} readOnly /> };
export const Retained = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <StudioStory appearance={storyAppearance(globals)} retained /> };
const configuration = { type: "object", properties: {
  target: { type: "string", label: "Target record", relation: { resource: "notes.Note" } },
  threshold: { type: "integer", label: "Threshold", defaultValue: 1 },
}, required: ["target"] };
const choices = [
  { key: "echo", label: "Echo", icon: "versions", category: "Core steps", summary: "Return the input unchanged.", defaults: { config: { threshold: 1 } }, config_schema: configuration, internal: false, outcomes: { done: "Done", error: "Error" },
    output_schema: { type: "object", properties: { data: { type: "string" } }, required: ["data"] }, schema_depends_on_config: false },
  { key: "internal", label: "Internal", icon: "", category: "", summary: "", defaults: {}, config_schema: null, internal: true, outcomes: { done: "Done", error: "Error" },
    output_schema: null, schema_depends_on_config: true },
];

export function StudioStory({ appearance, conflict = false, invalid = false, unrenderedIssues = false, failLatest = false, readOnly = false, outcomesGate, retained = false, linked = false,
  onePager = false, extended = false, saveInvalid = false, savedDiagnostics = false, outcomeIssue = false, badUnusedSchema = false, emptyLayout = false, onRequest }: {
  appearance?: RuntimeFixtureProps["appearance"];
  conflict?: boolean; invalid?: boolean; unrenderedIssues?: boolean; failLatest?: boolean; readOnly?: boolean; retained?: boolean; onePager?: boolean; linked?: boolean; outcomesGate?: () => Promise<void>; onRequest?: (request: GraphQLWireRequest) => void;
  extended?: boolean; saveInvalid?: boolean; savedDiagnostics?: boolean; outcomeIssue?: boolean; badUnusedSchema?: boolean; emptyLayout?: boolean;
}) {
  const schemas = React.useMemo(() => {
    let revision = 1;
    let draft: unknown = { nodes: { entry: { step: "echo", label: "Entry", config: { target: "nte_7", threshold: 1 },
      ...(linked ? { next: { done: "second" } } : {}) },
      ...(linked ? { second: { step: "echo", label: "Second", config: {}, input: { focus: { from: "entry", path: ["data"] } } } } : {}) }, results: [{ from: "entry" }],
      ...(extended ? { points: { after_entry: { after: "entry" } } } : {}) };
    if (onePager) draft = onePagerFixture.draft;
    let layout: unknown = emptyLayout ? {} : { entry: [80, 60] };
    let number = 1;
    let refused = false;
    const publishedDocument = () => {
      if (!extended) return draft;
      const document = v.parse(v.looseObject({ nodes: v.record(v.string(), v.looseObject({
        step: v.string(), label: v.optional(v.string(), ""), config: v.optional(v.record(v.string(), v.unknown()), {}),
        next: v.optional(v.record(v.string(), v.union([v.string(), v.array(v.string())])), {}),
      })) }), draft);
      const entry = document.nodes.entry;
      if (!entry) throw new Error("The Studio extension fixture requires entry.");
      return { ...document, nodes: {
        ...document.nodes,
        entry: { ...entry, next: { ...entry.next, done: "contributed_review" } },
        contributed_review: { step: "echo", label: "Contributed review", config: {},
          ...(linked ? { next: { done: "second" } } : {}) },
      }, contributions: [{ addon: "tests.extcontrib", extends: "wfl_example", at: "after_entry", sequence: 20, nodes: ["contributed_review"] }] };
    };
    const invalidDraft = (validationErrors: Record<string, string[]>) =>
      new GraphQLError("Invalid draft.", { extensions: { code: "VALIDATION", kind: "refusal", validationErrors, formErrors: [] } });
    return storySchema({
      save_workflow_draft: (args) => {
        if (saveInvalid) throw invalidDraft({ "nodes.entry.config.threshold": ["Threshold is too small."] });
        if (conflict && !refused) {
          refused = true; revision = 2;
          throw new GraphQLError("Draft changed since it was loaded.", { extensions: { code: "STALE_REVISION", kind: "refusal", current_revision: revision } });
        }
        revision++; draft = args.draft; layout = args.layout;
        return { ok: true, revision, diagnostics: savedDiagnostics ? [
          { node: "entry", path: ["nodes", "entry", "config", "threshold"], code: "config", message: "Threshold is too small." },
        ] : [] };
      },
      publish_workflow: () => {
        if (invalid || unrenderedIssues) throw invalidDraft(unrenderedIssues
          ? { "nodes.entry.input": ["Missing binding."], "nodes.entry.config.unknown": ["Unknown config field."] }
          : { "nodes.entry.config.threshold": ["Threshold is too small."] });
        return { number: ++number, dependents: ["record_parent"], document: publishedDocument() };
      },
      workflow_step_outcomes: async (args) => {
        await outcomesGate?.();
        const entries = v.parse(v.array(v.object({ node: v.string() })), args.configurations);
        const steps = v.parse(v.array(v.object({ node: v.string(), step: v.string() })), args.configurations);
        return entries.map((entry, position) => ({ node: entry.node, outcomes: onePager
          ? onePagerFixture.choices.find((choice) => choice.key === steps[position]!.step)?.outcomes ?? { done: "Done" }
          : { done: "Done", error: "Error" }, issues: outcomeIssue ? [
          { node: entry.node, path: ["nodes", entry.node, "step"], code: "outcome", message: "This step's configured outcome is invalid." },
        ] : [] }));
      },
      workflow_by_pk: () => {
        if (failLatest && refused) throw new GraphQLError("Latest draft unavailable.");
        return { id: "wfl_example", permissions: readOnly ? ["read"] : ["read", "write", "publish"], draft, draft_revision: revision, layout,
          published: { number, document: publishedDocument() } };
      },
      workflow_step_choices: () => onePager ? onePagerFixture.choices : badUnusedSchema ? [...choices, {
        ...choices[0], key: "bad_schema", label: "Bad form", config_schema: { type: "object", properties: { broken: { widget: "missing_widget" } } },
      }] : choices,
      notes_by_pk: () => ({ id: "nte_7", display_name: "Selected record" }),
      notes: () => [{ id: "nte_8", display_name: "Another record" }],
      notes_aggregate: () => ({ aggregate: { count: 1 } }),
    }, { schema: "console", onRequest, resources: [workflowResourceFixture, runSubjectFixture] });
  }, [conflict, invalid, unrenderedIssues, failLatest, readOnly, outcomesGate, linked, extended, saveInvalid, savedDiagnostics, outcomeIssue, badUnusedSchema, emptyLayout, onRequest, onePager]);
  return <RoutedRuntimeFixture appearance={appearance} activeSchema="console" schemas={schemas} collectionPath="/studio">
    <ShellPageTestProviders runtime={{ widgets: { ...defaultWidgets, jsonSchemaFields: jsonSchemaFieldsWidget } }}>
      <StudioDemo retained={retained} />
    </ShellPageTestProviders>
  </RoutedRuntimeFixture>;
}

function StudioDemo({ retained }: { retained: boolean }) {
  const [active, setActive] = React.useState(true);
  const pane = useChatter();
  return <>
    {retained ? <div>
      <Button onClick={() => setActive((value) => !value)}>{active ? "Hide studio" : "Show studio"}</Button>
      <Button onClick={() => pane.setCollapsed(true)}>Collapse inspector</Button>
      <Link to="/studio/other">Leave studio</Link>
      <output data-testid="pane-state">{String(pane.collapsed)}:{pane.activeTab}</output>
    </div> : null}
    <div className="grid h-screen grid-cols-[1fr_24rem] grid-rows-[minmax(0,1fr)] gap-4">
      <div hidden={!active} className="flex min-h-0 flex-col"><WorkflowStudio recordId="wfl_example" active={active} /></div><ChatterTabsTestHost />
    </div>
  </>;
}

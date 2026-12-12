---
name: angee-forms
description: "Builds forms and widgets in an Angee addon: registered JSX forms (registerForm, Form/Field/Group), FormSpec forms from a Pydantic config_model, JSON-schema action dialogs, field widgets, relation pickers, save/error/revision contracts. Use for 'add a form', 'new widget', 'form spec'."
---

# Angee Forms

## Use when

- "Add a form for `<app>.<Model>`" / "the picker's Create should open our form".
- "Add a `money`/`color`/custom widget" / "render field X with its own control".
- "Expose this implementation's `config_model` as a settings form" (FormSpec).
- "Run a verb with inputs from a JSON Schema" (workflow input, decision answer).
- "Field errors show as one banner" / "stale edit overwrote" / "save did not refresh".

## Owners

| File or module | Owns | Reference |
|---|---|---|
| `src/angee/base/schemas/forms.py` | FormSpec projection of a Pydantic JSON Schema; annotation checks | `config_form_spec`, `check_form_annotations` |
| `src/angee/base/schemas/form_spec.schema.json` | The one FormSpec contract (Python validator, generated TS types, standalone Ajv) | `$defs.Annotations`, `$defs.Relation` |
| `src/angee/base/implementations.py` | `config_model` → `ImplChoice.config_schema` | `config_model`, `config_schema`, `choice()` |
| `src/angee/graphql/data/resource_fields.py` | Widget and currency classification from field declarations | `resource_field_widget`, `is_resource_field_widget` |
| `src/angee/graphql/schema.py` | Django `ValidationError` → `VALIDATION` extension with per-field messages | `_apply_validation_error` |
| `packages/ui/src/views/form/registered-form.ts` | Complete-form registration and lookup | `registerForm`, `RegisteredFormView` |
| `packages/ui/src/views/form/FormView.tsx`, `use-form-view-save.ts` | The form surface; native save, its invalidation and `expected_revision`; the custom-submit branch | `useFormViewSave`: revision detection, the custom-submit branch, native `expected_revision` |
| `packages/ui/src/views/form/validation-errors.ts` | `FormSubmitResult`; error decoding; React Hook Form binding | `formSubmitError`, `applyFormErrors` |
| `packages/ui/src/views/form/form-spec*.ts`, `json-schema.ts` | FormSpec parse/deserialize; Ajv resolver; schema action args | `parseFormSpec`, `deserializeFormSpec`, `jsonSchemaActionArgs` |
| `packages/ui/src/widgets/types.ts`, `packages/metadata/src/fields.ts` | Widget contract; default widget per field metadata | `WidgetDefinition`, `defaultWidgetForModelField` |

## Reuse first

- `Form`, `Field`, `Group` (`packages/ui/src/views/page/`): read `FieldDescriptor`
  (Field.tsx) and `GroupProps` (Group.tsx) before any control or branch.
- `ResourceList form={…}`, `RegisteredFormView` and `useRelationForms`
  (`views/relation/RelationRecordDialog.tsx`) all resolve the one registered form.
- The built-in widget registry (`packages/ui/src/widgets/index.ts`) before any new control.
- Relation owners: `relationFieldInfo`/`relationListFieldInfo` (`views/resource/model-metadata-defaults.ts`),
  `RelationFieldWidget`, `RelationMultiFieldWidget`, `views/relation/relation-options.ts`.
- Dialog and result owners: `MutationDialog` + `DescriptorFieldList`; `<Action args submit>` via `RecordActionBar`;
  `savedFormSubmitResult`, `formSubmitError`, `actionOutcomeSubmitResult`, `applyFormErrors`, `createJsonSchemaResolver`.
- Backend: `ImplBase.config_model`, `config_form_spec`, `register_field_type` (`angee.graphql.field_types`),
  `MONEY_CURRENCY_FIELD_METADATA_KEY`. Controls: `Input`, `Combobox`, `FieldRoot`/`FieldLabel`, `widgetLabel`,
  `formatNumber`, `date-format.ts`; every control extends the `widget-control` surface.

## Steps

1. **Choose the path.** Form edits one resource's records → registered form (3).
   Page needs a caller-specific field set → inline `<Form>` under `ResourceList` (4),
   never a second registration. Typed configuration (`ImplBase.config_model`) → FormSpec (6).
   A verb takes a JSON Schema → schema action dialog (7). A control the registry lacks → widget (5).
   **Owner rule:** pages stay thin; form mechanics belong to `@angee/ui` ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Routes and pages stay thin").

2. **Declare the backend facts on the field class.** Metadata projects them as
   `widget` and `currencyField` (`src/angee/money/fields.py`).

   ```python
   class MoneyField(models.DecimalField):
       angee_widget = "money"                          # the key the web addon registers
       def __init__(self, *args, currency_field: str = "currency", **kwargs):
           self.currency_field = currency_field         # semantic; never in migration state
           kwargs.setdefault("max_digits", 18)
           kwargs.setdefault("decimal_places", 6)
           super().__init__(*args, **kwargs)
       @property
       def angee_currency_field(self) -> str:          # → metadata `currencyField`
           return self.currency_field
   register_field_type(MoneyField, decimal.Decimal)   # the GraphQL scalar for the column
   ```

   On a computed GraphQL field → `strawberry_django.field(metadata={"angee_widget": …})`. An
   addon-specific key follows [custom resource widget keys](../../../docs/frontend/guidelines.md#rules)
   (`angee.tags.recordTags`). **Owner rule:** field classes own classification and
   `resource_field_widget` special-cases no addon class ([backend rules](../../../docs/backend/guidelines.md#rules), "Field classes own…").

3. **Register the complete form** (`src/angee/tags/web/src/views/TagForm.tsx`),
   in an eager module; the routed page stays lazy.

   ```tsx
   function TagForm({ resource: _resource, ...props }: RegisteredFormProps) {
     const t = useTagsT();
     const scopeFieldEntries = useContainer("tags.tags#fields");   // other addons add fields
     return (
       <Form {...props} resource={TAG_MODEL}>
         <Field name="name" title />
         <Group label={t("form.details")} columns={2}>
           <Field name="category" label={t("col.category")} />
           <Field name="color" label={t("col.color")} />
           <Field name="attention" label={t("col.attention")} />
           {containerContents(scopeFieldEntries)}
         </Group>
       </Form>
     );
   }
   export const tagForm = registerForm(TAG_MODEL, TagForm);
   ```

   The form supplies Archive, Move to trash and Delete from resource metadata: an archivable
   resource whose update root accepts its archive flag gets Archive / Unarchive in the record
   menu and an Archived chip, with no field or action declared here. On a saved record an
   explicit `placement` wins and `primary` implies the toolbar; the form's band then fills
   to two buttons with its own visible, unplaced, non-danger verbs in declaration order,
   and the rest overflow into the menu. A create form shows Save / Create and no record
   verbs
   ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Record verbs compose the shared action owner").

   `index.tsx` contributes `forms: { "tags.Tag": tagForm }` and the `"tags.tags#fields": {}`
   container; `TagsPage.tsx` passes `<ResourceList resource={TAG_MODEL} form={tagForm} placement="inline" routed>`.
   The component owns create/edit through `props.id`. **Owner rule:** one registration per
   canonical model label; routes and pickers resolve it through `useFormOverride` (`packages/ui/src/runtime/runtime.ts`)
   ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Register a resource's complete form once").

4. **Declare fields for a caller-specific form** (`examples/src/example/notes/web/src/NotePage.tsx`).

   ```tsx
   <Form resource={MODEL}>
     <Field name="title" widget="text" title />
     <Field name="status" widget="statusbar" status />
     <Group label={t("form.details")} columns={2}>
       <Field name="reminder_at" label={t("form.reminder")} widget="datetime" />
       <Field name="tags" widget="tagInput" />
     </Group>
     <Field name="body" widget="markdown.editor" />
   </Form>
   ```

   Omit `widget` for the metadata default (`defaultWidgetForModelField`, `packages/metadata/src/fields.ts`).
   Narrow, filter, branch and split create/edit through `FieldDescriptor` props (`relationResource`,
   `filters`, `showWhen`, `createOnly`/`editOnly`; Field.tsx).
   **Owner rule:** the descriptor resolves its own widget (`fieldWidgetId`,
   Field.tsx); a view never re-derives it ([owning object](../../../docs/guidelines.md#put-behavior-on-the-owning-object)).

5. **Build a widget** (`src/angee/money/web/src/widgets/money.tsx`). The value is
   the wire scalar (a Decimal string); `read` is required, `edit`/`cell` optional.

   ```tsx
   function MoneyRead({ value, row, field }: WidgetRenderProps<MoneyWidgetValue>) {
     const code = resolveCurrencyCode(row, field?.currencyField);   // metadata path, read off the row
     return <span className={textRoleVariants({ role: "value" })}>{formatMoney(value, code)}</span>;
   }
   function MoneyEdit({ value, onChange, field, readOnly, controlRef }: WidgetRenderProps<MoneyWidgetValue>) {
     return (
       <Input {...field?.controlProps} ref={controlRef} value={value ?? ""} readOnly={readOnly}
         inputMode="decimal" aria-label={widgetLabel(field, "Amount")}
         onChange={(event) => onChange?.(event.currentTarget.value)} />
     );
   }
   export const moneyWidget = { edit: MoneyEdit, read: MoneyRead, cell: MoneyRead }
     satisfies WidgetDefinition<MoneyWidgetValue>;
   // index.tsx
   const money = defineBaseAddon({ id: "money", widgets: { money: moneyWidget } });
   ```

   Spread `field.controlProps` so descriptor forms keep ids and aria wiring; `acceptsRowTemplate: true`
   only for a fixed-row widget. Test beside it (`money.test.tsx`) with `createElement(moneyWidget.read, {…})`.
   **Owner rule:** backend key and registered key are one name, contributed at build time; the widget
   reads `field` and `row`, never a model probe ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Custom resource widget keys").

6. **Project a typed config into a FormSpec form.** Annotate the Pydantic model
   (`StartConversationConfig` in `src/angee/workflows_agents/steps.py` shape); the base owner projects it.

   ```python
   class WebhookConfig(BaseModel):
       url: str = Field(title="Endpoint", description="Where deliveries are posted.")
       agent: str = Field(min_length=1, json_schema_extra={"relation": {"resource": "agents.Agent"}})
       options: dict[str, object] = Field(default_factory=dict, json_schema_extra={"widget": "json"})

   class WebhookBackend(ImplBase):
       config_model = WebhookConfig
       config_form_spec_json_fields = False   # True renders unsupported shapes through the json widget
   ```

   `widgetOptions` (an object) passes widget-specific options through unchanged, read by the widget as
   `field.widgetOptions` (`jsonSchemaFields` reads `valueField`, a sibling holding one value per field; see
   `AgentCallConfig`). Use it instead of a new top-level key for one widget's needs.

   The supported shapes and annotation keys are the owner's contract: `config_form_spec` (forms.py)
   and `$defs.Annotations` in `form_spec.schema.json`; an unsupported shape fails unless
   `config_form_spec_json_fields`. The UI resolves the spec with `useFormSpecFields` (form-spec.ts)
   and `formSpecInitialValues`.
   **Owner rule:** `parse_config` stays the validation owner; FormSpec is a projection, never a second
   schema ([backend rules](../../../docs/backend/guidelines.md#rules), "Pydantic declarations own implementation config defaults").

7. **Open a schema action dialog** (`src/angee/workflows/web/src/run-workflow-actions.tsx`).

   ```tsx
   import { jsonSchemaActionArgs } from "@angee/ui/views/json-schema";   // Ajv lives only here
   actions.push({ id: workflow.id, label: workflow.name,
     args: () => jsonSchemaActionArgs(published.input_schema, widgets),
     submit: async (values) => start(workflow.id, { input: values }) });   // resolves the ActionOutcome
   <RecordActionBar record={chrome.record} actions={actions} />
   ```

   A `oneOf` schema needs a declared `discriminator`. **Owner rule:** `DescriptorFieldList` owns branch
   reset, FormSpec owns values and widgets, Ajv validates only the selected branch ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Schema-driven forms").

8. **Save, errors, revision.** Native saves need nothing; add `invalidateModels` when another
   read model changes ([form save contracts](../../../docs/frontend/guidelines.md#form-save-contracts)).
   A custom `submit` returns `savedFormSubmitResult` or `formSubmitError(error)` ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Submit owners return FormSubmitResult").
   On the backend raise Django `ValidationError({"field": "…"})` from `clean()` or the manager; the wire
   mapping is `_apply_validation_error` (`src/angee/graphql/schema.py`) and `applyFormErrors` binds it. For stale-edit
   protection compose `OptimisticLockMixin` (`base/models/locks.py`); the token contract is
   [write contracts](../../../docs/backend/guidelines.md#graphql-actor-and-write-contracts) and `useFormViewSave` sends it on native saves only.
   **Owner rule:** `FormView` owns native saves, their invalidation and `expected_revision` (`useFormViewSave` in `use-form-view-save.ts`); a custom `submit` keeps its mutation owner's invalidation and revision handling ([form save contracts](../../../docs/frontend/guidelines.md#form-save-contracts) "custom commands retain their mutation owner's invalidation"); a page adds neither.

## Do not

- Hand-roll a form, detail or table in a page ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Use shared page, resource, form…").
- Register a model's form twice or treat inline `fields` as a registration ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Register a resource's complete form once").
- Add a widget registry or register at runtime; `widgets:`/`forms:` compose at build time ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Compose addon capabilities at build time").
- Use a widget key the field never declared, or a custom key outside `namespace.addon.widgetName` ([custom resource widget keys](../../../docs/frontend/guidelines.md#rules); `is_resource_field_widget`, resource_fields.py).
- Add another in-band form transport or hand-written `…Data`/`…Variables` types ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Submit owners return FormSubmitResult").
- Decide permissions or business state in a form; `visibleWhen` reads projected admission ([keep policy above detail](../../../docs/guidelines.md#keep-policy-above-detail)).
- Mirror form values, baselines or errors into local state beside React Hook Form ([frontend rules](../../../docs/frontend/guidelines.md#rules), "React state has one owner").
- Re-uppercase enum options or add casing workarounds ([frontend rules](../../../docs/frontend/guidelines.md#rules), "Enum casing is decided once").
- Maintain a second JSON Schema or validator beside `form_spec.schema.json` ([stack](../../../docs/stack.md#frontend), ajv row; [backend rules](../../../docs/backend/guidelines.md#rules), "JSON Schema concerns have explicit owners").
- Hand-roll a relation picker or chips control ([frontend rules](../../../docs/frontend/guidelines.md#rules), "A to-many relation is a relation multi-select").

## Verify

Done means: the manifest test lists the key (`Object.keys(addon.forms)`/`addon.widgets`, as
`src/angee/tags/web/src/index.test.ts` does); `check` and `schema --check` accept the widget key;
emitted metadata carries `widget` (and `currencyField`); in the browser the form saves, a stale edit
reports a conflict, and a `ValidationError` lands under its field.

- Lane (jj workspace: no host, database or JS install): focused pytest on the field class and projection
  (`src/angee/resources/tests/test_resource_widgets.py`, `tests/test_impl.py` shapes), ruff and mypy on touched files, layering
  tests — [Python contracts](../../../docs/checks.md#python-and-composition-contracts).
- Integrated `src` only: `check`, `schema --check`, codegen, the addon package's vitest and typecheck, the
  composed `web` typecheck, the guardrail test (raw `<input>`/`<form>` fail there) — [composition](../../../docs/checks.md#composition-and-schema),
  [frontend](../../../docs/checks.md#frontend-packages-and-addon-fragments), [browser](../../../docs/checks.md#browser-verification).
- Loop: `.agents/skills/slice/SKILL.md`. False greens: typecheck and vitest never prove the page works;
  `@angee/gql` is stale until codegen reruns ([web build pitfalls](../angee-framework/references/web-pitfalls.md), "Generated documents are an explicit prerequisite");
  an invalid `forms:` value throws only when `RegisteredFormView` renders (`useRegisteredForm`, `RegisteredFormView` in registered-form.ts).

## Pitfalls

- A to-one FK the node projects as bare `ID` is a scalar leaf (`select` widget, `relationModelLabel` kept): select it without a sub-selection ([form pitfalls](references/pitfalls.md), "An `ID`-scalar to-one").
- Enums read the member name and write the lowercase value; `canonicalOptionValue` reconciles, and a status verb is `<Action set>` ([form pitfalls](references/pitfalls.md), "An enum field reads UPPERCASE").
- An M2M is `many2many` chips writing an id array, never `tagInput` ([frontend rules](../../../docs/frontend/guidelines.md#rules), "A to-many relation").
- A `FormView` create dialog under the console layout needs `<ControlBandProvider host={undefined}>` ([form pitfalls](references/pitfalls.md), "A FormView create dialog").
- A `defaultValue`/`createDefaults` seed submits on create even when `readOnly`; use `createOnly` for visible-but-fixed ([form save contracts](../../../docs/frontend/guidelines.md#form-save-contracts), "A `createDefaults` seed").
- A form in `forms:` is a component rendered by `RegisteredFormView`, so `use<Addon>T()` and `useContainer` work inside it (registered-form.ts; `TagForm` in `TagForm.tsx`; [frontend rules](../../../docs/frontend/guidelines.md#rules), "Route every user-facing string").

## Read next

- [Frontend rules](../../../docs/frontend/guidelines.md#rules), [Form save contracts](../../../docs/frontend/guidelines.md#form-save-contracts), [Containers](../../../docs/frontend/guidelines.md#containers)
- [Form pitfalls](references/pitfalls.md): widget, save and dialog traps moved from the frontend guide
- [Backend rules](../../../docs/backend/guidelines.md#rules), [Persistence primitives](../../../docs/backend/guidelines.md#persistence-primitives), [Write contracts](../../../docs/backend/guidelines.md#graphql-actor-and-write-contracts)
- [Stack: backend](../../../docs/stack.md#backend) (pydantic, jsonschema, strawberry-django-hasura, money), [Stack: frontend](../../../docs/stack.md#frontend) (ajv, react-hook-form, valibot)
- Skills: `angee-addon`, `angee-models`, `angee-graphql`, `angee-pages`, `slice`

## Sources

<!--
Docs: AGENTS.md; docs/guidelines.md; docs/frontend/guidelines.md #package-layering, #ownership-boundaries, #one-way-rules, #native-state-owners, #reserved-translation-namespace, #component-ontology, #rules, #authoring, #narrowing-and-when, #variants-and-impl, #framework-containers, #context-aside, #resource-views, #rendering-and-testing, #form-save-contracts; docs/backend/guidelines.md #rules, #migration-history, #resource-loading, #naming, #checks; docs/stack.md #backend, #stack-serve-mode, #frontend; docs/checks.md #agent-methodology-and-documentation, #composition-and-schema, #frontend-packages-and-addon-fragments; docs/glossary.md (no form/widget terms).
Code: src/angee/base/schemas/{forms.py,form_spec.schema.json}; base/implementations.py; base/exceptions.py; graphql/schema.py; graphql/data/resource_fields.py; money/{pyproject.toml,fields.py,web/**}; tags/web/src/**; tags/models.py; workflows/web/src/run-workflow-actions.tsx; workflows_agents/steps.py; examples/src/example/notes/web/src/NotePage.tsx; packages/ui/src/views/form/{registered-form.ts,FormView.tsx,Form.tsx,form-spec-schema.ts,form-spec.ts,json-schema.ts,validation-errors.ts,use-form-view-save.ts}; views/page/{Field.tsx,Group.tsx}; views/resource/model-metadata-defaults.ts; views/relation/RelationRecordDialog.tsx; widgets/types.ts; runtime/{runtime.ts,contracts.ts}; packages/metadata/src/{index.ts,artifact-schema.ts,fields.ts}; packages/refine/src/operations.ts; packages/app/src/define-addon.ts; packages/ui/package.json; tests/test_impl.py.
Outstanding discrepancies and gaps: `fractionDigitsField` (packages/ui/src/widgets/types.ts) is read by src/angee/money/web/src/widgets/money.tsx, but no backend emits it and packages/metadata/src/artifact-schema.ts has no key: an authored <Field> prop documented nowhere. docs/glossary.md has no FormSpec or widget term.
-->

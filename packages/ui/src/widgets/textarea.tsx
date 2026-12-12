import { useEffect, useRef, type ReactElement } from "react";
import { EditorState } from "@codemirror/state";
import { EditorView } from "@codemirror/view";

import { Textarea } from "../ui/textarea";
import { widgetControlSurface, widgetControlPresentationProps } from "../ui/widget-control";
import { useCodeMirrorEditor } from "./codemirror-editor";
import { widgetLabel } from "./label";
import { setTemplateInputs, templatePlaceholderHighlight } from "./template-placeholders";
import type { WidgetDefinition, WidgetRenderProps } from "./types";

// Prose with marked `{...}` fields: soft-wrapped, no line-number gutter.
const TEMPLATE_EXTENSIONS = [
  templatePlaceholderHighlight,
  EditorView.lineWrapping,
  EditorView.theme({ ".cm-gutters": { display: "none" } }),
];

// One line: a newline typed or pasted becomes a space, and the editor is an input's height.
const SINGLE_LINE_EXTENSIONS = [
  templatePlaceholderHighlight,
  EditorState.transactionFilter.of((transaction) => transaction.newDoc.lines > 1
    ? [transaction, {
      changes: { from: 0, to: transaction.newDoc.length, insert: transaction.newDoc.toString().replace(/\r?\n/g, " ") },
      sequential: true,
    }]
    : transaction),
  EditorView.theme({ "&, .cm-content": { minHeight: "auto" }, ".cm-gutters": { display: "none" } }),
];

/**
 * `widgetOptions.template`: `true` edits the text as a Python format template, its `{...}` fields
 * marked; or the sibling field listing the declared inputs (`{ inputs: "inputs" }`), so an
 * `{input[name]}` naming none of them is marked unknown. `{ singleLine: true }` edits one line, for a
 * URL or a path. Off by default.
 */
function templateOption(field: WidgetRenderProps<string>["field"]): { inputs?: string; singleLine?: boolean } | undefined {
  const option = field?.widgetOptions?.template;
  if (option === true) return {};
  if (option && typeof option === "object") {
    const { inputs, singleLine } = option as { inputs?: unknown; singleLine?: unknown };
    return { ...(typeof inputs === "string" ? { inputs } : {}), ...(singleLine === true ? { singleLine } : {}) };
  }
  return undefined;
}

function TemplateEdit({ value, onChange, onCommit, field, readOnly, controlRef, row, inputsField, singleLine }: WidgetRenderProps<string> & { inputsField?: string; singleLine?: boolean }): ReactElement {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const view = useCodeMirrorEditor(hostRef, {
    value: value ?? "",
    onChange,
    onBlur: onCommit,
    readOnly,
    placeholder: field?.placeholder ?? widgetLabel(field, "Text"),
    extensions: singleLine ? SINGLE_LINE_EXTENSIONS : TEMPLATE_EXTENSIONS,
    controlRef,
    controlProps: field?.controlProps,
  });
  const declared = inputsField && row && typeof row === "object" ? (row as Record<string, unknown>)[inputsField] : undefined;
  const inputs = Array.isArray(declared) ? declared.filter((name): name is string => typeof name === "string") : null;
  const key = inputs?.join("\n") ?? null;
  useEffect(() => {
    view.current?.dispatch({ effects: setTemplateInputs.of(key === null ? null : key ? key.split("\n") : []) });
  }, [view, key]);
  return <div ref={hostRef} className={widgetControlSurface({
    focus: "within",
    ...widgetControlPresentationProps(field?.controlProps?.presentation),
    readOnly,
    invalid: field?.controlProps?.["aria-invalid"],
    className: "overflow-hidden",
  })} />;
}

function TextareaEdit(props: WidgetRenderProps<string>): ReactElement {
  const template = templateOption(props.field);
  if (template) return <TemplateEdit {...props} inputsField={template.inputs} singleLine={template.singleLine} />;
  const { value, onChange, onCommit, field, readOnly, controlRef } = props;
  return (
    <Textarea
      {...field?.controlProps}
      ref={controlRef}
      value={value ?? ""}
      readOnly={readOnly}
      autoComplete={field?.autoComplete}
      aria-label={widgetLabel(field, "Text")}
      placeholder={field?.placeholder ?? (field?.label === undefined ? undefined : widgetLabel(field, "Text"))}
      rows={6}
      onChange={(event) => onChange?.(event.currentTarget.value)}
      onBlur={onCommit}
    />
  );
}

function TextareaRead({
  value,
}: WidgetRenderProps<string>): ReactElement {
  return <p className="whitespace-pre-wrap text-13 text-fg">{value ?? ""}</p>;
}

export const textareaWidget = {
  edit: TextareaEdit,
  read: TextareaRead,
  cell: TextareaRead,
} satisfies WidgetDefinition<string>;

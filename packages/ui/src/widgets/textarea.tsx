import { useEffect, useRef, type ReactElement } from "react";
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

/**
 * `widgetOptions.template`: `true` edits the text as a Python format template, its `{...}` fields
 * marked; or the sibling field listing the declared inputs (`{ inputs: "inputs" }`), so an
 * `{input[name]}` naming none of them is marked unknown. Off by default.
 */
function templateOption(field: WidgetRenderProps<string>["field"]): { inputs?: string } | undefined {
  const option = field?.widgetOptions?.template;
  if (option === true) return {};
  if (option && typeof option === "object" && typeof (option as { inputs?: unknown }).inputs === "string") {
    return { inputs: (option as { inputs: string }).inputs };
  }
  return undefined;
}

function TemplateEdit({ value, onChange, onCommit, field, readOnly, controlRef, row, inputsField }: WidgetRenderProps<string> & { inputsField?: string }): ReactElement {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const view = useCodeMirrorEditor(hostRef, {
    value: value ?? "",
    onChange,
    onBlur: onCommit,
    readOnly,
    placeholder: field?.placeholder ?? widgetLabel(field, "Text"),
    extensions: TEMPLATE_EXTENSIONS,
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
  if (template) return <TemplateEdit {...props} inputsField={template.inputs} />;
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

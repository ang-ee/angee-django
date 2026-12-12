import { RangeSetBuilder, StateEffect, StateField, type EditorState, type Extension } from "@codemirror/state";
import { Decoration, EditorView, type DecorationSet } from "@codemirror/view";

/** One `{...}` replacement field of a format template; `{{` and `}}` are literal braces. */
export interface TemplatePlaceholder {
  from: number;
  to: number;
  /** The name an `{input[name]}` field reads, if it reads one. */
  input?: string;
  /** An input not among the declared ones. */
  unknown: boolean;
}

const FIELD = /\{\{|\}\}|\{([^{}\n]*)\}/g;
const INPUT = /^input\[([^\]]*)\]/;

/**
 * The replacement fields of `text`. With declared `inputs` (at least one), an `{input[name]}`
 * naming none of them is unknown; without any, nothing is.
 */
export function templatePlaceholders(text: string, inputs?: readonly string[] | null): TemplatePlaceholder[] {
  const found: TemplatePlaceholder[] = [];
  for (const match of text.matchAll(FIELD)) {
    if (match[1] === undefined) continue;
    const input = INPUT.exec(match[1])?.[1];
    found.push({
      from: match.index, to: match.index + match[0].length, input,
      unknown: input !== undefined && Boolean(inputs?.length) && !inputs!.includes(input),
    });
  }
  return found;
}

/** Declare the inputs a template's `{input[name]}` fields may read. */
export const setTemplateInputs = StateEffect.define<readonly string[] | null>();

const inputsField = StateField.define<readonly string[] | null>({
  create: () => null,
  update(value, transaction) {
    for (const effect of transaction.effects) if (effect.is(setTemplateInputs)) value = effect.value;
    return value;
  },
});

const placeholderMark = Decoration.mark({ class: "cm-template-placeholder" });
const unknownMark = Decoration.mark({ class: "cm-template-placeholder cm-template-placeholder-unknown", attributes: { "data-unknown": "true" } });

function decorate(state: EditorState): DecorationSet {
  const builder = new RangeSetBuilder<Decoration>();
  for (const field of templatePlaceholders(state.doc.toString(), state.field(inputsField))) {
    builder.add(field.from, field.to, field.unknown ? unknownMark : placeholderMark);
  }
  return builder.finish();
}

const decorations = StateField.define<DecorationSet>({
  create: decorate,
  update(value, transaction) {
    return transaction.docChanged || transaction.effects.some((effect) => effect.is(setTemplateInputs))
      ? decorate(transaction.state) : value;
  },
  provide: (field) => EditorView.decorations.from(field),
});

/** Fields read as inline code; an unknown input as a broken wikilink. */
const theme = EditorView.baseTheme({
  ".cm-template-placeholder": {
    backgroundColor: "var(--surface-inset)",
    borderRadius: "var(--radius-6)",
    fontFamily: "var(--font-mono)",
  },
  ".cm-template-placeholder-unknown": {
    color: "var(--danger-text)",
    textDecoration: "underline dotted",
  },
});

/** Marks the `{...}` fields of a Python format template; see `setTemplateInputs`. */
export const templatePlaceholderHighlight: Extension = [inputsField, decorations, theme];

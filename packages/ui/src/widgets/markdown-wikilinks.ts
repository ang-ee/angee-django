import type { Extension as FromMarkdownExtension } from "mdast-util-from-markdown";
import { decodeString } from "micromark-util-decode-string";
import { codes } from "micromark-util-symbol";
import type { Extension as SyntaxExtension, State } from "micromark-util-types";
import type { Plugin } from "unified";

export const WIKILINK_PREFIX = "wikilink:";

declare module "micromark-util-types" {
  interface TokenTypeMap {
    angeeWikilink: "angeeWikilink";
  }
}

export function splitWikilinkDestination(value: string): [string, string] {
  const hash = value.indexOf("#");
  return hash === -1 ? [value, ""] : [value.slice(0, hash), value.slice(hash + 1)];
}

export function decodeWikilinkPart(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

const syntax: SyntaxExtension = {
  text: {
    [codes.leftSquareBracket]: {
      tokenize(effects, ok, nok) {
        let hasContent = false;
        const start: State = (code) => {
          effects.enter("angeeWikilink");
          effects.consume(code);
          return open;
        };
        const open: State = (code) => {
          if (code !== codes.leftSquareBracket) return nok(code);
          effects.consume(code);
          return content;
        };
        const content: State = (code) => {
          if (code === codes.eof || code <= codes.carriageReturnLineFeed || code === codes.leftSquareBracket) return nok(code);
          if (code === codes.rightSquareBracket) {
            if (!hasContent) return nok(code);
            effects.consume(code);
            return close;
          }
          effects.consume(code);
          hasContent = true;
          return content;
        };
        const close: State = (code) => {
          if (code !== codes.rightSquareBracket) return nok(code);
          effects.consume(code);
          effects.exit("angeeWikilink");
          return ok;
        };
        return start;
      },
    },
  },
};

const compile: FromMarkdownExtension = {
  exit: {
    angeeWikilink(token) {
      const source = this.sliceSerialize(token);
      const body = source.slice(2, -2);
      const separator = body.indexOf("|");
      const target = decodeString(separator < 0 ? body : body.slice(0, separator)).trim();
      const label = separator < 0 ? "" : decodeString(body.slice(separator + 1)).trim();
      const [title, fragment] = splitWikilinkDestination(target);
      const inNativeLabel = this.stack.some((node) => node.type === "link" || node.type === "image");
      if (!target || inNativeLabel) {
        this.enter({ type: "text", value: decodeString(source) }, token);
      } else {
        const suffix = fragment ? `#${encodeURIComponent(fragment)}` : "";
        const url = title ? `${WIKILINK_PREFIX}${encodeURIComponent(title.trim())}${suffix}` : suffix || "#";
        this.enter({ type: "link", url, children: [{ type: "text", value: label || target }] }, token);
      }
      this.exit(token);
    },
  },
};

/** Wikilinks are one inline token, with literal titles and labels like Markdown link destinations. */
export const remarkWikilinks: Plugin = function () {
  const data = this.data();
  (data.micromarkExtensions ??= []).push(syntax);
  (data.fromMarkdownExtensions ??= []).push(compile);
};

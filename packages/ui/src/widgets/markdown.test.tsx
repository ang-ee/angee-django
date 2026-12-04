// @vitest-environment happy-dom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, test, vi } from "vitest";

import wikilinks from "./fixtures/wikilinks.json";
import { markdownEditorWidget, markdownPreviewWidget } from "./markdown";
import { WikilinkProvider } from "./wikilink";

const wikilinkCases: readonly {
  markdown: string;
  links: readonly { title: string; fragment?: string; label: string }[];
  nativeLinks?: readonly { href: string; label: string }[];
}[] = wikilinks;

describe("markdown widgets", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  test("renders markdown preview with gfm content", () => {
    const Preview = markdownPreviewWidget.read;
    render(<Preview value={"# Title\n\n- one\n- two"} />);

    expect(screen.getByRole("heading", { name: "Title" })).toBeTruthy();
    expect(screen.getByText("one")).toBeTruthy();
    expect(screen.getByText("two")).toBeTruthy();
  });

  test("shows editor toolbar only while the prose control has focus", () => {
    const Editor = markdownEditorWidget.edit;
    render(<Editor value="" field={{ label: "Body" }} />);

    expect(screen.queryByRole("button", { name: "Bold" })).toBeNull();
    fireEvent.focus(screen.getByLabelText("Body"));
    expect(screen.getByRole("button", { name: "Bold" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Rendered preview" })).toBeTruthy();
    expect(screen.getByLabelText("Body")).toBeTruthy();
    fireEvent.blur(screen.getByLabelText("Body"), { relatedTarget: document.body });
    expect(screen.queryByRole("button", { name: "Bold" })).toBeNull();
  });

  test("renders prose as text when read only", () => {
    const Editor = markdownEditorWidget.edit;
    render(<Editor value="**Saved prose**" readOnly />);
    expect(screen.getByText("Saved prose").tagName).toBe("STRONG");
    expect(screen.queryByRole("button", { name: "Bold" })).toBeNull();
  });

  test("opens saved prose as rendered text with a reachable source view", () => {
    const Editor = markdownEditorWidget.edit;
    render(<Editor value="**Saved prose**" field={{ label: "Body" }} />);
    // The hidden source editor also holds the words; the rendered preview is the STRONG.
    const rendered = () => screen.queryAllByText("Saved prose").filter((node) => node.tagName === "STRONG");
    expect(rendered()).toHaveLength(1);
    const sourceButton = screen.getByRole("button", { name: "Markdown source" });
    const preview = rendered()[0]!.closest("[tabindex]");
    expect(preview).not.toBeNull();
    fireEvent.focus(preview!);
    // Preview links must not move between pointer-down focus and click.
    expect(screen.queryByRole("button", { name: "Bold" })).toBeNull();
    fireEvent.click(sourceButton);
    expect(screen.getByRole("button", { name: "Bold" })).toBeTruthy();
    expect(rendered()).toHaveLength(0);
    expect(screen.getByLabelText("Body").className).not.toContain("hidden");
  });

  test("renders saved prose that arrives after the field mounts", () => {
    const Editor = markdownEditorWidget.edit;
    const view = render(<Editor value={undefined} field={{ label: "Body" }} />);
    view.rerender(<Editor value="**Loaded prose**" field={{ label: "Body" }} />);
    expect(screen.getByText("Loaded prose", { selector: "strong" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Markdown source" })).toBeTruthy();
  });

  test("publishes toolbar edits immediately and accepts controlled value feedback", () => {
    const onChange = vi.fn();
    const errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const Editor = markdownEditorWidget.edit;
    function Harness() {
      const [value, setValue] = useState("");
      return <><Editor value={value} field={{ label: "Body" }} onChange={(next) => { onChange(next); setValue(next); }} />
        <button onClick={() => setValue("Reset content")}>Reset</button></>;
    }
    render(<Harness />);

    fireEvent.focus(screen.getByLabelText("Body"));
    fireEvent.click(screen.getByRole("button", { name: "Bold" }));

    expect(onChange).toHaveBeenCalledWith("**bold text**");
    expect(screen.getByRole("textbox", { name: "Body" }).textContent).toBe("**bold text**");
    const reset = screen.getByRole("button", { name: "Reset" });
    // fireEvent.click omits the native focus transfer. Keeping CodeMirror
    // focused makes happy-dom's synchronous selectionchange re-enter its update.
    reset.focus();
    fireEvent.click(reset);
    expect(screen.getByRole("textbox", { name: "Body" }).textContent).toBe("Reset content");
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(errors).not.toHaveBeenCalled();
  });

  test("focusing a preview link preserves its target through the click", () => {
    const Editor = markdownEditorWidget.edit;
    render(<WikilinkProvider resolve={() => ({ href: "/knowledge/parent", broken: false })}>
      <Editor value="[[Parent]]" field={{ label: "Body" }} />
    </WikilinkProvider>);
    const link = screen.getByRole("link", { name: "Parent" });
    fireEvent.focus(link);
    expect(screen.getByRole("link", { name: "Parent" })).toBe(link);
    expect(link.getAttribute("href")).toBe("/knowledge/parent");
    expect(screen.queryByRole("button", { name: "Bold" })).toBeNull();
  });

  test("resolves imported Markdown destinations through native wikilink navigation", () => {
    const resolve = vi.fn(() => ({ href: "/knowledge/guide", broken: false }));
    const Preview = markdownPreviewWidget.read;
    render(<WikilinkProvider resolve={resolve}>
      <Preview value="[A **bold** guide](<wikilink:Guide%20%23%20%5Bone%5D#topic%20one>)" />
    </WikilinkProvider>);
    expect(resolve).toHaveBeenCalledWith("Guide # [one]", "topic one");
    expect(screen.getByRole("link", { name: "A bold guide" }).getAttribute("href")).toBe("/knowledge/guide");
    expect(screen.getByText("bold").tagName).toBe("STRONG");
  });

  test.each(wikilinkCases)("renders the wikilink contract for $markdown", ({ markdown, links, nativeLinks = [] }) => {
    const resolve = vi.fn((_title: string, _fragment?: string) => ({ href: "/knowledge/target", broken: false }));
    const Preview = markdownPreviewWidget.read;
    render(<WikilinkProvider resolve={resolve}><Preview value={markdown} /></WikilinkProvider>);
    expect(resolve.mock.calls).toEqual(links.map(({ title, fragment }) => fragment ? [title, fragment] : [title]));
    for (const link of links) {
      expect(screen.getByRole("link", { name: link.label }).getAttribute("href")).toBe("/knowledge/target");
    }
    for (const link of nativeLinks) {
      expect(screen.getByRole("link", { name: link.label }).getAttribute("href")).toBe(link.href);
    }
  });

  test("heading links use native GitHub slugs with stable duplicate suffixes", () => {
    const Preview = markdownPreviewWidget.read;
    render(<WikilinkProvider resolve={() => ({ broken: true })}>
      <Preview value={[
        "[First](<#Café Setup>)",
        "[Second](#café-setup-1)",
        "[[#Café Setup|Local heading]]",
        "## Café *Setup*",
        "## Café Setup",
      ].join("\n\n")} />
    </WikilinkProvider>);
    const headings = screen.getAllByRole("heading", { name: "Café Setup" });
    expect(headings[0]!.id).toMatch(/^markdown-heading-.+-café-setup$/);
    expect(headings[1]!.id).toBe(`${headings[0]!.id}-1`);
    expect(decodeURIComponent(screen.getByRole("link", { name: "First" }).getAttribute("href") ?? "")).toBe(`#${headings[0]!.id}`);
    expect(decodeURIComponent(screen.getByRole("link", { name: "Second" }).getAttribute("href") ?? "")).toBe(`#${headings[1]!.id}`);
    expect(decodeURIComponent(screen.getByRole("link", { name: "Local heading" }).getAttribute("href") ?? "")).toBe(`#${headings[0]!.id}`);
  });

  test("shared heading text in two previews keeps each local link in its own preview", () => {
    const Preview = markdownPreviewWidget.read;
    const value = "[Jump](#shared)\n\n## Shared";
    const view = render(<><Preview value={value} /><Preview value={value} /></>);
    const ids = screen.getAllByRole("heading", { name: "Shared" }).map(({ id }) => id);
    expect(new Set(ids).size).toBe(2);
    expect(screen.getAllByRole("link", { name: "Jump" }).map((link) => decodeURIComponent(link.getAttribute("href") ?? ""))).toEqual(
      ids.map((id) => `#${id}`),
    );
    view.rerender(<><Preview value={value} /><Preview value={value} /></>);
    expect(screen.getAllByRole("heading", { name: "Shared" }).map(({ id }) => id)).toEqual(ids);
  });

  test("a heading slug that begins with the DOM prefix still resolves as an authored fragment", () => {
    const scroll = vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
    const Preview = markdownPreviewWidget.read;
    render(<WikilinkProvider resolve={() => ({ broken: true })} fragment="markdown-heading-example">
      <Preview value="## Markdown Heading Example" />
    </WikilinkProvider>);
    expect(scroll.mock.contexts).toContain(screen.getByRole("heading", { name: "Markdown Heading Example" }));
  });

  test("wikilinks honor authored link boundaries and escaped or synthesized brackets", () => {
    const resolve = vi.fn(() => ({ href: "/knowledge/guide", broken: false }));
    const Preview = markdownPreviewWidget.read;
    const input = [
      "[see [[Guide]]](https://example.org)",
      "[see also [[Guide]]][external]",
      String.raw`\[[Guide]] and &lbrack;[Guide]] and [[Guide|Go to guide]]`,
      "[external]: https://example.net",
    ].join("\n\n");
    render(<WikilinkProvider resolve={resolve}>
      <Preview value={input} />
    </WikilinkProvider>);
    for (const [label, url] of [
      ["see [[Guide]]", "https://example.org"],
      ["see also [[Guide]]", "https://example.net"],
    ]) {
      const link = screen.getByRole("link", { name: label });
      expect(link.getAttribute("href")).toBe(url);
      expect(link.querySelector("a, button")).toBeNull();
    }
    expect(screen.getByText("[[Guide]] and [[Guide]] and")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Go to guide" }).getAttribute("href")).toBe("/knowledge/guide");
    expect(resolve).toHaveBeenCalledOnce();
  });
});

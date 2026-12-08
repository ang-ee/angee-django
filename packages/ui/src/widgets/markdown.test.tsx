// @vitest-environment happy-dom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, test, vi } from "vitest";

import { AppRuntimeProvider } from "../runtime";
import wikilinks from "./fixtures/wikilinks.json";
import { markdownEditorWidget, markdownPreviewWidget } from "./markdown";
import { Markdown } from "./markdown-prose";
import { WikilinkProvider } from "./wikilink";

const wikilinkCases: readonly {
  markdown: string;
  links: readonly { title: string; fragment?: string; label: string }[];
  nativeLinks?: readonly { href: string; label: string }[];
}[] = wikilinks;

function crossOriginFetchAttributes(container: HTMLElement): string[] {
  const values: string[] = [];
  for (const element of container.querySelectorAll("[src], [srcset], [poster]")) {
    for (const name of ["src", "srcset", "poster"]) {
      const value = element.getAttribute(name);
      if (!value) continue;
      for (const candidate of value.split(",").map((part) => part.trim().split(/\s+/, 1)[0])) {
        if (!candidate || !/^(?:https?:)?\/\//i.test(candidate)) continue;
        try {
          if (new URL(candidate, window.location.href).origin !== window.location.origin) values.push(`${name}=${candidate}`);
        } catch {
          values.push(`${name}=${candidate}`);
        }
      }
    }
  }
  return values;
}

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

  test("loads a remote image when the deployment leaves the policy unset", () => {
    render(<Markdown value="![Remote](https://images.example.test/photo.png)" />);

    expect(screen.getByRole("img", { name: "Remote" }).getAttribute("src"))
      .toBe("https://images.example.test/photo.png");
    expect(screen.queryByRole("button", { name: "Load remote images" })).toBeNull();
  });

  test("loads a remote image from the start when the deployment enables it", () => {
    render(<AppRuntimeProvider runtime={{ remoteImages: true }}>
      <Markdown value="![Remote](https://images.example.test/photo.png)" />
    </AppRuntimeProvider>);

    expect(screen.getByRole("img", { name: "Remote" }).getAttribute("src"))
      .toBe("https://images.example.test/photo.png");
    expect(screen.queryByRole("button", { name: "Load remote images" })).toBeNull();
  });

  test("keeps an unset document mounted when its source changes", () => {
    const view = render(<Markdown value="![Remote](https://images.example.test/photo.png)" />);
    const image = screen.getByRole("img", { name: "Remote" });

    view.rerender(<Markdown value={"![Remote](https://images.example.test/photo.png)\n\nNew paragraph"} />);

    expect(screen.getByRole("img", { name: "Remote" })).toBe(image);
  });

  test("does not replace ordinary images when a knowledge resolver changes identity", () => {
    function Knowledge({ destination }: { destination: string }) {
      return <AppRuntimeProvider runtime={{ remoteImages: false }}>
        <WikilinkProvider resolve={() => ({ href: destination, broken: false })}>
          <Markdown value={"![Local](/media/local.png)\n\n[[Page]]"} />
        </WikilinkProvider>
      </AppRuntimeProvider>;
    }
    const view = render(<Knowledge destination="/knowledge/one" />);
    const image = screen.getByRole("img", { name: "Local" });

    view.rerender(<Knowledge destination="/knowledge/two" />);

    expect(screen.getByRole("img", { name: "Local" })).toBe(image);
    expect(screen.getByRole("link", { name: "Page" }).getAttribute("href")).toBe("/knowledge/two");
  });

  test("withholds every cross-origin image in the parsed document and preserves its meaning", () => {
    const sameOrigin = new URL("/media/local.png", window.location.href).href;
    const resolve = vi.fn(() => ({ href: "/knowledge/guide", broken: false }));
    const rawImage = '<img src="https://raw.example.test/pixel.gif" alt="Raw beacon">';
    const view = render(
      <AppRuntimeProvider runtime={{ remoteImages: false }}>
        <WikilinkProvider resolve={resolve}>
          <Markdown value={[
          "[![Linked beacon][pixel]](https://example.test/read)",
          "![Protocol relative](//cdn.example.test/tracker.png)",
          "![](https://tracker.example.test/open.gif)",
          `![Local](${sameOrigin})`,
          "![Relative](/media/relative.png)",
          "[[Guide]]",
          rawImage,
          "[pixel]: https://images.example.test/photo.png",
        ].join("\n\n")} />
        </WikilinkProvider>
      </AppRuntimeProvider>,
    );

    expect(crossOriginFetchAttributes(view.container)).toEqual([]);
    expect(screen.queryByRole("img", { name: "Linked beacon" })).toBeNull();
    expect(screen.queryByRole("img", { name: "Protocol relative" })).toBeNull();
    expect(screen.getByRole("link", { name: "Linked beacon" }).getAttribute("href"))
      .toBe("https://example.test/read");
    expect(screen.getByText("tracker.example.test")).toBeTruthy();
    expect(screen.getByRole("img", { name: "Local" }).getAttribute("src")).toBe(sameOrigin);
    expect(screen.getByRole("img", { name: "Relative" }).getAttribute("src")).toBe("/media/relative.png");
    expect(screen.getByRole("link", { name: "Guide" }).getAttribute("href")).toBe("/knowledge/guide");
    expect(resolve).toHaveBeenCalledWith("Guide");
    expect(view.container.textContent).toContain(rawImage);
    expect(screen.queryByRole("img", { name: "Raw beacon" })).toBeNull();
    expect(view.container.querySelectorAll("[data-remote-image-placeholder]")).toHaveLength(3);
    const load = screen.getByRole("button", { name: "Load remote images" });
    expect(screen.getByText("Remote images are hidden to protect your privacy.")).toBeTruthy();
    load.focus();
    fireEvent.click(load);

    expect(screen.getByRole("img", { name: "Linked beacon" }).getAttribute("src"))
      .toBe("https://images.example.test/photo.png");
    expect(screen.getByRole("img", { name: "Protocol relative" }).getAttribute("src"))
      .toBe("//cdn.example.test/tracker.png");
    expect(view.container.querySelector('img[src="https://tracker.example.test/open.gif"]'))
      .not.toBeNull();
    expect(view.container.querySelector('img[src="https://tracker.example.test/open.gif"]')?.getAttribute("alt"))
      .toBe("");
    expect(screen.getByRole("img", { name: "Local" }).getAttribute("src")).toBe(sameOrigin);
    expect(screen.getByRole("img", { name: "Relative" }).getAttribute("src")).toBe("/media/relative.png");
    expect(crossOriginFetchAttributes(view.container)).toHaveLength(3);
    expect(screen.getByRole("button", { name: "Remote images loaded" })).toBe(load);
    expect(document.activeElement).toBe(load);
    expect(screen.getByRole("status").textContent).toBe("Remote images are now loaded.");
    expect(screen.queryByRole("img", { name: "Raw beacon" })).toBeNull();
  });

  test("asks again when the rendered Markdown changes", () => {
    const first = "![First](https://images.example.test/first.png)";
    const second = "![Second](https://images.example.test/second.png)";
    const view = render(<AppRuntimeProvider runtime={{ remoteImages: false }}><Markdown value={first} /></AppRuntimeProvider>);
    fireEvent.click(screen.getByRole("button", { name: "Load remote images" }));
    expect(screen.getByRole("img", { name: "First" })).toBeTruthy();

    view.rerender(<AppRuntimeProvider runtime={{ remoteImages: false }}><Markdown value={second} /></AppRuntimeProvider>);

    expect(screen.queryByRole("img", { name: "Second" })).toBeNull();
    expect(screen.getByText("Second").hasAttribute("data-remote-image-placeholder")).toBe(true);
    expect(screen.getByRole("button", { name: "Load remote images" })).toBeTruthy();
    expect(crossOriginFetchAttributes(view.container)).toEqual([]);
  });

  test("keeps the reader choice independent for two instances of the same Markdown", () => {
    const value = "![Beacon](https://images.example.test/beacon.png)";
    render(<AppRuntimeProvider runtime={{ remoteImages: false }}><Markdown value={value} /><Markdown value={value} /></AppRuntimeProvider>);
    const controls = screen.getAllByRole("button", { name: "Load remote images" });
    expect(controls).toHaveLength(2);

    fireEvent.click(controls[0]!);

    expect(screen.getAllByRole("img", { name: "Beacon" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Load remote images" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Remote images loaded" })).toHaveLength(1);
    expect(document.querySelectorAll("[data-remote-image-placeholder]")).toHaveLength(1);
  });

  test("withholds silently in the existing compact cell surface", () => {
    const Cell = markdownPreviewWidget.cell;
    const view = render(<AppRuntimeProvider runtime={{ remoteImages: false }}>
      <Cell value="![Preview](https://images.example.test/preview.png)" />
    </AppRuntimeProvider>);

    expect(screen.getByText("Preview").hasAttribute("data-remote-image-placeholder")).toBe(true);
    expect(screen.queryByRole("button", { name: "Load remote images" })).toBeNull();
    expect(crossOriginFetchAttributes(view.container)).toEqual([]);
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

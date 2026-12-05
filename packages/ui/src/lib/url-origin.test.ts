import { describe, expect, test } from "vitest";

import { isCrossOriginHttpUrl, sameOriginUrl, urlOrigin } from "./url-origin";

describe("URL origins", () => {
  test("resolves relative and absolute addresses through one same-origin decision", () => {
    expect(sameOriginUrl("/media/image.png", "https://app.example.test/root")?.href)
      .toBe("https://app.example.test/media/image.png");
    expect(sameOriginUrl("https://app.example.test/media/image.png", "https://app.example.test/root")?.pathname)
      .toBe("/media/image.png");
    expect(sameOriginUrl("https://images.example.test/image.png", "https://app.example.test/root"))
      .toBeNull();
    expect(isCrossOriginHttpUrl("https://images.example.test/image.png", "https://app.example.test/root"))
      .toBe(true);
    expect(isCrossOriginHttpUrl("https://app.example.test/image.png", "https://app.example.test/root"))
      .toBe(false);
    expect(isCrossOriginHttpUrl("/media/image.png", "https://app.example.test/root"))
      .toBe(false);
    expect(isCrossOriginHttpUrl(String.raw`https:\\images.example.test\pixel.gif`, "https://app.example.test/root"))
      .toBe(true);
    expect(isCrossOriginHttpUrl(String.raw`\\images.example.test\pixel.gif`, "https://app.example.test/root"))
      .toBe(true);
  });

  test("fails closed for missing, malformed and opaque origins", () => {
    expect(sameOriginUrl("https://app.example.test/image.png", undefined)).toBeNull();
    expect(sameOriginUrl("https://%", "https://app.example.test/root")).toBeNull();
    expect(isCrossOriginHttpUrl("https://%", "https://app.example.test/root")).toBe(true);
    expect(isCrossOriginHttpUrl("https://images.example.test/image.png", undefined)).toBe(true);
    expect(sameOriginUrl("data:image/png;base64,AAAA", "https://app.example.test/root")).toBeNull();
    expect(urlOrigin("data:image/png;base64,AAAA")).toBeNull();
    expect(urlOrigin("https://files.example.test/image.png")).toBe("https://files.example.test");
  });
});

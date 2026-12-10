import { describe, expect, test } from "vitest";
import { recipeAxes, tv } from "./variants";

describe("recipeAxes", () => {
  test("reads extended native variants, sorts axes and coerces boolean keys", () => {
    const base = tv({ variants: { disabled: { true: "opacity-50", false: "" } } });
    const recipe = tv({ extend: base, variants: { size: { sm: "p-1", lg: "p-4" }, state: { idle: "", busy: "animate-pulse" } } });
    const axes = recipeAxes(recipe);
    expect(Object.keys(axes)).toEqual(["disabled", "size", "state"]);
    expect(axes).toEqual({ disabled: [false, true], size: ["lg", "sm"], state: ["busy", "idle"] });
    const disabled: readonly boolean[] = axes.disabled;
    const size: readonly ("lg" | "sm")[] = axes.size;
    expect(disabled.length + size.length).toBe(4);
  });

  test("recipes without variants have no axes", () => {
    expect(recipeAxes(tv({ base: "flex" }))).toEqual({});
  });
});

describe("Angee spacing tokens merge as sizes", () => {
  test("a later h-auto replaces a named-token height, so a wrapping control can grow", () => {
    const base = tv({ base: "", variants: { size: { md: "h-input-h px-2" } } });
    const grows = tv({ extend: base, variants: { size: { md: "h-auto min-h-input-h" } } });
    const classes = grows({ size: "md" }).split(" ");
    expect(classes).toContain("h-auto");
    expect(classes).not.toContain("h-input-h");
    expect(classes).toContain("min-h-input-h");
  });
});

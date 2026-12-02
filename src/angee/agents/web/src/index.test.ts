import { composeAddons } from "@angee/app";
import { expectValidBaseAddon } from "@angee/app/testing";
import { describe, expect, test } from "vitest";

import agents from "./index";

describe("agents addon manifest", () => {
  test("satisfies the rendered-addon invariants", () => {
    expect(() => expectValidBaseAddon(agents)).not.toThrow();
  });

  test("registers one page widget as the Agents root's first destination", () => {
    const { dashboards, menus, routes } = composeAddons([agents], { canonicalModelLabel: (label) => label });
    expect(Object.keys(dashboards.definitions)).toEqual(["agents.home"]);
    const home = dashboards.definitions["agents.home"]!;
    expect(home).toMatchObject({ title: "Angee", presentation: "page", editable: false });
    expect(home.widgets).toHaveLength(1);
    expect(home.widgets[0]).toMatchObject({
      id: "angee",
      kind: "authored",
      data: { shape: "none", binding: { dashboardKey: home.key, widgetId: "angee" } },
    });
    expect(home.authored?.angee).toBeDefined();
    const root = menus[0]!;
    expect(root.id).toBe("agents");
    expect(root.children?.[0]).toMatchObject({
      id: home.key, label: home.title, route: "dashboards.addon", params: { key: home.key },
    });
    expect(routes.find(({ name }) => name === home.key)).toBeUndefined();
  });
});

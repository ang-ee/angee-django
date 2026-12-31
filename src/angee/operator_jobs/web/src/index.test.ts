import { composeAddons } from "@angee/app";
import operator from "@angee/operator";
import { describe, expect, test } from "vitest";

import operatorJobs from "./index";

describe("operator_jobs addon", () => {
  test("adds its Workers page under Operator", () => {
    const { menus } = composeAddons(
      [operator, { ...operatorJobs, dependsOn: ["operator"] }],
      { canonicalModelLabel: (label) => label },
    );
    const root = menus.find((item) => item.id === "operator");
    expect(root?.children?.find((item) => item.id === "operator_jobs.workers")).toMatchObject({
      route: "operator_jobs.workers",
    });
  });
});

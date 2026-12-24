import { expectValidBaseAddon } from "@angee/app/testing";
import { describe, expect, test } from "vitest";

import knowledgeMessaging from "./index";

describe("knowledge_messaging addon manifest", () => {
  test("satisfies the rendered-addon invariants", () => {
    expect(() => expectValidBaseAddon(knowledgeMessaging)).not.toThrow();
  });
});

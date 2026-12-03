import { describe, expect, test } from "vitest";

import { statementVerb } from "./history-entries";

describe("statementVerb", () => {
  test("a first version asserts, a later applied version applies", () => {
    expect(statementVerb({ history_type: "CREATED", status: "ASSERTED", applied: false })).toBe("asserted");
    expect(statementVerb({ history_type: "CHANGED", status: "ASSERTED", applied: true })).toBe("applied");
    expect(statementVerb({ history_type: "CHANGED", status: "ASSERTED", applied: false })).toBe("asserted");
  });

  test("a terminal status speaks for itself, whatever the version", () => {
    expect(statementVerb({ history_type: "CHANGED", status: "WITHDRAWN", applied: false })).toBe("withdrawn");
    expect(statementVerb({ history_type: "CREATED", status: "QUARANTINED", applied: false })).toBe("quarantined");
  });
});

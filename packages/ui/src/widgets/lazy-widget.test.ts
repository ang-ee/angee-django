import { expect, test } from "vitest";

import { lazyWidget } from "./lazy-widget";
import { textWidget } from "./text";

test("a lazy widget declares the flags a form reads before its code loads", () => {
  const loads = () => Promise.resolve(textWidget);
  expect(lazyWidget(loads, { controlLabelMode: "group", acceptsRowTemplate: true })).toMatchObject({
    controlLabelMode: "group", acceptsRowTemplate: true,
  });
  expect(lazyWidget(loads)).not.toHaveProperty("controlLabelMode");
});

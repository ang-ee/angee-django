// @vitest-environment happy-dom
import { act, screen, waitFor } from "@testing-library/react";
import { DrawerRail } from "@angee/ui/chrome/DrawerRail";
import { DrawerProvider } from "@angee/ui/layouts/drawer-context";
import { expect, test, vi } from "vitest";

import { createApp, PassthroughChrome, type CreateAppInput } from "./create-app";
import { startErrorReporting } from "./error-reporting";
import { TEST_SCHEMAS } from "./testing";

const sentry = vi.hoisted(() => ({ attachTo: vi.fn((_tab: unknown) => () => {}), setUser: vi.fn() }));

vi.mock("@sentry/react", () => ({
  init: vi.fn(),
  reactErrorHandler: vi.fn(() => () => {}),
  feedbackIntegration: vi.fn(() => ({ name: "Feedback" })),
  getFeedback: () => ({ attachTo: sentry.attachTo }),
  setUser: sentry.setUser,
}));

const identityFetch: typeof fetch = async () => Response.json({ data: {
  current_user: {
    id: "user-1", username: "ada", firstName: "Ada", lastName: "Lovelace", email: "ada@example.test",
    roleRefs: [], preferences: {},
  },
  real_user: null, viewable_people: [],
} });

function RightRail() {
  return <DrawerProvider><DrawerRail edge="right" /><p>Home page</p></DrawerProvider>;
}

const input: CreateAppInput = {
  addons: [{ id: "pages", routes: [{ name: "pages.home", path: "/home", component: RightRail }] }],
  layouts: { console: { chrome: PassthroughChrome, requireAuth: false } },
  schemas: {
    public: { ...TEST_SCHEMAS.public, fetch: identityFetch },
    console: { ...TEST_SCHEMAS.console, fetch: identityFetch },
  },
};

async function mounted(app: ReturnType<typeof createApp>, run: () => Promise<void>): Promise<void> {
  history.replaceState(null, "", "/home");
  const host = document.createElement("div");
  document.body.append(host);
  const root = app.mount(host);
  try {
    await screen.findByText("Home page");
    await run();
  } finally {
    act(() => root.unmount());
    host.remove();
  }
}

test("the console's right edge offers the Feedback tab only while error reporting runs, naming the signed-in person", async () => {
  await mounted(createApp(input), async () => {
    expect(screen.queryByRole("button", { name: "Feedback" })).toBeNull();
  });
  expect(sentry.setUser).not.toHaveBeenCalled();

  await startErrorReporting({ dsn: "https://key@sentry.example.invalid/1" });
  await mounted(createApp(input), async () => {
    const tab = await screen.findByRole("button", { name: "Feedback" });
    expect(sentry.attachTo).toHaveBeenLastCalledWith(tab);
    await waitFor(() => expect(sentry.setUser).toHaveBeenLastCalledWith({ id: "user-1", username: "ada", email: "ada@example.test" }));
  });
});

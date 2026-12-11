import { beforeEach, expect, test, vi } from "vitest";

const sentry = vi.hoisted(() => {
  const handler = vi.fn();
  const detach = vi.fn();
  return {
    loads: 0, handler, detach, init: vi.fn(), setUser: vi.fn(),
    reactErrorHandler: vi.fn((_callback?: unknown) => handler),
    feedbackIntegration: vi.fn((_options?: unknown) => ({ name: "Feedback" })),
    attachTo: vi.fn((_tab: unknown) => detach),
  };
});

vi.mock("@sentry/react", () => {
  sentry.loads += 1;
  return {
    init: sentry.init, reactErrorHandler: sentry.reactErrorHandler, setUser: sentry.setUser,
    feedbackIntegration: sentry.feedbackIntegration, getFeedback: () => ({ attachTo: sentry.attachTo }),
  };
});

/** A fresh module graph per test, so each test sees whether the SDK chunk was loaded. */
async function load() {
  return import("./error-reporting");
}

const FEEDBACK = { name: "Feedback" };
const ADA = { id: "user-1", username: "ada", email: "ada@example.test" };

beforeEach(() => {
  vi.resetModules();
  vi.clearAllMocks();
  vi.restoreAllMocks();
  sentry.loads = 0;
});

test.each([undefined, {}, { dsn: "" }, { dsn: undefined, environment: "production" }])(
  "never loads the Sentry SDK, leaves React's handlers alone and offers no Feedback tab without a DSN (%o)",
  async (input) => {
    const { feedbackTab, setFeedbackUser, startErrorReporting } = await load();

    await expect(startErrorReporting(input)).resolves.toEqual({});
    setFeedbackUser(ADA);
    expect(feedbackTab()).toBeUndefined();
    expect(sentry.loads).toBe(0);
    expect(sentry.init).not.toHaveBeenCalled();
  },
);

test("starts Sentry with the DSN and environment and reports every React root error", async () => {
  const { startErrorReporting } = await load();

  const options = await startErrorReporting({ dsn: "https://key@sentry.example.invalid/1", environment: "production" });

  expect(sentry.loads).toBe(1);
  expect(sentry.init).toHaveBeenCalledExactlyOnceWith({
    dsn: "https://key@sentry.example.invalid/1",
    environment: "production",
    beforeBreadcrumb: expect.any(Function),
    beforeSend: expect.any(Function),
    integrations: [FEEDBACK],
  });
  expect(options).toEqual({
    onUncaughtError: sentry.handler,
    onCaughtError: sentry.handler,
    onRecoverableError: sentry.handler,
  });
});

test("keeps React's console output beside the report", async () => {
  const { startErrorReporting } = await load();
  const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
  await startErrorReporting({ dsn: "https://key@sentry.example.invalid/1" });
  const [callback] = sentry.reactErrorHandler.mock.calls[0] ?? [];
  const failure = new Error("render failed");

  (callback as (error: unknown) => void)(failure);

  expect(consoleError).toHaveBeenCalledExactlyOnceWith(failure);
});

test("omits an empty environment so the SDK keeps its default", async () => {
  const { startErrorReporting } = await load();

  await startErrorReporting({ dsn: "https://key@sentry.example.invalid/1", environment: "" });

  expect(sentry.init).toHaveBeenCalledExactlyOnceWith({
    dsn: "https://key@sentry.example.invalid/1",
    beforeBreadcrumb: expect.any(Function),
    beforeSend: expect.any(Function),
    integrations: [FEEDBACK],
  });
});

test("starts Sentry's feedback form, opened from the Feedback tab and naming the signed-in person", async () => {
  const { feedbackTab, setFeedbackUser, startErrorReporting } = await load();
  await startErrorReporting({ dsn: "https://key@sentry.example.invalid/1" });
  const tab = {} as HTMLButtonElement;

  expect(sentry.feedbackIntegration).toHaveBeenCalledExactlyOnceWith({
    autoInject: false,
    colorScheme: "system",
    formTitle: "Send Feedback",
    submitButtonLabel: "Send",
    showBranding: false,
    showName: false,
    showEmail: false,
    enableScreenshot: true,
    useSentryUser: { email: "email", name: "username" },
  });
  const feedback = feedbackTab();
  expect(feedback).toMatchObject({ title: "Feedback", icon: "comments" });
  expect(feedback?.attach?.(tab)).toBe(sentry.detach);
  expect(sentry.attachTo).toHaveBeenCalledExactlyOnceWith(tab);

  setFeedbackUser(ADA);
  setFeedbackUser(null);
  expect(sentry.setUser.mock.calls).toEqual([[ADA], [null]]);
});

test("leaves the signed-in person out of error events", async () => {
  const { startErrorReporting } = await load();
  await startErrorReporting({ dsn: "https://key@sentry.example.invalid/1" });
  const [options] = sentry.init.mock.calls[0] ?? [];
  const { beforeSend } = options as { beforeSend: (event: object) => object };

  expect(beforeSend({ message: "failed", user: ADA })).toEqual({ message: "failed" });
});

test("leaves URL fragments, which can carry a sign-in token, out of breadcrumbs and events", async () => {
  const { startErrorReporting } = await load();
  await startErrorReporting({ dsn: "https://key@sentry.example.invalid/1" });
  const [options] = sentry.init.mock.calls[0] ?? [];
  const { beforeBreadcrumb, beforeSend } = options as {
    beforeBreadcrumb: (breadcrumb: object) => { data?: Record<string, unknown> };
    beforeSend: (event: object) => { request?: { url?: string; method?: string } };
  };

  expect(beforeBreadcrumb({
    category: "navigation",
    data: { from: "/sign-in-link#token=usr_abc.secret", to: "/sign-in-link" },
  }).data).toEqual({ from: "/sign-in-link", to: "/sign-in-link" });
  expect(beforeBreadcrumb({ category: "fetch", data: { url: "/graphql/public/", method: "POST" } }).data)
    .toEqual({ url: "/graphql/public/", method: "POST" });
  expect(beforeBreadcrumb({ category: "console", message: "kept" })).toEqual({ category: "console", message: "kept" });
  expect(beforeSend({ request: { url: "https://app.example.test/sign-in-link#token=usr_abc.secret", method: "GET" } }).request)
    .toEqual({ url: "https://app.example.test/sign-in-link", method: "GET" });
  expect(beforeSend({ message: "no request" })).toEqual({ message: "no request" });
});

test("leaves URL fragments out of stack frame locations, and accepts exceptions without frames", async () => {
  const { startErrorReporting } = await load();
  await startErrorReporting({ dsn: "https://key@sentry.example.invalid/1" });
  const [options] = sentry.init.mock.calls[0] ?? [];
  const { beforeSend } = options as { beforeSend: (event: object) => Record<string, unknown> };
  const page = "https://app.example.test/sign-in-link";

  expect(beforeSend({
    exception: { values: [{ type: "Error", stacktrace: { frames: [
      { filename: `${page}#token=usr_abc.secret`, abs_path: `${page}#token=usr_abc.secret`, lineno: 3 },
      { filename: "https://app.example.test/assets/app.js", lineno: 9 },
    ] } }] },
  }).exception).toEqual({ values: [{ type: "Error", stacktrace: { frames: [
    { filename: page, abs_path: page, lineno: 3 },
    { filename: "https://app.example.test/assets/app.js", lineno: 9 },
  ] } }] });
  expect(beforeSend({ exception: { values: [{ type: "Error", value: "no frames" }] } }))
    .toEqual({ exception: { values: [{ type: "Error", value: "no frames" }] } });
});

test("boots without reporting or a Feedback tab when the SDK cannot start", async () => {
  const { feedbackTab, startErrorReporting } = await load();
  const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
  sentry.init.mockImplementationOnce(() => { throw new Error("blocked"); });

  await expect(startErrorReporting({ dsn: "https://key@sentry.example.invalid/1" })).resolves.toEqual({});
  expect(warn).toHaveBeenCalledOnce();
  expect(feedbackTab()).toBeUndefined();
});

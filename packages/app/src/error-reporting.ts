import type { DockedDrawerContent } from "@angee/ui/runtime";
import type { Breadcrumb, ErrorEvent } from "@sentry/react";
import type { RootOptions } from "react-dom/client";

import type { AuthUser } from "./providers/auth";

/** Host error-reporting settings. An empty or missing DSN keeps the Sentry SDK unloaded. */
export interface ErrorReportingInput {
  readonly dsn?: string | undefined;
  readonly environment?: string | undefined;
}

/** `url` without its fragment, which can carry a credential such as a sign-in link's token. */
function withoutFragment(url: string): string {
  const index = url.indexOf("#");
  return index < 0 ? url : url.slice(0, index);
}

/** Drop URL fragments from a breadcrumb's navigation (`from`, `to`) and request (`url`) data. */
function scrubBreadcrumb(breadcrumb: Breadcrumb): Breadcrumb {
  if (!breadcrumb.data) return breadcrumb;
  const data = { ...breadcrumb.data };
  for (const key of ["from", "to", "url"]) {
    const value: unknown = data[key];
    if (typeof value === "string") data[key] = withoutFragment(value);
  }
  return { ...breadcrumb, data };
}

/**
 * Drop URL fragments from the page address and the stack frame locations an
 * event records, and drop the signed-in person, whom only feedback names:
 * Sentry never passes feedback through `beforeSend`.
 */
function scrubEvent({ user: _user, ...event }: ErrorEvent): ErrorEvent {
  const url = event.request?.url;
  const values = event.exception?.values?.map((value) => {
    const frames = value.stacktrace?.frames;
    if (!frames) return value;
    return {
      ...value,
      stacktrace: {
        ...value.stacktrace,
        frames: frames.map((frame) => ({
          ...frame,
          ...(frame.filename === undefined ? {} : { filename: withoutFragment(frame.filename) }),
          ...(frame.abs_path === undefined ? {} : { abs_path: withoutFragment(frame.abs_path) }),
        })),
      },
    };
  });
  return {
    ...event,
    ...(typeof url === "string" ? { request: { ...event.request, url: withoutFragment(url) } } : {}),
    ...(values && event.exception ? { exception: { ...event.exception, values } } : {}),
  };
}

/** The SDK `startErrorReporting` started; unset without a DSN or when it could not start. */
let started: typeof import("@sentry/react") | undefined;

/**
 * Start Sentry for a configured DSN and resolve the React root options that
 * report uncaught, caught and recoverable render errors to it.
 *
 * Without a DSN the SDK chunk is never imported and React keeps its default
 * handlers. A failure to load or start the SDK is reported to the console and
 * never stops the application from booting. Every app's error reports leave
 * URL fragments out of navigation breadcrumbs, event addresses and stack frame
 * locations, since a page URL can name an inline script's frames, and leave
 * the signed-in person out. Sentry's feedback form starts with it, opened from
 * the console's Feedback tab (`feedbackTab`); feedback skips `beforeSend`, so
 * it names the person (`setFeedbackUser`) and keeps the console page's address.
 */
export async function startErrorReporting(input: ErrorReportingInput | undefined): Promise<RootOptions> {
  if (!input?.dsn) return {};
  try {
    const Sentry = await import("@sentry/react");
    Sentry.init({
      dsn: input.dsn,
      ...(input.environment ? { environment: input.environment } : {}),
      beforeBreadcrumb: scrubBreadcrumb,
      beforeSend: scrubEvent,
      integrations: [Sentry.feedbackIntegration({
        autoInject: false,
        colorScheme: "system",
        formTitle: "Send Feedback",
        submitButtonLabel: "Send",
        showBranding: false,
        // The signed-in person (`setFeedbackUser`) names the feedback.
        showName: false,
        showEmail: false,
        enableScreenshot: true,
        useSentryUser: { email: "email", name: "username" },
      })],
    });
    started = Sentry;
    // Replacing React's handlers would silence its console output; keep it beside the report.
    const report = Sentry.reactErrorHandler((error: unknown) => { console.error(error); });
    return { onUncaughtError: report, onCaughtError: report, onRecoverableError: report };
  } catch (error) {
    console.warn("[angee] Error reporting is unavailable; the app continues without it.", error);
    return {};
  }
}

/** The shell's Feedback tab, which opens Sentry's feedback form, while error reporting runs. */
export function feedbackTab(): DockedDrawerContent | undefined {
  const feedback = started?.getFeedback();
  return feedback && { title: "Feedback", icon: "comments", attach: (tab) => feedback.attachTo(tab) };
}

/** Name the person feedback comes from, or nobody once they sign out. */
export function setFeedbackUser(user: Pick<AuthUser, "id" | "username" | "email"> | null): void {
  started?.setUser(user && { id: user.id, username: user.username, email: user.email });
}

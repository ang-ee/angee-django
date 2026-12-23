import { describe, expect, test, vi } from "vitest";
import { QueryClient, QueryObserver } from "@tanstack/react-query";

import {
  createAngeeAuthProviderFromRequest,
  currentUserToAuthState,
  identityQueryOptions,
} from "./auth";
import {
  AngeeCurrentUserDocument,
  AngeeLoginDocument,
  AngeeLogoutDocument,
} from "./documents.public";
import { AngeeViewAsIdentityDocument } from "./documents.console";

const currentUser = {
  id: "user_1",
  username: "ada",
  firstName: "Ada",
  lastName: "Lovelace",
  email: "ada@example.com",
  isStaff: true,
  isActive: true,
  preferences: { chrome: "compact" },
  roleRefs: ["angee/role:admin"],
};

describe("Angee app auth provider", () => {
  test.each([true, false, null, undefined])("normalizes the usable-password fact (%s) through the existing identity read", async (hasUsablePassword) => {
    const request = vi.fn(async (document: unknown) => {
      expect(document).toBe(AngeeCurrentUserDocument);
      return { current_user: { ...currentUser, hasUsablePassword } };
    });
    const provider = createAngeeAuthProviderFromRequest(request as never);
    await expect(provider.getIdentity?.()).resolves.toMatchObject({ hasUsablePassword: hasUsablePassword ?? undefined });
    expect(request).toHaveBeenCalledOnce();
  });

  test("route checks reuse the resolved session while an invalidated observer refreshes it", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const request = vi.fn(async () => ({ current_user: currentUser }));
    const identityRequest = vi.fn(async () => ({ current_user: currentUser, real_user: currentUser }));
    const provider = createAngeeAuthProviderFromRequest(request as never, { queryClient, identityRequest: identityRequest as never });

    await queryClient.query(identityQueryOptions(provider));
    await queryClient.invalidateQueries({ queryKey: identityQueryOptions(provider).queryKey, refetchType: "none" });
    await provider.check();
    await provider.getPermissions?.();

    expect(request).not.toHaveBeenCalled();
    expect(identityRequest).toHaveBeenCalledOnce();
  });

  test("an explicit invalidation re-reads the session once through the mounted observer and route checks follow it", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let session: typeof currentUser | null = currentUser;
    const request = vi.fn(async () => ({ current_user: session }));
    const provider = createAngeeAuthProviderFromRequest(request as never, { queryClient });
    const query = identityQueryOptions(provider);
    // The app shell's `useGetIdentity` keeps one observer on the entry for the whole session.
    const unsubscribe = new QueryObserver(queryClient, query).subscribe(() => undefined);
    try {
      await expect(provider.check()).resolves.toEqual({ authenticated: true });
      session = null;
      await queryClient.invalidateQueries({ queryKey: query.queryKey });
      await expect(provider.check()).resolves.toEqual({ authenticated: false, redirectTo: "/login" });
      await expect(provider.getPermissions?.()).resolves.toEqual([]);
    } finally {
      unsubscribe();
    }
    expect(request).toHaveBeenCalledTimes(2);
  });

  test("a logout leaves no cached session for the next route check to reuse", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let session: typeof currentUser | null = currentUser;
    const request = vi.fn(async (document: unknown) => {
      if (document !== AngeeLogoutDocument) return { current_user: session };
      session = null;
      return { logout: true };
    });
    const provider = createAngeeAuthProviderFromRequest(request as never, {
      queryClient,
      // `createApp` resets the session queries on every auth change; a reset entry holds no answer to reuse.
      onAuthChange: () => { void queryClient.resetQueries(); },
    });

    await expect(provider.check()).resolves.toEqual({ authenticated: true });
    await expect(provider.logout({})).resolves.toEqual({ success: true });
    await expect(provider.check()).resolves.toEqual({ authenticated: false, redirectTo: "/login" });
    expect(request).toHaveBeenCalledTimes(3);
  });

  test("console IAM alone supplies the viewed and real identity, signed in or not", async () => {
    const viewed = { ...currentUser, id: "person-2", username: "grace", firstName: "Grace", lastName: "Hopper", roleRefs: [] };
    let session: { current_user: typeof viewed | null; real_user: typeof currentUser | null } = {
      current_user: viewed, real_user: currentUser,
    };
    const request = vi.fn();
    const identityRequest = vi.fn(async (document) => {
      expect(document).toBe(AngeeViewAsIdentityDocument);
      return session as never;
    });
    const provider = createAngeeAuthProviderFromRequest(request as never, { identityRequest });
    const identity = await provider.getIdentity?.();
    expect(identity).toMatchObject({ id: viewed.id, name: "Grace Hopper", roles: [], realUser: { id: currentUser.id } });
    // The view-as picker reads the people it offers on its own; the identity never waits for them.
    expect(identity).not.toHaveProperty("viewablePeople");
    session = { current_user: null, real_user: null };
    await expect(provider.getIdentity?.()).resolves.toBeNull();
    expect(identityRequest).toHaveBeenCalledTimes(2);
    expect(request).not.toHaveBeenCalled();
  });
  test("maps currentUser into Refine identity and permissions", async () => {
    const provider = createAngeeAuthProviderFromRequest(async (document) => {
      expect(document).toBe(AngeeCurrentUserDocument);
      return { current_user: currentUser } as never;
    });

    await expect(provider.check()).resolves.toEqual({ authenticated: true });
    await expect(provider.getIdentity?.()).resolves.toEqual(
      expect.objectContaining({
        id: "user_1",
        name: "Ada Lovelace",
        roles: ["angee/role:admin"],
      }),
    );
    await expect(provider.getPermissions?.()).resolves.toEqual([
      "angee/role:admin",
    ]);
  });

  test("returns an unauthenticated check response when currentUser is empty", async () => {
    const provider = createAngeeAuthProviderFromRequest(async () => ({
      current_user: null,
    }) as never);

    await expect(provider.check()).resolves.toEqual({
      authenticated: false,
      redirectTo: "/login",
    });
  });

  test("rejects a transient identity failure with bounded transport copy", async () => {
    const sentinel = "identity-request-secret";
    const provider = createAngeeAuthProviderFromRequest(async () => {
      const error = new Error(`GraphQL Error (Code: 502): request variables ${sentinel}`);
      Object.assign(error, { response: { status: 502 }, request: { variables: sentinel } });
      throw error;
    });

    await expect(provider.check()).rejects.toThrow("Request failed.");
  });

  test("does not invent an authenticated session on an initial transport failure", async () => {
    const provider = createAngeeAuthProviderFromRequest(async () => {
      throw Object.assign(new Error("gateway"), { response: { status: 502 }, request: {} });
    });
    await expect(provider.check()).rejects.toThrow("Request failed.");
  });

  test("redirects when the identity endpoint explicitly returns 401", async () => {
    const provider = createAngeeAuthProviderFromRequest(async () => {
      throw Object.assign(new Error("unauthorized"), { response: { status: 401 } });
    });

    await expect(provider.check()).resolves.toEqual(expect.objectContaining({
      authenticated: false,
      redirectTo: "/login",
    }));
  });

  test("logs in and logs out through the Refine auth contract", async () => {
    const onAuthChange = vi.fn();
    const request = vi.fn(async (document: unknown, variables?: object) => {
      if (document === AngeeLoginDocument) {
        expect(variables).toEqual({ username: "ada", password: "secret" });
        return { login: { ok: true, user: currentUser } };
      }
      if (document === AngeeLogoutDocument) return { logout: true };
      throw new Error("Unexpected document");
    });
    const provider = createAngeeAuthProviderFromRequest(request as never, {
      onAuthChange,
    });

    await expect(
      provider.login({ username: "ada", password: "secret" }),
    ).resolves.toEqual(
      expect.objectContaining({
        success: true,
        ok: true,
        user: expect.objectContaining({ username: "ada" }),
      }),
    );
    await expect(provider.logout({})).resolves.toEqual({ success: true });
    expect(onAuthChange).toHaveBeenCalledTimes(2);
  });

  test("never exposes login request variables from a transport error", async () => {
    const sentinel = "password-must-never-render";
    const provider = createAngeeAuthProviderFromRequest(async () => {
      const error = new Error(`GraphQL Error: request variables { password: ${sentinel} }`);
      Object.assign(error, { response: { status: 429, error: "Account locked" } });
      throw error;
    });

    const result = await provider.login({ username: "admin", password: sentinel });
    expect(result.success).toBe(false);
    expect(result.error?.message).toBe(
      "Too many sign-in attempts. Try again later or contact an administrator.",
    );
    expect(result.error?.message).not.toContain(sentinel);
    expect(result.error?.message).not.toContain("variables");
  });

  test.each([
    [{ response: { status: 401 } }, "Invalid username or password."],
    [{ response: { errors: [{ message: "denied", extensions: { code: "UNAUTHENTICATED", kind: "denial" } }] } }, "Invalid username or password."],
    [new Error("query and secret variables"), "Sign-in request failed. Please try again."],
  ])("maps auth failures to bounded user-facing copy", async (caught, expected) => {
    const provider = createAngeeAuthProviderFromRequest(async () => { throw caught; });
    const result = await provider.login({ username: "ada", password: "sentinel" });
    expect(result.error?.message).toBe(expected);
    expect(result.error?.message).not.toContain("sentinel");
  });

  test("preserves the normal invalid-credential result without an error message", async () => {
    const provider = createAngeeAuthProviderFromRequest(async () => ({
      login: { ok: false, user: null },
    }) as never);
    await expect(provider.login({ username: "ada", password: "wrong" })).resolves.toEqual({
      success: false,
      ok: false,
      user: null,
    });
  });

  test("does not log out a valid Django session for another provider's 401", async () => {
    const request = vi.fn(async (document: unknown) => {
      expect(document).toBe(AngeeCurrentUserDocument);
      return { current_user: currentUser };
    });
    const provider = createAngeeAuthProviderFromRequest(request as never);
    const error = Object.assign(new Error("operator token expired"), {
      response: { status: 401 },
    });

    await expect(provider.onError(error)).resolves.toEqual({
      error: expect.objectContaining({ message: "This request requires authentication." }),
    });
    expect(request).toHaveBeenCalledTimes(1);
  });

  test("freshly verifies a cached positive identity and deduplicates concurrent 401 probes", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let resolveProbe!: (value: { current_user: null }) => void;
    const request = vi.fn(() => new Promise<{ current_user: null }>((resolve) => {
      resolveProbe = resolve;
    }));
    const provider = createAngeeAuthProviderFromRequest(request as never, { queryClient });
    queryClient.setQueryData(identityQueryOptions(provider).queryKey, {
      id: "user_1", name: "Ada Lovelace",
    });
    const error = Object.assign(new Error("expired"), { response: { status: 401 } });
    const first = provider.onError(error);
    const second = provider.onError(error);
    resolveProbe({ current_user: null });
    await expect(Promise.all([first, second])).resolves.toEqual([
      expect.objectContaining({ logout: true }),
      expect.objectContaining({ logout: true }),
    ]);
    expect(request).toHaveBeenCalledTimes(1);
  });

  test.each([
    ["anonymous", async () => ({ current_user: null })],
    ["unauthorized", async () => { throw Object.assign(new Error("unauthorized"), { response: { status: 401 } }); }],
  ])("logs out after a %s authoritative identity response", async (_case, request) => {
    const provider = createAngeeAuthProviderFromRequest(request as never);
    const error = Object.assign(new Error("request unauthorized"), {
      response: { status: 401 },
    });

    await expect(provider.onError(error)).resolves.toEqual({
      logout: true,
      redirectTo: "/login",
      error: expect.objectContaining({ message: "This request requires authentication." }),
    });
  });

  test("preserves the session when the authoritative identity probe fails transiently", async () => {
    const provider = createAngeeAuthProviderFromRequest(async () => {
      throw Object.assign(new Error("gateway unavailable"), { response: { status: 502 } });
    });
    const error = Object.assign(new Error("request unauthorized"), {
      response: { status: 401 },
    });

    await expect(provider.onError(error)).resolves.toEqual({
      error: expect.objectContaining({ message: "This request requires authentication." }),
    });
  });

  test.each(["status", "statusCode"])(
    "bounds sensitive top-level %s unauthorized errors",
    async (field) => {
      const sentinel = "provider-secret-must-not-render";
      const provider = createAngeeAuthProviderFromRequest(async () => ({ current_user: currentUser }) as never);
      const error = Object.assign(new Error(sentinel), { [field]: 401 });

      const result = await provider.onError(error);
      expect(result).not.toHaveProperty("logout");
      expect(result.error?.message).toBe("This request requires authentication.");
      expect(result.error?.message).not.toContain(sentinel);
    },
  );

  test.each([
    Object.assign(new Error("forbidden"), { response: { status: 403 } }),
    Object.assign(new Error("permission denied"), {
      response: { errors: [{ message: "Permission denied.", extensions: { code: "FORBIDDEN", kind: "denial" } }] },
    }),
  ])("reports permission failures without probing identity or logging out", async (error) => {
    const request = vi.fn();
    const provider = createAngeeAuthProviderFromRequest(request as never);

    const result = await provider.onError(error);
    expect(result).not.toHaveProperty("logout");
    expect(result).not.toHaveProperty("redirectTo");
    expect(result.error).toBeInstanceOf(Error);
    expect(request).not.toHaveBeenCalled();
  });

  test("the read that yields the identity asks which requires refs it holds; the identity carries them", async () => {
    const refs = ["iam.User#create", "iam.User#read__last_login"];
    const request = vi.fn(async (document: unknown) => {
      expect(document).toBe(AngeeCurrentUserDocument);
      return { current_user: { ...currentUser, permitted: ["iam.User#create"] } };
    });
    const publicOnly = createAngeeAuthProviderFromRequest(request as never, { requires: refs });
    await expect(publicOnly.getIdentity?.()).resolves.toMatchObject({ permitted: ["iam.User#create"] });
    expect(request).toHaveBeenLastCalledWith(AngeeCurrentUserDocument, { refs });

    // With a console schema the console read is the only identity read, and it asks.
    request.mockClear();
    const identityRequest = vi.fn(async () => ({ current_user: { ...currentUser, permitted: refs }, real_user: null }));
    const withConsole = createAngeeAuthProviderFromRequest(request as never, { requires: refs, identityRequest: identityRequest as never });
    await expect(withConsole.getIdentity?.()).resolves.toMatchObject({ permitted: refs, realUser: null });
    expect(request).not.toHaveBeenCalled();
    expect(identityRequest).toHaveBeenCalledExactlyOnceWith(AngeeViewAsIdentityDocument, { refs });
    // An identity read without refs carries none, so declarations stand; signed out there is no identity.
    expect(currentUserToAuthState(currentUser).user?.permitted).toBeUndefined();
    expect(currentUserToAuthState(null).user).toBeNull();
  });

  test("auth state uses role refs for role checks", () => {
    const auth = currentUserToAuthState(currentUser);

    expect(auth.status).toBe("authenticated");
    expect(auth.hasRole("angee/role:admin")).toBe(true);
    expect(auth.hasRole("angee/role:viewer")).toBe(false);
  });

});

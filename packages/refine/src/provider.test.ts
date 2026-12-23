import { afterEach, describe, expect, test, vi } from "vitest";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { parse } from "graphql";
import type { AngeeLiveResource, GraphQLWsClient } from "./provider";

import {
  ANGEE_HASURA_PROVIDER_OPTIONS,
  boundedGraphQLTransportError,
  publicGraphQLError,
  createAngeeGraphQLClient,
  createAngeeHasuraDataProvider,
  createAngeeChangeLiveProvider,
  hasGraphQLAnswer,
  resolveGraphQLWebSocketEndpoint,
  retryableQueryError,
} from "./provider";

function jsonResponse(data: unknown): Response {
  return new Response(JSON.stringify({ data }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function invalidationClient(invalidateQueries: QueryClient["invalidateQueries"]) {
  const client = new QueryClient();
  return {
    invalidateQueries,
    getQueryCache: () => client.getQueryCache(),
  };
}

afterEach(() => {
  vi.clearAllTimers();
  vi.useRealTimers();
});

describe("Angee Hasura provider defaults", () => {
  test("sends typed creation and revision arguments through native CRUD documents", async () => {
    const requests: { query: string; variables: Record<string, unknown> }[] = [];
    const provider = createAngeeHasuraDataProvider({
      url: "https://example.invalid/graphql", auth: (request) => request,
      mutations: { notes: {
        create: { root: "insert_notes_one", inputType: "notes_insert_input", arguments: [{ name: "idempotency_key", type: "String!" }] },
        update: { root: "update_notes_by_pk", inputType: "notes_set_input", arguments: [{ name: "expected_revision", type: "Int!" }] },
      } },
      fetch: async (_input, init) => {
        requests.push(JSON.parse(String(init?.body)));
        return jsonResponse({ insert_notes_one: { id: "note-1" }, update_notes_by_pk: { id: "note-1", revision: 4 } });
      },
    });
    const created = await provider.create({ resource: "notes", variables: { title: "New" },
      meta: { fields: ["id"], gqlVariables: { idempotency_key: "session-key", expected_revision: 99 } } });
    expect(created.data.id).toBe("note-1");
    const updated = await provider.update({ resource: "notes", id: "note-1", variables: { title: "Changed" },
      meta: { fields: ["id", "revision"], gqlVariables: { expected_revision: 3 } } });
    expect(updated.data.revision).toBe(4);
    expect(requests[0]?.variables).toMatchObject({ object: { title: "New" }, idempotency_key: "session-key" });
    expect(requests[0]?.query).toContain("$idempotency_key: String!");
    expect(requests[0]?.variables).not.toHaveProperty("expected_revision");
    expect(requests[1]?.variables).toMatchObject({ object: { title: "Changed" }, pk_columns: { id: "note-1" }, expected_revision: 3 });
    expect(requests[1]?.query).toContain("$expected_revision: Int!");
    expect(requests[1]?.query).toContain("expected_revision: $expected_revision");
  });

  test.each([["STALE_REVISION", "refusal"], ["CREATION_KEY_CONFLICT", "refusal"], ["VIEW_AS_READ_ONLY", "denial"]])(
    "preserves the public %s code",
    (code, kind) => {
      const error = boundedGraphQLTransportError({ response: { errors: [{ message: "Write refused.", extensions: { code, kind } }] } });
      expect(error).toMatchObject({ graphQLErrors: [{ extensions: { code, kind } }] });
    },
  );

  test("fails on an unknown advertised argument before sending a write", async () => {
    const fetch = vi.fn();
    const provider = createAngeeHasuraDataProvider({
      url: "https://example.invalid/graphql",
      auth: (request) => request,
      mutations: { notes: { create: {
        root: "insert_notes_one", inputType: "notes_insert_input",
        arguments: [{ name: "unknown_argument", type: "String" }],
      } } },
      fetch,
    });
    await expect(async () => provider.create({ resource: "notes", variables: {} }))
      .rejects.toThrow('Unknown mutation root argument "unknown_argument"');
    expect(fetch).not.toHaveBeenCalled();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  test("pins the stock provider to Angee's Hasura dialect", () => {
    expect(ANGEE_HASURA_PROVIDER_OPTIONS).toEqual({
      idType: "String",
      namingConvention: "hasura-default",
    });
  });

  test("gives projection-less native list reads a valid identity selection", async () => {
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as { query: string };
      expect(body.query).toMatch(/channels[^{}]*\{\s*id\s*\}/);
      return new Response(JSON.stringify({
        data: { channels: [], channels_aggregate: { aggregate: { count: 0 } } },
      }), { status: 200, headers: { "Content-Type": "application/json" } });
    });
    const provider = createAngeeHasuraDataProvider({
      url: "https://example.invalid/graphql",
      auth: (request) => request,
      fetch,
    });

    await provider.getList({
      resource: "channels",
      filters: [],
      sorters: [],
      pagination: { mode: "server", currentPage: 1, pageSize: 10 },
    });
    expect(fetch).toHaveBeenCalledOnce();
  });

  test.each([undefined, { fields: [] }])("gives native detail and multi-record reads an identity selection: %j", async (meta) => {
    const queries: string[] = [];
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const { query } = JSON.parse(String(init?.body)) as { query: string };
      queries.push(query);
      expect(() => parse(query)).not.toThrow();
      return jsonResponse({ channels: [{ id: "chn_1" }], channels_by_pk: { id: "chn_1" } });
    });
    const provider = createAngeeHasuraDataProvider({ url: "https://example.invalid/graphql", auth: (request) => request, fetch });
    expect((await provider.getOne({ resource: "channels", id: "chn_1", meta })).data).toEqual({ id: "chn_1" });
    expect((await provider.getMany({ resource: "channels", ids: ["chn_1"], meta })).data).toEqual([{ id: "chn_1" }]);
    for (const query of queries) expect(query).toMatch(/channels(?:_by_pk)?[^{}]*\{\s*id\s*\}/);
  });

  test("repairs an explicitly empty list projection", async () => {
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body)) as { query: string };
      expect(body.query).toMatch(/channels[^{}]*\{\s*id\s*\}/);
      return jsonResponse({ channels: [], channels_aggregate: { aggregate: { count: 0 } } });
    });
    const provider = createAngeeHasuraDataProvider({
      url: "https://example.invalid/graphql", auth: (request) => request, fetch,
    });
    await provider.getList({
      resource: "channels", filters: [], sorters: [],
      pagination: { mode: "server", currentPage: 1, pageSize: 10 }, meta: { fields: [] },
    });
  });

  test.each([undefined, [], ["id"]])("keeps native cancellation lazy when normalizing projection %j", async (fields) => {
    const readSignal = vi.fn(() => new AbortController().signal);
    const meta = { fields, get signal() { return readSignal(); } };
    const provider = createAngeeHasuraDataProvider({
      url: "https://example.invalid/graphql", auth: (request) => request,
      fetch: async () => jsonResponse({
        channels: [{ id: "chn_1" }], channels_by_pk: { id: "chn_1" },
        channels_aggregate: { aggregate: { count: 1 } },
      }),
    });
    await provider.getList({ resource: "channels", meta });
    await provider.getOne({ resource: "channels", id: "chn_1", meta });
    await provider.getMany({ resource: "channels", ids: ["chn_1"], meta });
    expect(readSignal).not.toHaveBeenCalled();
    expect(meta.fields).toBe(fields);
  });

  test("preserves explicit projections and authored list documents", async () => {
    const queries: string[] = [];
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      queries.push((JSON.parse(String(init?.body)) as { query: string }).query);
      return jsonResponse({ channels: [], channels_aggregate: { aggregate: { count: 0 } } });
    });
    const provider = createAngeeHasuraDataProvider({
      url: "https://example.invalid/graphql", auth: (request) => request, fetch,
    });
    const request = {
      resource: "channels", filters: [], sorters: [],
      pagination: { mode: "server" as const, currentPage: 1, pageSize: 10 },
    };
    await provider.getList({ ...request, meta: { fields: ["display_name"] } });
    const authored = parse(`query AuthoredChannels { channels { backend_class } channels_aggregate { aggregate { count } } }`);
    await provider.getList({ ...request, meta: { gqlQuery: authored, gqlVariables: {} } });

    expect(queries[0]).toMatch(/channels[^{}]*\{\s*display_name\s*\}/);
    expect(queries[0]).not.toMatch(/channels[^{}]*\{\s*id\s*\}/);
    expect(queries[1]).toContain("query AuthoredChannels");
    expect(queries[1]).toContain("backend_class");
  });

  test("a sorted read without a document sends a list and keeps the priority", async () => {
    const requests: { query: string; variables: Record<string, unknown> }[] = [];
    const provider = createAngeeHasuraDataProvider({
      url: "https://example.invalid/graphql", auth: (request) => request,
      fetch: async (_input, init) => {
        requests.push(JSON.parse(String(init?.body)));
        return jsonResponse({ topics: [{ id: "top_1" }], topics_aggregate: { aggregate: { count: 1 } } });
      },
    });
    /** The request a read of `topics` with these sorters sent. */
    const sent = async (sorters?: { field: string; order: "asc" | "desc" }[], meta: Record<string, unknown> = { fields: ["id"] }) => {
      expect(await provider.getList({ resource: "topics", sorters, meta })).toEqual({ data: [{ id: "top_1" }], total: 1 });
      return requests.at(-1)!;
    };
    // The stock provider merges sorters into one object; the install policy patches it (`patches/refinedev-hasura-7.0.1.patch`).
    const unpatched = "@refinedev/hasura is not patched: install it through packages/scripts/pnpm-policy.cjs";

    // Two sorters in both priorities are two orders, under the provider's own list document.
    const first = await sent([{ field: "sort_order", order: "asc" }, { field: "key", order: "desc" }]);
    expect(first.variables.order_by, unpatched).toEqual([{ sort_order: "asc" }, { key: "desc" }]);
    expect(first.query).toContain("$order_by: [topics_order_by!]");
    expect((await sent([{ field: "key", order: "desc" }, { field: "sort_order", order: "asc" }])).variables.order_by, unpatched)
      .toEqual([{ key: "desc" }, { sort_order: "asc" }]);
    // A dotted sorter nests, and two under one relation both stay.
    expect((await sent([{ field: "owner.name", order: "asc" }, { field: "owner.email", order: "desc" }])).variables.order_by, unpatched)
      .toEqual([{ owner: { name: "asc" } }, { owner: { email: "desc" } }]);
    // One sorter is a list of one.
    expect((await sent([{ field: "position", order: "asc" }])).variables.order_by, unpatched).toEqual([{ position: "asc" }]);
    // No sorters send no order, as before; an empty list of sorters is an empty order (it was `{}`).
    expect(await sent()).not.toHaveProperty("variables.order_by");
    expect((await sent([])).variables.order_by).toEqual([]);
    // A read with its own document: without an order of its own its sorters arrive as a list; its own `order_by` still wins.
    const authored = parse("query Topics($order_by: [topics_order_by!]) { topics(order_by: $order_by) { id } topics_aggregate { aggregate { count } } }");
    const own = await sent([{ field: "key", order: "asc" }, { field: "name", order: "desc" }], { gqlQuery: authored });
    expect([own.query.includes("query Topics"), own.variables.order_by], unpatched).toEqual([true, [{ key: "asc" }, { name: "desc" }]]);
    expect((await sent([{ field: "key", order: "asc" }], { gqlQuery: authored, gqlVariables: { order_by: [{ name: "desc" }] } })).variables.order_by)
      .toEqual([{ name: "desc" }]);
  });

  test("bounds native transport errors while preserving safe validation fields", () => {
    const sentinel = "request-variable-secret";
    const normalized = boundedGraphQLTransportError({
      request: { variables: { token: sentinel } },
      response: {
        status: 400,
        errors: [{
          message: "Fix the highlighted fields.",
          extensions: {
            code: "VALIDATION", kind: "refusal",
            validationErrors: { "config.local_root": ["Required."] },
            formErrors: [],
            debug: sentinel,
          },
        }],
      },
    }) as Error & { response: Record<string, unknown> };

    expect(normalized.message).toBe("Fix the highlighted fields.");
    expect(normalized.response).toEqual({
      status: 400,
      errors: [{
        message: "Fix the highlighted fields.",
        extensions: {
          code: "VALIDATION", kind: "refusal",
          validationErrors: { "config.local_root": ["Required."] },
          formErrors: [],
        },
      }],
    });
    expect(JSON.stringify(normalized)).not.toContain(sentinel);
  });

  test("drops request metadata and unexpected GraphQL messages", () => {
    const sentinel = "unexpected-secret";
    const normalized = boundedGraphQLTransportError({
      request: { query: sentinel },
      response: { status: 502, errors: [{ message: sentinel, extensions: { code: "INTERNAL", kind: "internal" } }] },
    });
    expect(normalized.message).toBe("Request failed.");
    expect(JSON.stringify(normalized)).not.toContain(sentinel);
  });

  test("an admin client keeps every server message and its extensions, still without request metadata", () => {
    const failure = {
      request: { query: "request-secret" },
      response: { status: 200, errors: [{
        message: 'Sync base for workspace "src": fetching source "arp" failed: ssh is not available.',
        extensions: { code: "GIT_FAILED", cause: "ssh_unavailable", hint: "Mount the deploy SSH config." },
      }] },
    };
    const normalized = boundedGraphQLTransportError(failure, "all");
    expect(normalized.message).toBe('Sync base for workspace "src": fetching source "arp" failed: ssh is not available.');
    expect(normalized).toMatchObject({ graphQLErrors: [{ extensions: { code: "GIT_FAILED", cause: "ssh_unavailable" } }] });
    expect(JSON.stringify(normalized)).not.toContain("request-secret");
    // The console default still hides it.
    expect(boundedGraphQLTransportError(failure).message).toBe("Request failed.");
  });

  test("bounds plain network errors", () => {
    expect(boundedGraphQLTransportError(new Error("fetch https://secret.invalid failed")).message)
      .toBe("Request failed.");
  });

  test("normalizes graphql-request failures in the native response middleware", async () => {
    const sentinel = "middleware-request-secret";
    const client = createAngeeGraphQLClient({
      url: "https://example.invalid/graphql",
      auth: (fetch) => fetch,
      fetch: async () => new Response(JSON.stringify({
        errors: [{ message: sentinel, extensions: { code: "INTERNAL", kind: "internal", debug: sentinel } }],
      }), { status: 502, headers: { "Content-Type": "application/json" } }),
    });

    const caught = await client.request("query Secret($token: String!) { value }", { token: sentinel })
      .catch((error: unknown) => error);
    expect(caught).toBeInstanceOf(Error);
    expect((caught as Error).message).toBe("Request failed.");
    expect(JSON.stringify(caught)).not.toContain(sentinel);
  });

  test("derives GraphQL WebSocket endpoints from HTTP endpoints", () => {
    expect(resolveGraphQLWebSocketEndpoint("/graphql/console/", "https://app.test")).toBe(
      "wss://app.test/graphql/console/",
    );
  });

  test("preserves explicit WebSocket endpoints", () => {
    expect(resolveGraphQLWebSocketEndpoint("wss://operator.test/graphql")).toBe(
      "wss://operator.test/graphql",
    );
  });

  test("subscribes to backend-declared change roots as refine live events", async () => {
    vi.useFakeTimers();
    const dispose = vi.fn();
    const subscribe = vi.fn((_payload, sink) => {
      sink.next({
        data: {
          noteChanged: {
            model: "notes.Note",
            id: "note_123",
            action: "update",
            changedFields: ["title"],
            changedValues: { title: "Draft" },
          },
        },
      });
      return dispose;
    });
    const callback = vi.fn();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: "noteChanged" })],
    );

    const subscription = provider.subscribe({
      channel: "resources/notes",
      types: ["*"],
      callback,
      params: { resource: "notes" },
    });
    expect(callback).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(300);
    provider.unsubscribe(subscription);

    expect(subscribe).toHaveBeenCalledWith(
      {
        query: "subscription angee_noteChanged { noteChanged { model id action relatedRecords: related_records { model id } changedFields: changed_fields changedValues: changed_values } }",
      },
      expect.any(Object),
    );
    expect(callback).toHaveBeenCalledWith(
      expect.objectContaining({
        channel: "resources/notes",
        type: "updated",
        payload: {
          id: "note_123",
          ids: ["note_123"],
          model: "notes.Note",
          action: "update",
          changedFields: ["title"],
          changedValues: { title: "Draft" },
        },
        meta: { dataProviderName: "console" },
      }),
    );
    expect(dispose).toHaveBeenCalledTimes(1);
  });

  test("invalidates authored query metadata for live model changes", async () => {
    const { subscribe, sinks } = recordingClient();
    const invalidateQueries = vi.fn();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: "decisionChanged", list: "workflow_decisions", model: "workflows.Decision" })],
      { queryClient: invalidationClient(invalidateQueries) },
    );

    provider.subscribe({
      channel: "resources/workflow_decisions",
      types: ["*"],
      callback: vi.fn(),
      params: { resource: "workflow_decisions" },
    });
    vi.useFakeTimers();
    nthSink(sinks, 0).next({
      data: {
        decisionChanged: {
          model: "workflows.Decision",
          id: "dec_1",
          action: "update",
        },
      },
    });
    expect(invalidateQueries).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(300);

    await vi.waitFor(() => expect(invalidateQueries).toHaveBeenCalledWith({
      predicate: expect.any(Function),
      type: "all",
      refetchType: "active",
    }, { cancelRefetch: false }));
    const predicate = invalidateQueries.mock.calls[0]?.[0]?.predicate as
      | ((query: { meta: unknown }) => boolean)
      | undefined;
    expect(predicate?.({ meta: { angeeModels: ["workflows.Decision"] } })).toBe(true);
    expect(predicate?.({ meta: { angeeModels: ["workflows.StepRun"] } })).toBe(false);
  });

  test("a burst of changes to one row delivers one resource callback after the quiet window", async () => {
    vi.useFakeTimers();
    const live = resourceLiveHarness();
    for (let index = 0; index < 20; index++) {
      live.emit({ id: "note_1", action: "update", changedFields: ["title"], changedValues: { title: `Title ${index}` } });
      await vi.advanceTimersByTimeAsync(10);
    }
    await vi.advanceTimersByTimeAsync(289);
    expect(live.callback).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(live.callback).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      type: "updated",
      payload: expect.objectContaining({ id: "note_1", ids: ["note_1"], changedFields: ["title"], changedValues: { title: "Title 19" } }),
    }));
    live.stop();
  });

  test("a continuous resource change stream delivers by the max wait", async () => {
    vi.useFakeTimers();
    const live = resourceLiveHarness();
    for (let tick = 0; tick < 20; tick++) {
      live.emit({ id: "note_1", action: "update" });
      await vi.advanceTimersByTimeAsync(100);
      expect(live.callback).toHaveBeenCalledTimes(tick === 19 ? 1 : 0);
    }
    for (let tick = 0; tick < 20; tick++) {
      live.emit({ id: "note_1", action: "update" });
      await vi.advanceTimersByTimeAsync(100);
    }
    expect(live.callback).toHaveBeenCalledTimes(2);
    live.stop();
  });

  test("a resource burst preserves every changed id and related record across mixed actions", async () => {
    vi.useFakeTimers();
    const live = resourceLiveHarness();
    live.emit({ id: "note_1", action: "create", changedFields: ["title"], changedValues: { title: "First" },
      relatedRecords: [{ model: "notes.Tag", id: "tag_1" }] });
    live.emit({ id: "note_2", action: "update", changedFields: ["body"], changedValues: { body: "Second" },
      relatedRecords: [{ model: "notes.Tag", id: "tag_2" }, { model: "notes.Tag", id: "tag_1" }] });
    live.emit({ id: "note_1", action: "delete" });
    await vi.advanceTimersByTimeAsync(300);
    expect(live.callback).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      type: "*",
      payload: {
        ids: ["note_1", "note_2"], model: "notes.Note", action: "*",
        changedFields: ["title", "body"], changedValues: {},
        relatedRecords: [{ model: "notes.Tag", id: "tag_1" }, { model: "notes.Tag", id: "tag_2" }],
      },
    }));
    live.stop();
  });

  test.each([0, 1, 2])("a model-wide change at burst position %s stays model-wide", async (position) => {
    vi.useFakeTimers();
    const live = resourceLiveHarness();
    const changes: Record<string, unknown>[] = [
      { id: "note_1", action: "update" }, { id: "note_2", action: "delete" },
    ];
    changes.splice(position, 0, { action: "*" });
    changes.forEach(live.emit);
    await vi.advanceTimersByTimeAsync(300);
    expect(live.callback).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      type: "*",
      payload: { model: "notes.Note", action: "*", changedFields: [], changedValues: {} },
    }));
    live.stop();
  });

  test.each(["unsubscribe", "disable", "error"])("%s drops a buffered resource delivery", async (reason) => {
    vi.useFakeTimers();
    const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const live = resourceLiveHarness();
    live.emit({ id: "note_1", action: "update" });
    if (reason === "unsubscribe") live.stop();
    else if (reason === "disable") live.provider.setEnabled(false);
    else live.sink.error(new Error("closed"));
    await vi.advanceTimersByTimeAsync(2000);
    expect(live.callback).not.toHaveBeenCalled();
    live.stop();
    error.mockRestore();
  });

  test("direct model subscriptions retain individual event values while resource callbacks coalesce", async () => {
    vi.useFakeTimers();
    const live = resourceLiveHarness();
    const callback = vi.fn();
    const direct = live.provider.subscribe({
      channel: "angee/preferences", types: ["updated"], callback, params: { models: ["notes.Note"] },
    });
    for (const id of ["note_1", "note_2"]) live.emit({ id, action: "update", changedValues: { title: id } });
    expect(callback).toHaveBeenCalledTimes(2);
    expect(callback).toHaveBeenNthCalledWith(1, expect.objectContaining({
      payload: expect.objectContaining({ id: "note_1", changedValues: { title: "note_1" } }),
    }));
    expect(live.callback).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(300);
    expect(live.callback).toHaveBeenCalledTimes(1);
    live.provider.unsubscribe(direct);
    live.stop();
  });

  test("unsubscribing one resource callback drops its burst while shared consumers continue", async () => {
    vi.useFakeTimers();
    const live = resourceLiveHarness();
    const callback = vi.fn();
    const second = live.provider.subscribe({
      channel: "resources/notes", types: ["*"], callback, params: { resource: "notes" },
    });
    live.emit({ id: "note_1", action: "update" });
    live.stop();
    await vi.advanceTimersByTimeAsync(300);
    expect(live.callback).not.toHaveBeenCalled();
    expect(callback).toHaveBeenCalledTimes(1);
    live.provider.unsubscribe(second);
  });

  test("a resource reading its MTI ancestor's feed refreshes on that row's changes", async () => {
    vi.useFakeTimers();
    const { subscribe, sinks } = recordingClient();
    const callback = vi.fn();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [
        resource({ changes: "partyChanged", list: "parties", model: "parties.Party" }),
        resource({ changes: "partyChanged", list: "people", model: "parties.Person" }),
      ],
    );

    const subscription = provider.subscribe({
      channel: "resources/people",
      types: ["*"],
      callback,
      params: { resource: "people" },
    });
    nthSink(sinks, 0).next({ data: { partyChanged: { model: "parties.Party", id: "pty_1", action: "update" } } });
    await vi.advanceTimersByTimeAsync(300);
    provider.unsubscribe(subscription);

    expect(subscribe).toHaveBeenCalledTimes(1);
    expect(callback).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      type: "updated",
      payload: expect.objectContaining({ id: "pty_1", model: "parties.Person" }),
    }));
  });

  test("skips resources without change roots", () => {
    const subscribe = vi.fn();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: null })],
    );

    const subscription = provider.subscribe({
      channel: "resources/notes",
      types: ["*"],
      callback: vi.fn(),
      params: { resource: "notes" },
    });
    provider.unsubscribe(subscription);

    expect(subscribe).not.toHaveBeenCalled();
  });

  test("revalidates retained authored data on socket reconnect and removes its listener with the last consumer", async () => {
    const client = new QueryClient();
    let rows = ["survivor", "revoked"];
    const queryFn = vi.fn(async () => rows);
    const noteQuery = {
      queryKey: ["message-feed", "current"],
      queryFn,
      meta: { angeeModels: ["notes.Note"] },
      staleTime: Infinity,
    };
    const unrelated = {
      queryKey: ["unrelated"],
      queryFn: vi.fn(async () => ["tag"]),
      meta: { angeeModels: ["notes.Tag"] },
      staleTime: Infinity,
    };
    await client.query(noteQuery);
    await client.query(unrelated);
    await client.query({ ...noteQuery, queryKey: ["message-feed", "inactive"] });
    const observer = new QueryObserver(client, noteQuery);
    const unsubscribeObserver = observer.subscribe(() => undefined);
    const socket = connectingClient();
    const provider = createAngeeChangeLiveProvider(
      socket.client,
      [resource({ changes: "noteChanged" }), resource({ changes: "tagChanged", list: "tags", model: "notes.Tag" })],
      { queryClient: client },
    );
    const subscription = () => provider.subscribe({
      channel: "angee/authored/notes.Note", types: ["*"], callback: vi.fn(),
      params: { models: ["notes.Note"] },
    });
    const first = subscription();
    const second = subscription();
    try {
      expect(socket.client.on).toHaveBeenCalledTimes(1);
      socket.connect(false);
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(queryFn).toHaveBeenCalledTimes(2);
      rows = ["survivor"];
      socket.connect(true);
      await vi.waitFor(() => expect(observer.getCurrentResult().data).toEqual(["survivor"]));
      expect(queryFn).toHaveBeenCalledTimes(3);
      expect(client.getQueryState(["message-feed", "inactive"])?.isInvalidated).toBe(true);
      expect(unrelated.queryFn).toHaveBeenCalledTimes(1);
      expect(client.getQueryState(unrelated.queryKey)?.isInvalidated).toBe(false);
      provider.unsubscribe(first);
      provider.unsubscribe(second);
      expect(socket.connect(false)).toBe(0);
      const next = subscription();
      expect(socket.client.on).toHaveBeenCalledTimes(2);
      rows = ["latest"];
      socket.connect(false);
      await vi.waitFor(() => expect(observer.getCurrentResult().data).toEqual(["latest"]));
      expect(queryFn).toHaveBeenCalledTimes(4);
      provider.unsubscribe(next);
      expect(socket.connect(false)).toBe(0);
    } finally {
      provider.unsubscribe(first);
      provider.unsubscribe(second);
      unsubscribeObserver();
      client.clear();
    }
  });

  test("keeps first loads running across first and idle-reopened connections", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let resolveNote!: (rows: string[]) => void;
    let resolveTag!: (rows: string[]) => void;
    const noteRequest = new Promise<string[]>((resolve) => { resolveNote = resolve; });
    const tagRequest = new Promise<string[]>((resolve) => { resolveTag = resolve; });
    const noteQuery = vi.fn(({ signal }: { signal: AbortSignal }) => {
      expect(signal.aborted).toBe(false);
      return noteRequest;
    });
    const tagQuery = vi.fn(({ signal }: { signal: AbortSignal }) => {
      expect(signal.aborted).toBe(false);
      return tagRequest;
    });
    const notes = new QueryObserver(client, {
      queryKey: ["notes"], queryFn: noteQuery, meta: { angeeModels: ["notes.Note"] },
    });
    const tags = new QueryObserver(client, {
      queryKey: ["tags"], queryFn: tagQuery, meta: { angeeModels: ["notes.Tag"] },
    });
    const stopNotes = notes.subscribe(() => undefined);
    const cancelQueries = vi.spyOn(client, "cancelQueries");
    const socket = connectingClient();
    const provider = createAngeeChangeLiveProvider(
      socket.client,
      [resource({ changes: "noteChanged" }), resource({ changes: "tagChanged", list: "tags", model: "notes.Tag" })],
      { queryClient: client },
    );
    const first = provider.subscribe({
      channel: "notes", types: ["*"], callback: vi.fn(), params: { resource: "notes" },
    });
    try {
      socket.connect(false);
      socket.connect(true);
      expect(noteQuery).toHaveBeenCalledOnce();
      expect(cancelQueries).not.toHaveBeenCalled();
      provider.unsubscribe(first);
      const stopTags = tags.subscribe(() => undefined);
      const second = provider.subscribe({
        channel: "tags", types: ["*"], callback: vi.fn(), params: { resource: "tags" },
      });
      try {
        // graphql-ws reports an idle-close reopening as a non-retry connection.
        resolveTag(["tag"]);
        await vi.waitFor(() => expect(tags.getCurrentResult().data).toEqual(["tag"]));
        socket.connect(false);
        expect(tagQuery).toHaveBeenCalledOnce();
        expect(cancelQueries).not.toHaveBeenCalled();
        resolveNote(["note"]);
        await vi.waitFor(() => expect(notes.getCurrentResult().data).toEqual(["note"]));
      } finally {
        provider.unsubscribe(second);
        stopTags();
      }
    } finally {
      resolveNote([]);
      resolveTag([]);
      provider.unsubscribe(first);
      stopNotes();
      client.clear();
    }
  });

  test.each(["first", "idle"])("keeps a cached query's mount refetch across a %s socket connection", async (connection) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const queryKey = ["notes", "revisited"];
    client.setQueryData(queryKey, ["cached"], { updatedAt: Date.now() - 31_000 });
    let finish!: (rows: string[]) => void;
    const request = new Promise<string[]>((resolve) => { finish = resolve; });
    let signal!: AbortSignal;
    const queryFn = vi.fn(({ signal: requestSignal }: { signal: AbortSignal }) => {
      signal = requestSignal;
      return request;
    });
    const observer = new QueryObserver(client, {
      queryKey, queryFn, staleTime: 30_000, meta: { angeeModels: ["notes.Note"] },
    });
    const socket = connectingClient();
    const provider = createAngeeChangeLiveProvider(
      socket.client,
      [resource({ changes: "noteChanged" })],
      { queryClient: client },
    );
    const subscription = () => provider.subscribe({
      channel: "notes", types: ["*"], callback: vi.fn(), params: { resource: "notes" },
    });
    if (connection === "idle") {
      const first = subscription();
      socket.connect(false);
      provider.unsubscribe(first);
    }
    const stopObserver = observer.subscribe(() => undefined);
    const second = subscription();
    try {
      expect(queryFn).toHaveBeenCalledOnce();
      socket.connect(false);
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(queryFn).toHaveBeenCalledOnce();
      expect(signal.aborted).toBe(false);
      finish(["fresh"]);
      await vi.waitFor(() => expect(observer.getCurrentResult().data).toEqual(["fresh"]));
    } finally {
      finish([]);
      provider.unsubscribe(second);
      stopObserver();
      client.clear();
    }
  });

  test("restarts a data-holding refetch on a genuine socket retry", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const queryKey = ["notes", "retry"];
    client.setQueryData(queryKey, ["cached"]);
    const attempts: { signal: AbortSignal; resolve: (rows: string[]) => void }[] = [];
    const queryFn = vi.fn(({ signal }: { signal: AbortSignal }) => new Promise<string[]>((resolve) => {
      attempts.push({ signal, resolve });
    }));
    const observer = new QueryObserver(client, {
      queryKey, queryFn, staleTime: Infinity, meta: { angeeModels: ["notes.Note"] },
    });
    const stopObserver = observer.subscribe(() => undefined);
    const socket = connectingClient();
    const provider = createAngeeChangeLiveProvider(
      socket.client,
      [resource({ changes: "noteChanged" })],
      { queryClient: client },
    );
    const subscription = provider.subscribe({
      channel: "notes", types: ["*"], callback: vi.fn(), params: { resource: "notes" },
    });
    try {
      socket.connect(false);
      void client.refetchQueries({ queryKey, exact: true });
      expect(queryFn).toHaveBeenCalledOnce();
      socket.connect(true);
      await vi.waitFor(() => expect(queryFn).toHaveBeenCalledTimes(2));
      expect(attempts[0]?.signal.aborted).toBe(true);
      attempts[0]?.resolve(["obsolete"]);
      expect(observer.getCurrentResult().data).toEqual(["cached"]);
      attempts[1]?.resolve(["fresh"]);
      await vi.waitFor(() => expect(observer.getCurrentResult().data).toEqual(["fresh"]));
    } finally {
      attempts.forEach((attempt) => attempt.resolve([]));
      provider.unsubscribe(subscription);
      stopObserver();
      client.clear();
    }
  });

  test("catches up reads loaded while subscriptions were disabled", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let rows = ["before-enable"];
    const queryFn = vi.fn(async () => rows);
    const observer = new QueryObserver(client, {
      queryKey: ["notes"], queryFn, staleTime: Infinity, meta: { angeeModels: ["notes.Note"] },
    });
    const socket = connectingClient();
    const provider = createAngeeChangeLiveProvider(
      socket.client,
      [resource({ changes: "noteChanged" })],
      { queryClient: client },
    );
    const subscription = () => provider.subscribe({
      channel: "notes", types: ["*"], callback: vi.fn(), params: { resource: "notes" },
    });
    const first = subscription();
    socket.connect(false);
    provider.unsubscribe(first);
    provider.setEnabled(false);
    const second = subscription();
    const stopObserver = observer.subscribe(() => undefined);
    try {
      await vi.waitFor(() => expect(observer.getCurrentResult().data).toEqual(["before-enable"]));
      rows = ["after-enable"];
      provider.setEnabled(true);
      socket.connect(false);
      await vi.waitFor(() => expect(observer.getCurrentResult().data).toEqual(["after-enable"]));
      expect(queryFn).toHaveBeenCalledTimes(2);
    } finally {
      provider.unsubscribe(second);
      stopObserver();
      client.clear();
    }
  });

  test("clears an unused enable catch-up before a later first connection", async () => {
    const client = new QueryClient();
    const queryFn = vi.fn(async () => ["cached"]);
    const query = {
      queryKey: ["notes", "enable"], queryFn, staleTime: Infinity,
      meta: { angeeModels: ["notes.Note"] },
    };
    await client.query(query);
    const observer = new QueryObserver(client, query);
    const stopObserver = observer.subscribe(() => undefined);
    const socket = connectingClient();
    const provider = createAngeeChangeLiveProvider(
      socket.client, [resource({ changes: "noteChanged" })], { queryClient: client },
    );
    const subscribe = () => provider.subscribe({
      channel: "notes", types: ["*"], callback: vi.fn(), params: { resource: "notes" },
    });
    provider.setEnabled(false);
    const first = subscribe();
    provider.setEnabled(true);
    provider.unsubscribe(first);
    const second = subscribe();
    try {
      socket.connect(false);
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(queryFn).toHaveBeenCalledOnce();
    } finally {
      provider.unsubscribe(second);
      stopObserver();
      client.clear();
    }
  });

  test("shares one upstream subscription across consumers for the same resource", async () => {
    vi.useFakeTimers();
    const { subscribe, sinks } = recordingClient();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: "noteChanged" })],
    );
    const first = vi.fn();
    const second = vi.fn();

    const subA = provider.subscribe({
      channel: "resources/notes",
      types: ["*"],
      callback: first,
      params: { resource: "notes" },
    });
    const subB = provider.subscribe({
      channel: "resources/notes",
      types: ["*"],
      callback: second,
      params: { resource: "notes" },
    });

    expect(subscribe).toHaveBeenCalledTimes(1);

    nthSink(sinks, 0).next({
      data: { noteChanged: { model: "notes.Note", id: "note_1", action: "update" } },
    });
    expect(first).not.toHaveBeenCalled();
    expect(second).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(300);
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);

    provider.unsubscribe(subA);
    expect(nthSink(sinks, 0).dispose).not.toHaveBeenCalled();

    provider.unsubscribe(subB);
    expect(nthSink(sinks, 0).dispose).toHaveBeenCalledTimes(1);
  });

  test("reopens the upstream subscription after the last consumer leaves", () => {
    const { subscribe } = recordingClient();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: "noteChanged" })],
    );

    provider.unsubscribe(
      provider.subscribe({
        channel: "resources/notes",
        types: ["*"],
        callback: vi.fn(),
        params: { resource: "notes" },
      }),
    );
    expect(subscribe).toHaveBeenCalledTimes(1);

    provider.subscribe({
      channel: "resources/notes",
      types: ["*"],
      callback: vi.fn(),
      params: { resource: "notes" },
    });
    expect(subscribe).toHaveBeenCalledTimes(2);
  });

  test("pauses existing and newly mounted consumers, drops late events, then reopens once", async () => {
    vi.useFakeTimers();
    const { subscribe, sinks } = recordingClient();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: "noteChanged" })],
    );
    const callback = vi.fn();
    const params = { channel: "resources/notes", types: ["*"], callback, params: { resource: "notes" } };
    const first = provider.subscribe(params);
    provider.setEnabled(false);
    const second = provider.subscribe(params);
    expect(nthSink(sinks, 0).dispose).toHaveBeenCalledTimes(1);
    expect(subscribe).toHaveBeenCalledTimes(1);
    const event = { data: { noteChanged: { model: "notes.Note", id: "note_1", action: "update" } } };
    nthSink(sinks, 0).next(event);
    expect(callback).not.toHaveBeenCalled();
    provider.setEnabled(true);
    expect(subscribe).toHaveBeenCalledTimes(2);
    nthSink(sinks, 0).next(event);
    expect(callback).not.toHaveBeenCalled();
    nthSink(sinks, 1).next(event);
    await vi.advanceTimersByTimeAsync(300);
    expect(callback).toHaveBeenCalledTimes(2);
    provider.unsubscribe(first);
    provider.unsubscribe(second);
    expect(nthSink(sinks, 1).dispose).toHaveBeenCalledTimes(1);
  });

  test("logs and drops errored subscriptions so the next subscriber reconnects", () => {
    const { subscribe, sinks } = recordingClient();
    const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: "noteChanged" })],
    );

    const subA = provider.subscribe({
      channel: "resources/notes",
      types: ["*"],
      callback: vi.fn(),
      params: { resource: "notes" },
    });
    nthSink(sinks, 0).error(new Error("subscription rejected"));
    provider.unsubscribe(subA);

    provider.subscribe({
      channel: "resources/notes",
      types: ["*"],
      callback: vi.fn(),
      params: { resource: "notes" },
    });

    expect(subscribe).toHaveBeenCalledTimes(2);
    expect(nthSink(sinks, 0).dispose).toHaveBeenCalledTimes(1);
    expect(error).toHaveBeenCalledWith(
      "Angee live subscription failed; the next subscriber will reconnect.",
      expect.objectContaining({ model: "notes.Note", subscription: "noteChanged" }),
      expect.any(Error),
    );
  });

  test("subscribes each authored-query model to its own changes root", () => {
    const { subscribe, sinks } = recordingClient();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [
        resource({ changes: "noteChanged" }),
        resource({ changes: "tagChanged", list: "tags", model: "notes.Tag" }),
      ],
    );

    const subscription = provider.subscribe({
      channel: "angee/authored/notes.Note,notes.Tag",
      types: ["*"],
      callback: vi.fn(),
      params: { models: ["notes.Note", "notes.Tag"] },
    });

    expect(subscribe).toHaveBeenCalledTimes(2);
    expect(subscribe).toHaveBeenCalledWith(
      {
        query:
          "subscription angee_noteChanged { noteChanged { model id action relatedRecords: related_records { model id } changedFields: changed_fields changedValues: changed_values } }",
      },
      expect.any(Object),
    );

    provider.unsubscribe(subscription);
    expect(nthSink(sinks, 0).dispose).toHaveBeenCalledTimes(1);
    expect(nthSink(sinks, 1).dispose).toHaveBeenCalledTimes(1);
  });

  test("joins the shared fan-out — a resource hook and an authored query share one upstream", () => {
    const { subscribe, sinks } = recordingClient();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: "noteChanged" })],
    );

    const resourceSub = provider.subscribe({
      channel: "resources/notes",
      types: ["*"],
      callback: vi.fn(),
      params: { resource: "notes" },
    });
    const authoredSub = provider.subscribe({
      channel: "angee/authored/notes.Note",
      types: ["*"],
      callback: vi.fn(),
      params: { models: ["notes.Note"] },
    });

    // Two consumers (a resource hook and an authored query), one upstream socket.
    expect(subscribe).toHaveBeenCalledTimes(1);

    provider.unsubscribe(resourceSub);
    expect(nthSink(sinks, 0).dispose).not.toHaveBeenCalled();
    provider.unsubscribe(authoredSub);
    expect(nthSink(sinks, 0).dispose).toHaveBeenCalledTimes(1);
  });

  test("invalidates authored reads when a change arrives on a model subscription", async () => {
    const { subscribe, sinks } = recordingClient();
    const invalidateQueries = vi.fn();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: "noteChanged" })],
      { queryClient: invalidationClient(invalidateQueries) },
    );

    provider.subscribe({
      channel: "angee/authored/notes.Note",
      types: ["*"],
      callback: vi.fn(),
      params: { models: ["notes.Note"] },
    });
    vi.useFakeTimers();
    nthSink(sinks, 0).next({
      data: { noteChanged: { model: "notes.Note", id: "note_1", action: "update" } },
    });
    await vi.advanceTimersByTimeAsync(300);

    await vi.waitFor(() => expect(invalidateQueries).toHaveBeenCalledWith({
      predicate: expect.any(Function),
      type: "all",
      refetchType: "active",
    }, { cancelRefetch: false }));
    const predicate = invalidateQueries.mock.calls[0]?.[0]?.predicate as
      | ((query: { meta: unknown }) => boolean)
      | undefined;
    expect(predicate?.({ meta: { angeeModels: ["notes.Note"] } })).toBe(true);
    expect(predicate?.({ meta: { angeeModels: ["notes.Tag"] } })).toBe(false);
  });

  test("one upstream change invalidates once however many consumers share it", async () => {
    const { subscribe, sinks } = recordingClient();
    const invalidateQueries = vi.fn();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: "noteChanged", list: "notes", model: "notes.Note" })],
      { queryClient: invalidationClient(invalidateQueries) },
    );
    const callbacks = [vi.fn(), vi.fn(), vi.fn()];
    provider.subscribe({ channel: "resources/notes", types: ["*"], callback: callbacks[0]!, params: { resource: "notes" } });
    provider.subscribe({ channel: "angee/authored/notes.Note", types: ["*"], callback: callbacks[1]!, params: { models: ["notes.Note"] } });
    provider.subscribe({ channel: "angee/authored/notes.Note", types: ["*"], callback: callbacks[2]!, params: { models: ["notes.Note"] } });
    expect(subscribe).toHaveBeenCalledTimes(1);

    vi.useFakeTimers();
    nthSink(sinks, 0).next({
      data: { noteChanged: { model: "notes.Note", id: "note_1", action: "update" } },
    });
    await vi.advanceTimersByTimeAsync(300);

    expect(invalidateQueries).toHaveBeenCalledTimes(1);
    const predicate = invalidateQueries.mock.calls[0]?.[0]?.predicate as (query: { meta: unknown }) => boolean;
    expect(predicate({ meta: { angeeModels: ["notes.Note"] } })).toBe(true);
    for (const callback of callbacks) expect(callback).toHaveBeenCalledTimes(1);
  });

  test("ignores authored models with no change root", () => {
    const subscribe = vi.fn();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [resource({ changes: null })],
    );

    const subscription = provider.subscribe({
      channel: "angee/authored/notes.Note",
      types: ["*"],
      callback: vi.fn(),
      params: { models: ["notes.Note", "unknown.Model"] },
    });
    provider.unsubscribe(subscription);

    expect(subscribe).not.toHaveBeenCalled();
  });

  test("keeps a separate upstream subscription per change root", () => {
    const { subscribe, sinks } = recordingClient();
    const provider = createAngeeChangeLiveProvider(
      { subscribe, on: vi.fn(() => () => undefined) } as never,
      [
        resource({ changes: "noteChanged" }),
        resource({ changes: "tagChanged", list: "tags", model: "notes.Tag" }),
      ],
    );

    const subNotes = provider.subscribe({
      channel: "resources/notes",
      types: ["*"],
      callback: vi.fn(),
      params: { resource: "notes" },
    });
    const subTags = provider.subscribe({
      channel: "resources/tags",
      types: ["*"],
      callback: vi.fn(),
      params: { resource: "tags" },
    });

    expect(subscribe).toHaveBeenCalledTimes(2);

    provider.unsubscribe(subNotes);
    expect(nthSink(sinks, 0).dispose).toHaveBeenCalledTimes(1);
    expect(nthSink(sinks, 1).dispose).not.toHaveBeenCalled();

    provider.unsubscribe(subTags);
    expect(nthSink(sinks, 1).dispose).toHaveBeenCalledTimes(1);
  });
});

interface RecordedSink {
  next: (result: { data: unknown }) => void;
  error: (error: unknown) => void;
  dispose: ReturnType<typeof vi.fn>;
}

function resourceLiveHarness() {
  const { subscribe, sinks } = recordingClient();
  const provider = createAngeeChangeLiveProvider(
    { subscribe, on: vi.fn(() => () => undefined) } as never,
    [resource({ changes: "noteChanged" })],
  );
  const callback = vi.fn();
  const subscription = provider.subscribe({
    channel: "resources/notes", types: ["*"], callback, params: { resource: "notes" },
  });
  const sink = nthSink(sinks, 0);
  return {
    provider, callback, sink,
    emit: (change: Record<string, unknown>) => sink.next({ data: { noteChanged: { model: "notes.Note", ...change } } }),
    stop: () => provider.unsubscribe(subscription),
  };
}

function recordingClient(): {
  subscribe: ReturnType<typeof vi.fn>;
  sinks: RecordedSink[];
} {
  const sinks: RecordedSink[] = [];
  const subscribe = vi.fn((_payload, sink) => {
    const dispose = vi.fn();
    sinks.push({ next: sink.next, error: sink.error, dispose });
    return dispose;
  });
  return { subscribe, sinks };
}

function connectingClient(): {
  client: Pick<GraphQLWsClient, "subscribe" | "on">;
  connect: (wasRetry: boolean) => number;
} {
  const listeners = new Set<(socket: unknown, payload: unknown, wasRetry: boolean) => void>();
  const on: GraphQLWsClient["on"] = (event, listener) => {
    if (event !== "connected") throw new Error(`Unexpected socket event: ${event}`);
    const connected = listener as (socket: unknown, payload: unknown, wasRetry: boolean) => void;
    listeners.add(connected);
    return () => { listeners.delete(connected); };
  };
  return {
    client: { subscribe: () => () => undefined, on: vi.fn(on) },
    connect(wasRetry) {
      listeners.forEach((connected) => connected(null, undefined, wasRetry));
      return listeners.size;
    },
  };
}

function nthSink(sinks: readonly RecordedSink[], index: number): RecordedSink {
  const sink = sinks[index];
  if (!sink) throw new Error(`No upstream subscription at index ${index}`);
  return sink;
}

function resource({
  changes,
  list = "notes",
  model = "notes.Note",
}: {
  changes: string | null;
  list?: string;
  model?: string;
}): AngeeLiveResource {
  return {
    schemaName: "console",
    modelLabel: model,
    roots: {
      list,
      changes,
    },
  };
}


test("stale revision transport retains only a valid current revision for explicit overwrite", () => {
  expect(publicGraphQLError({ message: "Stale", extensions: { code: "STALE_REVISION", kind: "refusal", current_revision: 0, secret: "private" } }))
    .toEqual({ message: "Stale", extensions: { code: "STALE_REVISION", kind: "refusal", current_revision: 0 } });
  expect(publicGraphQLError({ message: "Stale", extensions: { code: "STALE_REVISION", kind: "refusal", current_revision: "unsafe" } })?.extensions)
    .toEqual({ code: "STALE_REVISION", kind: "refusal" });
});

describe("retryableQueryError", () => {
  const answer = (code: string, kind?: string) => ({
    message: "The requested record was not found.", extensions: { code, kind },
  });

  test.each([
    ["VALIDATION", "refusal"], ["BAD_USER_INPUT", "refusal"], ["STALE_REVISION", "refusal"],
    ["PERMISSION_DENIED", "denial"], ["UNAUTHENTICATED", "denial"],
  ])(
    "a %s answer is not retried, from graphql-request or urql",
    (code, kind) => {
      expect(retryableQueryError({ response: { status: 200, errors: [answer(code, kind)] } })).toBe(false);
      expect(retryableQueryError({ graphQLErrors: [answer(code, kind)] })).toBe(false);
    },
  );

  test("transport failures, masked server errors and errors without a public kind are retried", () => {
    expect(retryableQueryError(new TypeError("Failed to fetch"))).toBe(true);
    expect(retryableQueryError({ response: { status: 502, errors: [] } })).toBe(true);
    expect(retryableQueryError({ graphQLErrors: [answer("INTERNAL_SERVER_ERROR")] })).toBe(true);
    expect(retryableQueryError({ response: { status: 200, errors: [answer("INTERNAL", "internal")] } })).toBe(true);
    expect(retryableQueryError({ graphQLErrors: [answer("VALIDATION")] })).toBe(true);
  });
});

describe("hasGraphQLAnswer", () => {
  const internal = { message: "boom", extensions: { code: "INTERNAL", kind: "internal" } };

  test("a response holding a GraphQL errors list is the server's answer, public or masked", () => {
    expect(hasGraphQLAnswer(boundedGraphQLTransportError({
      response: { status: 200, errors: [{ message: "Not allowed.", extensions: { code: "PERMISSION_DENIED", kind: "denial" } }] },
    }))).toBe(true);
    const masked = boundedGraphQLTransportError({ request: {}, response: { status: 200, errors: [internal] } });
    expect(masked.message).toBe("Request failed.");
    expect(hasGraphQLAnswer(masked)).toBe(true);
    expect(hasGraphQLAnswer({ graphQLErrors: [internal] })).toBe(true);
  });

  test("a network failure, a cancelled request and a gateway's own page carry no answer", () => {
    expect(hasGraphQLAnswer(boundedGraphQLTransportError(new TypeError("Failed to fetch")))).toBe(false);
    expect(hasGraphQLAnswer(boundedGraphQLTransportError(new DOMException("aborted", "AbortError")))).toBe(false);
    const gateway = boundedGraphQLTransportError({ request: {}, response: { status: 504, error: "<html>Gateway Timeout</html>" } });
    expect(gateway).toMatchObject({ response: { status: 504 }, graphQLErrors: [] });
    expect(hasGraphQLAnswer(gateway)).toBe(false);
    expect(hasGraphQLAnswer({ graphQLErrors: [] })).toBe(false);
    expect(hasGraphQLAnswer(new Error("Offline"))).toBe(false);
  });
});

test("the shared GraphQL transport resolves its configured endpoint on each request", async () => {
  let endpoint = "https://daemon.example.test/ops/graphql";
  const urls: string[] = [];
  const client = createAngeeGraphQLClient({
    url: () => endpoint,
    auth: (fetch) => fetch,
    fetch: async (input) => { urls.push(String(input)); return jsonResponse({ ping: true }); },
  });
  await client.request("query { ping }");
  endpoint = "https://replacement.example.test/graphql";
  await client.request("query { ping }");
  expect(urls).toEqual(["https://daemon.example.test/ops/graphql", "https://replacement.example.test/graphql"]);
});

test("a dedicated timeline stream coalesces only its rail reads, leaving inbox model reads alone", async () => {
  vi.useFakeTimers();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const names = ["NexusInboxNavigator", "NexusInboxMessage", "NexusInboxRelatedTarget", "NexusInboxConnections", "timeline", "other-timeline"];
  const reads = names.map(() => vi.fn(async () => ({})));
  const keys = names.map(name => [name]);
  const observers = keys.map((queryKey, index) => new QueryObserver(client, {
    queryKey, queryFn: reads[index]!, meta: { angeeModels: ["integrate.Integration"] },
  }));
  const stops = observers.map(observer => observer.subscribe(() => undefined));
  await vi.advanceTimersByTimeAsync(0);
  let emit: (result: { data: { timelineChanged: boolean } }) => void = () => undefined;
  const dispose = vi.fn();
  const subscribe = vi.fn((_request, sink) => { emit = sink.next; return dispose; });
  const provider = createAngeeChangeLiveProvider({ subscribe, on: vi.fn(() => () => undefined) } as never, [], { queryClient: client });
  const request = {
    channel: "timeline", types: ["*"], callback: vi.fn(), params: { queryKey: keys[4] },
    meta: { gqlSubscription: "subscription($model: String!, $id: ID!) { timelineChanged(model: $model, id: $id) }",
      gqlVariables: { model: "integrate.Integration", id: "integration-1" } },
  };
  const header = provider.subscribe(request);
  const rail = provider.subscribe(request);
  try {
    expect(subscribe).toHaveBeenCalledTimes(1);
    expect(subscribe.mock.calls[0]?.[0]).toEqual({ query: request.meta.gqlSubscription, variables: request.meta.gqlVariables });
    for (let index = 0; index < 10; index++) emit({ data: { timelineChanged: true } });
    await vi.advanceTimersByTimeAsync(299);
    expect(reads.map(read => read.mock.calls.length)).toEqual([1, 1, 1, 1, 1, 1]);
    await vi.advanceTimersByTimeAsync(1);
    expect(reads.map(read => read.mock.calls.length)).toEqual([1, 1, 1, 1, 2, 1]);
    for (let elapsed = 0; elapsed < 2000; elapsed += 100) {
      emit({ data: { timelineChanged: true } });
      await vi.advanceTimersByTimeAsync(100);
    }
    expect(reads.map(read => read.mock.calls.length)).toEqual([1, 1, 1, 1, 3, 1]);
    provider.setEnabled(false);
    emit({ data: { timelineChanged: true } });
    await vi.advanceTimersByTimeAsync(300);
    expect(reads[4]).toHaveBeenCalledTimes(3);
    provider.setEnabled(true);
    expect(subscribe).toHaveBeenCalledTimes(2);
    provider.unsubscribe(header);
    emit({ data: { timelineChanged: true } });
    await vi.advanceTimersByTimeAsync(300);
    expect(reads[4]).toHaveBeenCalledTimes(4);
    provider.unsubscribe(rail);
    expect(dispose).toHaveBeenCalledTimes(2);
    emit({ data: { timelineChanged: true } });
    await vi.advanceTimersByTimeAsync(300);
    expect(reads[4]).toHaveBeenCalledTimes(4);
  } finally {
    provider.unsubscribe(header); provider.unsubscribe(rail);
    stops.forEach(stop => stop()); client.clear();
  }
});

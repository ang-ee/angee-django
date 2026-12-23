import { useCallback, useMemo, useRef } from "react";
import {
  useCustomMutation,
  useDataProvider,
  useInvalidate,
  useSubscription,
  type BaseRecord,
  type HttpError,
  type UseCustomMutationProps,
} from "@refinedev/core";
import {
  useQuery,
  useQueries,
  useQueryClient,
  type UseQueryResult,
  type Query,
} from "@tanstack/react-query";

import {
  invalidateAuthoredQueries,
} from "../query-invalidation";
import {
  useStableArray,
  useStableValue,
} from "../stable-deps";
import type {
  DocumentData,
  DocumentVariables,
  TypedDocumentNode,
} from "../typed-document";
import { useActiveDataProviderName } from "./data-provider-context";
import { authoredOperationData, mutationMeta } from "./wire";
import { authoredQueryKey, authoredQueryOptions, useAuthoredErrorPolicy } from "./authored-query-options";
import { labelBatchResults, projectQueryBatch, type QueryBatchEntry } from "./query-batch";
export { authoredQueryKey, authoredQueryOptions } from "./authored-query-options";
export { authoredOperationData } from "./wire";

/** Any authored (non-CRUD) GraphQL operation: a generated `TypedDocumentNode`. */
export type AuthoredDocument = TypedDocumentNode<
  unknown,
  never
>;
/**
 * The variables an authored document takes, or `Record<string, never>` when it
 * takes none — the parameter type the authored hooks require and the type a
 * caller composing them (e.g. a source that maps its own input to a document's
 * variables) declares, so the variables stay pinned to the document.
 */
export type AuthoredVariables<TDocument extends AuthoredDocument> =
  DocumentVariables<TDocument> extends Record<string, unknown>
    ? DocumentVariables<TDocument>
    : Record<string, never>;
type InvalidateParams = Parameters<ReturnType<typeof useInvalidate>>[0];

export interface AuthoredOperationOptions {
  /** Refine data provider name; defaults to the active Angee layout schema. */
  dataProviderName?: string;
}

export interface AuthoredQueryOptions extends AuthoredOperationOptions {
  enabled?: boolean;
  /**
   * `false` turns off refine's generic error notification, for a read whose
   * surface renders the failure itself (an error banner in place of the record).
   * The auth policy still runs and the query still reports its error.
   */
  errorNotification?: false;
  /** Retain the last result while a new variable set loads, using native Query placeholders. */
  keepPreviousData?: boolean;
  /** Rows whose live changes invalidate this read; omit an id to match any row of that model. */
  records?: readonly { model: string; id?: string }[];
  /** Models whose changes match only through their event's related records. */
  relatedModels?: readonly string[];
  /** Native TanStack Query polling policy for durable external operations. */
  refetchInterval?: number | false | ((query: Pick<Query<unknown, Error>, "state">) => number | false | undefined);
  /** Request a new observation on open even during the app's fresh window. */
  refetchOnMount?: boolean | "always";
  /**
   * Exact canonical model labels this bespoke read depends on; local writes and
   * live changes refetch it. This metadata-free package does no alias resolution:
   * a rendered caller accepts friendly spellings only by canonicalizing at its
   * `@angee/metadata` edge before calling this hook.
   */
  models?: readonly string[];
}

/** One authored read in a dynamic batch, addressed by a caller-stable key. */
export interface AuthoredQueryBatchScope<TDocument extends AuthoredDocument>
  extends Pick<AuthoredQueryOptions, "models" | "records" | "relatedModels"> {
  /** Result label only; document/provider/variables own query identity. */
  key: string;
  document: TDocument;
  variables?: AuthoredVariables<TDocument>;
}

export function useAuthoredQuery<TDocument extends AuthoredDocument>(
  document: TDocument,
  variables?: AuthoredVariables<TDocument>,
  options: AuthoredQueryOptions = {},
): UseQueryResult<DocumentData<TDocument>, Error> {
  const activeProvider = useActiveDataProviderName();
  const provider = options.dataProviderName ?? activeProvider ?? "default";
  const dataProvider = useDataProvider();
  const client = useQueryClient();
  const models = useStableArray(options.models ?? []);
  const records = useStableValue(options.records, []);
  const relatedModels = useStableArray(options.relatedModels ?? []);
  const configured = authoredQueryOptions(
    client, dataProvider, provider, document, variables, models, records, relatedModels, options.keepPreviousData,
  );
  const result = useQuery({
    ...configured,
    enabled: options.enabled ?? true,
    refetchInterval: options.refetchInterval,
    ...(options.refetchOnMount !== undefined && { refetchOnMount: options.refetchOnMount }),
  });
  useAuthoredLiveInterest(options.enabled ?? true, models);
  useAuthoredErrorPolicy([configured.queryKey], { notify: options.errorNotification !== false });
  return result;
}

/**
 * Native query results addressed by a domain label; labels never key the cache.
 * Each entry holds what callers read of its result ({@link QueryBatchEntry}). The
 * Map, and each entry in it, keeps its identity until one of those or a label's
 * request changes; a change replaces only the entries it touched.
 */
export function useAuthoredQueryBatch<TDocument extends AuthoredDocument>(
  scopes: readonly AuthoredQueryBatchScope<TDocument>[],
  options: AuthoredOperationOptions & Pick<AuthoredQueryOptions, "enabled" | "errorNotification" | "refetchInterval"> = {},
): ReadonlyMap<string, QueryBatchEntry<DocumentData<TDocument>>> {
  const activeProvider = useActiveDataProviderName();
  const provider = options.dataProviderName ?? activeProvider ?? "default";
  const dataProvider = useDataProvider();
  const client = useQueryClient();
  // Labels address results; only native provider/document/variables identity owns
  // requests. A dynamic batch may contain several labels for the same request.
  const labelled = scopes.map((scope) => {
    const query = authoredQueryOptions(
      client, dataProvider, provider, scope.document, scope.variables, scope.models, scope.records, scope.relatedModels,
    );
    return { label: scope.key, query, hash: client.defaultQueryOptions(query).queryHash };
  });
  const unique = new Map(labelled.map(({ hash, query }) => [hash, query]));
  const requested = [...unique.keys()];
  const queries = [...unique.values()].map((query) => ({
    ...query,
    enabled: options.enabled ?? true,
    refetchInterval: options.refetchInterval,
  }));
  const entries = useQueries({
    queries,
    combine: (current) => projectQueryBatch<DocumentData<TDocument>, Error>(requested, current),
  });
  const models = useStableArray([...new Set(scopes.flatMap((scope) => scope.models ?? []))].sort());
  useAuthoredLiveInterest(options.enabled ?? true, models);
  useAuthoredErrorPolicy(queries.map((query) => query.queryKey), { notify: options.errorNotification !== false });
  // The requests are rebuilt each render; each label's request, named by its hash,
  // is one value keyed by its own content, so it changes exactly when they do.
  const labels = useStableValue<readonly (readonly [string, string])[]>(
    labelled.map(({ label, hash }) => [label, hash]), [],
  );
  return useMemo(() => labelBatchResults("useAuthoredQueryBatch", labels, entries), [entries, labels]);
}

/** Invalidate every authored read registered against any supplied model. */
export function useInvalidateAuthoredModels(): (
  modelLabels: readonly string[],
) => void {
  const queryClient = useQueryClient();
  return useCallback((modelLabels: readonly string[]) => {
    void invalidateAuthoredQueries(queryClient, modelLabels);
  }, [queryClient]);
}

/**
 * Cancel older snapshots before accepting a complete typed result at its exact native key, in one
 * synchronous call: a first read that has not answered goes from waiting to the accepted result
 * without a render seeing it idle with no data. An updater that accepts nothing (`undefined`)
 * cancels nothing, so the read it declined to replace still answers.
 */
export function useSetAuthoredQueryData(): <TDocument extends AuthoredDocument>(
  document: TDocument,
  variables: AuthoredVariables<TDocument> | undefined,
  data: DocumentData<TDocument> | ((current: DocumentData<TDocument> | undefined) => DocumentData<TDocument> | undefined),
  options?: AuthoredOperationOptions,
) => Promise<void> {
  const queryClient = useQueryClient();
  const activeProvider = useActiveDataProviderName();
  return useCallback(async (document, variables, data, options) => {
    const queryKey = authoredQueryKey(document, variables, options?.dataProviderName ?? activeProvider ?? "default");
    // Decided before cancelling: the cached value is the same on either side of a cancellation's
    // revert, and a read cancelled for a result that never arrives would stay idle with no data.
    const accepted: unknown = typeof data === "function"
      ? (data as (current: unknown) => unknown)(queryClient.getQueryData(queryKey))
      : data;
    if (accepted === undefined) return;
    // Not awaited, as in `invalidateAuthoredQueries`: the cancellation reverts the read synchronously.
    void queryClient.cancelQueries({ queryKey, exact: true });
    queryClient.setQueryData(queryKey, accepted);
  }, [activeProvider, queryClient]);
}

export type AuthoredMutate<TDocument extends AuthoredDocument> = (
  variables?: AuthoredVariables<TDocument>,
  options?: AuthoredMutateOptions,
) => Promise<DocumentData<TDocument> | undefined>;

/** One call's options: the surface that runs the call may render its failure itself. */
export interface AuthoredMutateOptions {
  /**
   * `false` turns off refine's generic error notification for this call, as the
   * hook option does for every call: the surface running it (a dialog under its
   * fields) renders the failure, so no toast repeats it.
   */
  errorNotification?: false;
}

export interface AuthoredMutationOptions<
  TData = unknown,
  TVariables = Record<string, unknown>,
> extends AuthoredOperationOptions {
  /**
   * For operations carrying secret inputs or a secret result shown once: observer reset on
   * settlement; the cache entry is collected on the next tick; single-flight
   * per hook instance. Overlapping calls reject before executing.
   */
  transient?: boolean;
  /**
   * `false` turns off refine's generic error notification, for a caller that
   * renders the failure itself (a callback page, a form's own error). The
   * mutation still rejects with the error. A surface that runs one call and
   * renders its failure (`MutationDialog`) turns it off for that call instead
   * ({@link AuthoredMutateOptions}).
   */
  errorNotification?: false;
  /**
   * Exact canonical model labels whose registered reads should refetch after
   * success. This metadata-free package exact-matches the strings; callers that
   * accept aliases canonicalize them before this boundary.
   */
  invalidateModels?: readonly string[];
  /** Resource invalidations prepared by the caller that owns resource metadata. */
  invalidates?: readonly InvalidateParams[];
  /**
   * Explicit response-backed completion: accept authoritative returned values at
   * their native query owner before resolving, then refresh derived reads in the
   * background. Omit to retain completion after awaited refresh. Rejected reads
   * remain native Query errors and follow the existing read error policy.
   */
  acceptResponse?: (data: TData | undefined, variables: TVariables) => void | Promise<void>;
  /** Optional domain-level success guard before invalidating registered reads. */
  shouldInvalidate?: (data: TData | undefined, variables: TVariables) => boolean;
  /**
   * Extract a domain result envelope from successful GraphQL transport data.
   * If it carries `{ error_code, error }`, the hook throws before invalidating
   * reads so callers do not each re-implement the same result gating.
   */
  errorFrom?: (
    data: TData | undefined,
    variables: TVariables,
  ) => AuthoredMutationEnvelope | Error | string | null | undefined;
}

export function useAuthoredMutation<TDocument extends AuthoredDocument>(
  document: TDocument,
  options: AuthoredMutationOptions<
    DocumentData<TDocument>,
    AuthoredVariables<TDocument>
  > = {},
): [AuthoredMutate<TDocument>, { fetching: boolean; error: Error | null; reset: () => void }] {
  type Data = DocumentData<TDocument>;
  type Variables = AuthoredVariables<TDocument>;
  const activeDataProviderName = useActiveDataProviderName();
  const dataProviderName = options.dataProviderName ?? activeDataProviderName ?? "default";
  const invalidateModelLabels = useStableArray(options.invalidateModels ?? []);
  const invalidates = options.invalidates ?? EMPTY_INVALIDATIONS;
  const invalidate = useInvalidate();
  const queryClient = useQueryClient();
  const shouldInvalidate = options.shouldInvalidate;
  const errorFrom = options.errorFrom;
  const acceptResponse = options.acceptResponse;
  const inFlight = useRef({ count: 0, transient: false });
  // Native context pins completion policy before transport starts; later renders
  // can update the next operation without retargeting this operation's writes.
  const captureMutationContext = () => ({
    invalidate, invalidateModelLabels, invalidates, queryClient, shouldInvalidate, errorFrom, acceptResponse,
  });
  const mutationOptions: NonNullable<UseCustomMutationProps<BaseRecord, HttpError, Variables>["mutationOptions"]> = {
    onMutate: captureMutationContext,
    async onSuccess(response, { values }, context) {
      // Refine exposes native mutation context as unknown; this hook supplies it.
      const { invalidate, invalidateModelLabels, invalidates, queryClient, shouldInvalidate, errorFrom, acceptResponse } =
        context as ReturnType<typeof captureMutationContext>;
      const data = authoredOperationData<Data>(response.data);
      const resultError = errorFromAuthoredEnvelope(errorFrom?.(data, values));
      if (resultError) throw resultError;
      if (acceptResponse) await acceptResponse(data, values);
      if (!(shouldInvalidate?.(data, values) ?? true)) return;
      if (
        (invalidateModelLabels.length > 0 || invalidates.length > 0)
      ) {
        const refresh = Promise.all([
          ...invalidates.map((target) => invalidate(target)),
          ...(invalidateModelLabels.length > 0
            ? [invalidateAuthoredQueries(queryClient, invalidateModelLabels)]
            : []),
        ]);
        if (acceptResponse) void refresh.catch(() => undefined);
        else await refresh;
      }
    },
  };
  // Native observers retain a fixed policy: changing the next dispatch's mode
  // must neither extend a pending secret's GC nor shorten an ordinary call's GC.
  const ordinaryRun = useCustomMutation<BaseRecord, HttpError, Variables>({ mutationOptions });
  const transientRun = useCustomMutation<BaseRecord, HttpError, Variables>({
    mutationOptions: { ...mutationOptions, gcTime: 0 },
  });
  const lastTransient = useRef(false);
  // Stable identity: chat runtimes and other long-lived effects may depend on
  // authored mutations, while refine can churn `mutateAsync` across renders.
  // Read the latest execution context at call time so consumers do not reconnect
  // or restart work just because the hook rerendered.
  const mutationRef = useRef({
    dataProviderName,
    document,
    ordinaryRun,
    transientRun,
    transient: options.transient,
    errorNotification: options.errorNotification,
  });
  mutationRef.current = {
    dataProviderName,
    document,
    ordinaryRun,
    transientRun,
    transient: options.transient,
    errorNotification: options.errorNotification,
  };
  const mutate = useCallback<AuthoredMutate<TDocument>>(async (variables, callOptions) => {
    const {
      dataProviderName,
      document,
      ordinaryRun,
      transientRun,
      transient,
    } = mutationRef.current;
    const errorNotification = callOptions?.errorNotification ?? mutationRef.current.errorNotification;
    // Guard synchronously, before native MutationObserver creates an operation.
    // Also protect a transient operation if the next render changes its policy.
    if (inFlight.current.count > 0 && (transient || inFlight.current.transient)) {
      throw new Error("Transient authored mutations cannot overlap another mutation.");
    }
    const run = transient ? transientRun : ordinaryRun;
    lastTransient.current = transient ?? false;
    inFlight.current.count += 1;
    if (transient) inFlight.current.transient = true;
    const resolvedVariables = (variables ?? {}) as Variables;
    try {
      const response = await run.mutateAsync({
        url: "",
        method: "post",
        values: resolvedVariables,
        dataProviderName,
        meta: mutationMeta(document, resolvedVariables),
        ...(errorNotification === false ? { errorNotification } : {}),
      });
      return authoredOperationData<Data>(response.data);
    } finally {
      if (transient) {
        run.mutation.reset();
        inFlight.current.transient = false;
      }
      inFlight.current.count -= 1;
    }
  }, []);
  const reset = useCallback(() => {
    const { ordinaryRun, transientRun } = mutationRef.current;
    (lastTransient.current ? transientRun : ordinaryRun).mutation.reset();
  }, []);
  const run = lastTransient.current ? transientRun : ordinaryRun;
  return [
    mutate,
    {
      fetching: run.mutation.isPending,
      error: run.mutation.error as Error | null,
      reset,
    },
  ];
}

export interface AuthoredMutationEnvelope {
  error?: unknown;
  error_code?: unknown;
}

/**
 * A refusal the server answered in band, in a mutation's result envelope: the write's
 * answer arrived, unlike a transport failure. `code` is the envelope's `error_code`, or
 * null for a refusal its caller read as a message alone.
 */
export class AuthoredEnvelopeError extends Error {
  readonly code: string | null;

  constructor(message: string, code: string | null) {
    super(message);
    this.name = "AuthoredEnvelopeError";
    this.code = code;
  }
}

export function errorFromAuthoredEnvelope(
  value: AuthoredMutationEnvelope | Error | string | null | undefined,
): Error | null {
  if (!value) return null;
  if (value instanceof Error) return value;
  if (typeof value === "string") return value ? new AuthoredEnvelopeError(value, null) : null;
  if (!value.error_code) return null;
  const code = String(value.error_code);
  const message = typeof value.error === "string" && value.error ? value.error : code;
  return new AuthoredEnvelopeError(message, code);
}

const EMPTY_INVALIDATIONS: readonly InvalidateParams[] = [];

/** Live invalidation rides the provider's change consumer, so the hook's own event handler is a noop. */
const NO_LIVE_EVENT = (): void => undefined;

/** A stable per-model-set channel for the authored read's live subscription. */
function authoredLiveChannel(models: readonly string[]): string {
  return `angee/authored/${models.join(",")}`;
}

export function useAuthoredLiveInterest(
  enabled: boolean,
  models: readonly string[],
): void {
  // An authored read is invisible to the live bridge unless it declares interest:
  // a page built only from authored queries would open no socket and never go
  // live. Register each read model so its changes root is subscribed through the
  // shared fan-out (one upstream per root, joined with any resource hook watching
  // the same model) and torn down with the hook. refine's useSubscription owns
  // the lifecycle and no-ops when the app has no live provider; the provider's
  // consumer invalidates this read on each change, so onLiveEvent stays a noop.
  useSubscription({
    channel: authoredLiveChannel(models),
    params: { models },
    types: ["*"],
    enabled: enabled && models.length > 0,
    onLiveEvent: NO_LIVE_EVENT,
  });
}

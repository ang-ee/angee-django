import { holdsPermission } from "@angee/metadata";
import { RecordThreadStream, type StreamChildItem, type StreamCreateAction } from "@angee/messaging";
import { failedWriteOutcome, useAuthoredQuery } from "@angee/refine";
import { useAuthoredResourceMutation, useIdempotencyDraftOwner, useIdempotencyKeys, ErrorBanner, Skeleton, SkeletonStatus, SkeletonText, errorMessage, type ChatterTabContent, type ContainerChild } from "@angee/ui";
import { useMemo, type ReactElement } from "react";

import { recordPagesTarget, type RecordPagesTarget } from "./RecordPagesPane";
import {
  KnowledgeCreateRecordNote, KnowledgeRecordNotes, KnowledgeVault, KnowledgeVaultForResource,
  PAGE_MODEL, PAGE_READ_MODELS, RECORD_BINDING_MODEL,
} from "./data/documents";
import { useKnowledgeT } from "./i18n";

const BINDING_MODELS = [RECORD_BINDING_MODEL, ...PAGE_READ_MODELS] as const;

export interface RecordNotesStreamProps {
  target: RecordPagesTarget;
  role: string;
  /** The vault new notes go to: its public id, or a canonical resource handle. */
  vault: string | { resource: string };
  heading?: { label: string; hint?: string; audience?: string };
  composer?: { prompt?: string; submitLabel?: string; audience?: string };
}

const TITLE_LENGTH = 100;

/** The note's first line, at most `TITLE_LENGTH` characters; the page title's own text otherwise. */
function noteTitle(body: string | null | undefined, fallback = ""): string {
  const first = (body ?? "").split(/\r?\n/, 1)[0]?.trim() ?? "";
  return first ? Array.from(first).slice(0, TITLE_LENGTH).join("") : fallback;
}

/** What the note says beyond its first line. */
function noteBody(body: string | null | undefined): string | null {
  const rest = (body ?? "").split(/\r?\n/).slice(1).join("\n").trim();
  return rest || null;
}

/** Role-scoped pages shown as dated notes with the shared stream composer. */
export function RecordNotesStream({ target, role, vault, heading, composer }: RecordNotesStreamProps): ReactElement {
  const t = useKnowledgeT();
  const variables = useMemo(() => ({ modelLabel: target.modelLabel, recordId: target.recordId, role }),
    [target.modelLabel, target.recordId, role]);
  const bindings = useAuthoredQuery(KnowledgeRecordNotes, variables, {
    enabled: Boolean(target.modelLabel && target.recordId), models: BINDING_MODELS,
  });
  const canBind = bindings.data?.record_knowledge_can_bind ?? false;
  const vaultById = useAuthoredQuery(KnowledgeVault, { id: typeof vault === "string" ? vault : "" }, {
    enabled: Boolean(canBind && typeof vault === "string" && vault), models: ["knowledge.Vault"],
  });
  const vaultByResource = useAuthoredQuery(KnowledgeVaultForResource, { reference: typeof vault === "string" ? "" : vault.resource }, {
    enabled: Boolean(canBind && typeof vault !== "string" && vault.resource), models: ["knowledge.Vault"],
  });
  const vaultQuery = typeof vault === "string" ? vaultById : vaultByResource;
  const writableVault = typeof vault === "string" ? vaultById.data?.vaults_by_pk : vaultByResource.data?.knowledge_vault_for_resource;
  const [createNote] = useAuthoredResourceMutation(KnowledgeCreateRecordNote, { invalidateModels: BINDING_MODELS });
  const canCompose = canBind && writableVault && holdsPermission(writableVault, "write");
  // The record's note box is one draft: every attempt until one is saved carries its key, so the
  // server inserts the note once; an edit after an earlier version was saved answers a conflict.
  const keys = useIdempotencyKeys();
  const noteScope = `knowledge.record-note:${target.modelLabel}:${target.recordId}:${role}`;
  useIdempotencyDraftOwner(canCompose ? noteScope : null, `the ${role} box of ${target.modelLabel} ${target.recordId}`);

  if (bindings.isPending && !bindings.data) return <SkeletonStatus loadingLabel={t("notes.loading")} className="space-y-3 p-4">
    <Skeleton size="lg" /><SkeletonText lines={2} size="lg" /><SkeletonText lines={2} size="lg" />
  </SkeletonStatus>;
  if (bindings.error && !bindings.data) return <ErrorBanner description={errorMessage(bindings.error, t("notes.loadError"))} />;

  const items: StreamChildItem[] = (bindings.data?.record_knowledge_bindings ?? [])
    // A note the reader cannot read is an identity stub, with no time to place it in the stream.
    .flatMap((binding): StreamChildItem[] => {
      const page = binding.page_detail;
      return page?.created_at ? [{
        id: page.id,
        title: noteTitle(page.markdown?.body, page.title ?? undefined),
        body: noteBody(page.markdown?.body),
        authorLabel: page.created_by_label,
        isSelf: false,
        audienceLabel: heading?.audience ?? composer?.audience,
        createdAt: page.created_at,
        thread: false,
      }] : [];
    })
    .sort((left, right) => right.createdAt.localeCompare(left.createdAt) || left.id.localeCompare(right.id));

  const createAction: StreamCreateAction | undefined = canCompose ? {
    id: "knowledge.add-note",
    label: composer?.submitLabel ?? t("notes.add"),
    record: writableVault,
    permission: "write",
    args: [{ name: "body" }],
    submit: async (values, _context, options) => {
      const body = String(values.body ?? "").trim();
      if (!body) throw new Error(t("notes.bodyRequired"));
      if (!writableVault) throw new Error(t("notes.createError"));
      const input = { model_label: target.modelLabel, record_id: target.recordId, vault: writableVault.id, body, role };
      try {
        await keys.send(noteScope, (key) => createNote({ ...input, idempotency_key: key }, options));
      } catch (cause) {
        const outcome = failedWriteOutcome(cause);
        // A lost answer: the note may be written, and the draft's kept key makes a resend safe.
        if (outcome === "unconfirmed") return { ok: false, message: t("notes.saveLost") };
        if (outcome !== "conflict") throw cause;
        // An earlier version of this note was saved under the draft's key: show it; the next send is a new note.
        void bindings.refetch();
        return { ok: false, message: t("notes.savedEarlier") };
      }
      return { ok: true, message: t("notes.added") };
    },
  } : undefined;

  return <>
    {vaultQuery.error && canBind ? <ErrorBanner description={errorMessage(vaultQuery.error, t("notes.vaultError"))} /> : null}
    <RecordThreadStream heading={{
      label: heading?.label ?? t("notes.heading"),
      hint: items.length ? heading?.hint : undefined,
      audience: heading?.audience,
    }} source={{
      kind: "children", modelLabel: PAGE_MODEL, items,
      empty: { title: t("notes.empty"), description: heading?.hint },
      createAction,
      createComposer: { bodyArg: "body", prompt: composer?.prompt ?? t("notes.prompt"),
        audience: composer?.audience },
      onCreated: () => { void bindings.refetch(); },
    }} />
  </>;
}

export interface RecordNotesTabOptions extends Omit<RecordNotesStreamProps, "target"> {
  label: string;
  sequence?: number;
  when?: ChatterTabContent["when"];
}

/** A record's role-scoped notes as a chatter tab, for an addon's `<model>#aside` or `record#aside`. */
export function recordNotesTab(options: RecordNotesTabOptions): ContainerChild<ChatterTabContent> {
  const { label, role, vault, heading, composer, sequence = 40, when } = options;
  return {
    sequence,
    content: {
      label, icon: "notes",
      // Notes are bound pages, so the tab shows where the Pages tab does: a record of a type that can carry bindings.
      when: (context) => context.view.kind === "record"
        && Boolean(context.view.sqid)
        && (context.route?.recordEdges?.includes(RECORD_BINDING_MODEL) ?? false)
        && (when?.(context) ?? true),
      render: (context) => <RecordNotesStream target={recordPagesTarget(context)} role={role}
        vault={vault} heading={heading ?? { label }} composer={composer} />,
    },
  };
}

import * as React from "react";
import type { ActionFieldName } from "@angee/gql/console/actions";
import {
  holdsPermission,
  modelLabelSegment,
  modelMetadataForLabel,
  rowValueAtPath,
  useModelMetadata,
  useResourceInvalidates,
  useSchemaFieldMetadata,
  type DataResourceGrantableRelation,
  type DataResourceMetadata,
  type Row,
  type SchemaFieldMetadata,
} from "@angee/metadata";
import { useActionMutation, useAuthoredQuery, useStableArray } from "@angee/refine";
import {
  ManageAccessDialog,
  FormView,
  useActionResultRun,
  useRecordChromeContext,
  useContainer,
  useResourceViewUtilityContext,
  useUiT,
  type ManageAccessDialogProps,
  type RecordAccessEntry,
  titleCase,
} from "@angee/ui";

import { RecordAccessDocument, RecordReadersDocument } from "./documents";

export type AccessPerson = NonNullable<ManageAccessDialogProps["people"]>[number];
type AccessRole = NonNullable<ManageAccessDialogProps["roles"]>[number];
type AccessVisibility = NonNullable<ManageAccessDialogProps["visibility"]>[number];

/** An owner's role adapter contributes its list and verbs to one open panel. */
export interface AccessPeopleState {
  people: readonly AccessPerson[];
  fetching?: boolean;
  error?: Error | null;
  onRetry?: () => void;
}

export interface AccessRoleState extends AccessPeopleState {
  role: AccessRole;
  add: (subject: string) => Promise<boolean>;
  remove: (person: AccessPerson) => Promise<void>;
}

declare module "@angee/ui/runtime" {
  interface ContainerKinds {
    /** A model's access-role owner, mounted headless to register its role (`<model>#access-roles`). */
    "access-roles": AccessRoleContribution;
    /** A model's visibility owner, mounted headless (`<model>#access-visibility`). */
    "access-visibility": React.ComponentType<AccessRoleOwnerProps>;
  }
}

export interface AccessRoleOwnerProps {
  targetId: string;
  record: Row | null | undefined;
  resource: DataResourceMetadata;
}

/** Reader-only contributors enrich an existing Share surface without offering access roles. */
export type AccessRoleContribution = React.ComponentType<AccessRoleOwnerProps> | {
  kind: "people";
  render: React.ComponentType<AccessRoleOwnerProps>;
};

function peopleContribution(value: AccessRoleContribution): value is Extract<AccessRoleContribution, { kind: "people" }> {
  return typeof value === "object" && value !== null && "kind" in value && value.kind === "people";
}

const AccessRoleRegistration = React.createContext<((id: string, value: AccessPeopleState | null) => void) | null>(null);

/** Register one model-owned role while the IAM panel is open. */
export function useAccessPeople(id: string, state: AccessPeopleState): void {
  const register = React.useContext(AccessRoleRegistration);
  React.useEffect(() => {
    register?.(id, state);
    return () => register?.(id, null);
  }, [id, register, state]);
}

/** Register a role and its people through the same access contribution. */
export function useAccessRole(id: string, state: AccessRoleState): void {
  useAccessPeople(id, state);
}

function accessRole(state: AccessPeopleState | undefined): AccessRoleState | undefined {
  return state && "role" in state ? state as AccessRoleState : undefined;
}

const AccessVisibilityRegistration = React.createContext<((id: string, value: AccessVisibility | null) => void) | null>(null);

/** Register one model-owned visibility policy while the IAM panel is open. */
export function useAccessVisibility(id: string, state: AccessVisibility): void {
  const register = React.useContext(AccessVisibilityRegistration);
  React.useEffect(() => {
    register?.(id, state);
    return () => register?.(id, null);
  }, [id, register, state]);
}

function mayShowShare(record: Row | null | undefined, resource: DataResourceMetadata | undefined,
  contributions: readonly unknown[] = []): boolean {
  if (!record || !("permissions" in record)) return true;
  return (resource?.grantable ?? []).some((relation) => holdsPermission(record, relation.permission))
    || contributions.length > 0;
}

/**
 * The model that owns a record's access surface — the listed model when it is
 * grantable, else its canonical model — with the access-role and visibility
 * owners registered for it. One resolution for the chrome control, the rail
 * entry and the dialog.
 */
function shareModelLabel(metadata: SchemaFieldMetadata, resource: string): string {
  const listed = modelMetadataForLabel(metadata, resource)?.resource;
  return listed?.grantable?.length ? resource : listed?.canonicalLabel ?? resource;
}

function useShareModel(resource: string): {
  model: ReturnType<typeof useModelMetadata>;
  accessResource: string;
  roleEntries: ReturnType<typeof useContainer<AccessRoleContribution>>;
  visibilityEntries: ReturnType<typeof useContainer>;
} {
  const accessResource = shareModelLabel(useSchemaFieldMetadata(), resource);
  const model = useModelMetadata(accessResource);
  const accessModels = React.useMemo(() => [accessResource], [accessResource]);
  const roleEntries = useContainer<AccessRoleContribution>("iam#access-roles", { models: accessModels });
  const visibilityEntries = useContainer("iam#access-visibility", { models: accessModels });
  return { model, accessResource, roleEntries, visibilityEntries };
}

/** IAM contributes the adapter once; models declare their share surface. */
export function ShareRecordChrome(): React.ReactElement | null {
  const record = useRecordChromeContext();
  const { model, roleEntries, visibilityEntries } = useShareModel(record.resource);
  if (!mayShowShare(record.record, model?.resource, [...roleEntries.filter((entry) => !peopleContribution(entry.content)), ...visibilityEntries])) return null;
  return <ShareAccess
    resource={record.resource}
    targetIds={[record.recordId]}
    record={record.record}
  />;
}

/** The same Share panel presented as a compact record-rail entry. */
export function ShareAccessCompact(): React.ReactElement | null {
  const record = useRecordChromeContext();
  const { model, roleEntries, visibilityEntries } = useShareModel(record.resource);
  if (!mayShowShare(record.record, model?.resource, [...roleEntries.filter((entry) => !peopleContribution(entry.content)), ...visibilityEntries])) return null;
  return <ShareAccess resource={record.resource} targetIds={[record.recordId]}
    record={record.record} compact />;
}

function PeopleRailLabel(): React.ReactElement {
  const t = useUiT();
  return <>{t("access.people")}</>;
}

/** Model owners place this shared compact People group in their rail slot. */
export const ShareAccessRailGroup = <FormView.RailGroup id="people" label={<PeopleRailLabel />}
  content={<ShareAccessCompact />} />;

export function ShareListChrome(): React.ReactElement | null {
  const list = useResourceViewUtilityContext();
  if (!list.selectable) return null;
  return <ShareAccess
    resource={list.resource}
    targetIds={[...(list.selectedIds ?? [])].sort()}
    disabledReason={list.disabledReason}
  />;
}

export interface FixedAccessRecipient extends NonNullable<ManageAccessDialogProps["recipient"]> {
  type: string;
  relation: string;
}

function receivesRole(
  recipient: FixedAccessRecipient,
  role: DataResourceGrantableRelation,
): boolean {
  return role.subjects.some(({ type, relation }) => type === recipient.type && (relation ?? "") === recipient.relation);
}

/** Declared direct roles for which the recipient is an eligible subject type. */
function supportsAccessRecipient(resource: DataResourceMetadata, recipient: FixedAccessRecipient): boolean {
  return Boolean(resource.resourceType && resource.grantable?.some((role) => receivesRole(recipient, role)));
}

/** Resolve declared Share owners, including resources reached through a listed model alias. */
export function useShareTargets(recipient: FixedAccessRecipient, currentType?: string) {
  const metadata = useSchemaFieldMetadata();
  return React.useMemo(() => {
    const models = new Map<string, DataResourceMetadata>();
    for (const listed of metadata.resources) {
      const label = shareModelLabel(metadata, listed.modelLabel);
      const resource = modelMetadataForLabel(metadata, label)?.resource;
      if (resource && supportsAccessRecipient(resource, recipient)) models.set(label, resource);
    }
    const current = currentType ? metadata.resources.find((resource) => resource.resourceType === currentType) : undefined;
    return {
      shareable: [...models.values()],
      currentModel: current && models.get(shareModelLabel(metadata, current.modelLabel)),
    };
  }, [metadata, recipient, currentType]);
}

export interface ShareAccessDialogProps extends Pick<ManageAccessDialogProps, "open" | "onOpenChange" | "trigger" | "compact" | "disabledReason"> {
  recipient?: FixedAccessRecipient;
  resource: string;
  targetIds: readonly string[];
  record?: Row | null;
  label?: string;
}

function ShareAccess(props: Omit<ShareAccessDialogProps, "open" | "onOpenChange">): React.ReactElement | null {
  const [open, setOpen] = React.useState(false);
  return <ShareAccessDialog {...props} open={open} onOpenChange={setOpen} />;
}

/** Open the canonical IAM access surface from a record action or setup task. */
export function ShareAccessDialog({ resource, targetIds, recipient, ...props }: ShareAccessDialogProps): React.ReactElement | null {
  const { model, accessResource, roleEntries, visibilityEntries } = useShareModel(resource);
  if (!model?.resource.resourceType) return null;
  if (recipient ? !supportsAccessRecipient(model.resource, recipient)
    : (!model.resource.grantable?.length
      && !roleEntries.some((entry) => !peopleContribution(entry.content)) && !visibilityEntries.length)) return null;
  return <BoundShareAccess
    key={JSON.stringify([accessResource, targetIds, recipient?.subject])}
    resource={model.resource}
    targetIds={targetIds}
    recipient={recipient}
    roleEntries={recipient ? [] : roleEntries}
    visibilityEntries={recipient ? [] : visibilityEntries}
    {...props}
  />;
}

function BoundShareAccess({ resource, targetIds, recipient, record, label: suppliedLabel, open, onOpenChange, trigger, compact, disabledReason, roleEntries, visibilityEntries }: Omit<ShareAccessDialogProps, "resource"> & {
  resource: DataResourceMetadata;
  roleEntries: ReturnType<typeof useContainer<AccessRoleContribution>>;
  visibilityEntries: ReturnType<typeof useContainer>;
}): React.ReactElement {
  const t = useUiT();
  const [roleStates, setRoleStates] = React.useState<Record<string, AccessPeopleState>>({});
  const registerRole = React.useCallback((id: string, value: AccessPeopleState | null) => {
    setRoleStates((current) => {
      if (value === null) {
        if (!(id in current)) return current;
        const next = { ...current };
        delete next[id];
        return next;
      }
      return current[id] === value ? current : { ...current, [id]: value };
    });
  }, []);
  const [visibilityStates, setVisibilityStates] = React.useState<Record<string, AccessVisibility>>({});
  const registerVisibility = React.useCallback((id: string, value: AccessVisibility | null) => {
    setVisibilityStates((current) => {
      if (value === null) {
        if (!(id in current)) return current;
        const next = { ...current };
        delete next[id];
        return next;
      }
      return current[id] === value ? current : { ...current, [id]: value };
    });
  }, []);
  const contributorStates = roleEntries.flatMap((entry) => roleStates[entry.id] ?? []);
  const roles = roleEntries.flatMap((entry) => accessRole(roleStates[entry.id])?.role ?? []);
  const visibility = visibilityEntries.flatMap((entry) => visibilityStates[entry.id] ?? []);
  const rolePeople = roleEntries.flatMap((entry) => roleStates[entry.id]?.people ?? []);
  const onAddRole = React.useCallback((id: string, subject: string) =>
    accessRole(roleStates[id])?.add(subject) ?? Promise.resolve(false), [roleStates]);
  const onRemovePerson = React.useCallback((person: AccessPerson) =>
    person.roleId ? accessRole(roleStates[person.roleId])?.remove(person) ?? Promise.resolve() : Promise.resolve(), [roleStates]);
  const stableTargetIds = useStableArray(targetIds);
  const invalidates = useResourceInvalidates([resource.modelLabel]);
  const query = useAuthoredQuery(RecordAccessDocument, {
    targetType: resource.resourceType ?? "",
    targetIds: [...stableTargetIds],
  }, { enabled: open && stableTargetIds.length > 0 && Boolean(resource.grantable?.length), dataProviderName: "console", models: [resource.modelLabel], errorNotification: false });
  // The reader roster is a sharer's read: a reader who cannot share the record does not ask for it.
  const maySeeReaders = !resource.grantable?.length
    || (record != null && resource.grantable.some((relation) => holdsPermission(record, relation.permission)));
  const readers = useAuthoredQuery(RecordReadersDocument, recipient ? undefined : {
    targetType: resource.resourceType ?? "",
    targetId: stableTargetIds[0] ?? "",
  }, { enabled: !recipient && stableTargetIds.length === 1 && maySeeReaders,
    dataProviderName: "console", models: [resource.modelLabel], errorNotification: false });
  const readerRoster = recipient ? undefined : readers;
  const options = React.useMemo(() => ({
    idArgument: null,
    dataProviderName: "console",
    invalidateModels: [resource.modelLabel, "iam.Relationship"],
    invalidates,
  }), [invalidates, resource.modelLabel]);
  const [grant] = useActionMutation<ActionFieldName>("grant_record_access", options);
  const [revoke] = useActionMutation<ActionFieldName>("revoke_record_access", options);
  const run = useActionResultRun();
  const retry = React.useCallback(() => { void query.refetch(); }, [query.refetch]);
  const grantAccess = React.useCallback(async (relation: string, subject: string) => {
    const result = await run(() => grant("", {
      target_type: resource.resourceType,
      target_ids: stableTargetIds,
      relation,
      subject,
    }));
    return result?.ok ?? false;
  }, [grant, resource.resourceType, run, stableTargetIds]);
  const revokeAccess = React.useCallback(async (entry: RecordAccessEntry) => {
    await run(() => revoke("", {
      target_type: resource.resourceType,
      target_ids: [entry.targetId],
      relation: entry.relation,
      subject: entry.subject,
    }));
  }, [resource.resourceType, revoke, run]);
  const entries = React.useMemo<readonly RecordAccessEntry[]>(
    () => (query.data?.record_access ?? []).map((entry) => ({
      id: JSON.stringify([entry.target_id, entry.relation, entry.subject]),
      targetId: entry.target_id,
      relation: entry.relation,
      // Direct access lists declared relations only, each labelled beside its grant.
      relationLabel: resource.grantable?.find((relation) => relation.relation === entry.relation)?.label,
      subject: entry.subject,
      subjectType: entry.subject_type,
      subjectTypeLabel: titleCase(modelLabelSegment((resource.grantable ?? []).flatMap((relation) => relation.subjects)
        .find((subject) => subject.type === entry.subject_type)?.resource
        ?? entry.subject_type)),
      label: entry.label,
    })),
    [query.data?.record_access, resource.grantable],
  );
  const readerRows = readerRoster?.data?.record_readers;
  const people = React.useMemo<readonly AccessPerson[] | undefined>(() => {
    if (recipient || stableTargetIds.length !== 1) return undefined;
    const roleBySubject = new Map<string, AccessPerson>();
    for (const person of rolePeople) roleBySubject.set(person.subject, {
      ...roleBySubject.get(person.subject), ...person,
    });
    const directBySubject = new Map(entries.map((entry) => [entry.subject, entry]));
    return (readerRows ?? []).map((reader) => {
      const role = roleBySubject.get(reader.subject);
      const direct = directBySubject.get(reader.subject);
      return {
        subject: reader.subject, label: reader.label,
        relation: direct?.relation,
        roleLabel: role?.roleLabel ?? (direct ? t("access.direct") : undefined),
        you: reader.you, following: role?.following,
        removable: role?.removable ?? false,
        roleId: role?.roleId, seatId: role?.seatId,
      };
    });
  }, [entries, readerRows, recipient, rolePeople, stableTargetIds.length, t]);
  const availableRelations = React.useMemo(() => {
    const allowed = new Map(
      (query.data?.record_access_options ?? []).map((option) => [option.relation, option.permission]),
    );
    return (resource.grantable ?? []).filter(
      (relation) => allowed.get(relation.relation) === relation.permission
        && (!recipient || receivesRole(recipient, relation)),
    );
  }, [query.data?.record_access_options, recipient, resource.grantable]);
  const representation = record && resource.recordRepresentation
    ? rowValueAtPath(record, resource.recordRepresentation) : null;
  const label = suppliedLabel ?? (typeof representation === "string" && representation
    ? representation
    : stableTargetIds.length === 1
      ? modelLabelSegment(resource.modelLabel)
      : undefined);
  return <AccessRoleRegistration.Provider value={registerRole}><AccessVisibilityRegistration.Provider value={registerVisibility}>
    {open && stableTargetIds.length === 1 ? roleEntries.map((entry) =>
      <React.Fragment key={entry.id}>{React.createElement(peopleContribution(entry.content) ? entry.content.render : entry.content, {
        targetId: stableTargetIds[0]!, record, resource,
      })}</React.Fragment>) : null}
    {open && stableTargetIds.length === 1 ? visibilityEntries.map((entry) =>
      <React.Fragment key={entry.id}>{React.createElement(entry.content as React.ComponentType<AccessRoleOwnerProps>, {
        targetId: stableTargetIds[0]!, record, resource,
      })}</React.Fragment>) : null}
    <ManageAccessDialog
    open={open}
    compact={compact}
    disabledReason={disabledReason}
    onOpenChange={onOpenChange}
    {...(trigger === undefined ? {} : { trigger })}
    {...(label === undefined ? {} : { label })}
    targetIds={stableTargetIds}
    recipient={recipient}
    grantable={availableRelations}
    entries={entries}
    people={people}
    peopleLoaded={readerRows !== undefined}
    roles={roles}
    visibility={visibility}
    directShare
    onAddRole={onAddRole}
    onRemovePerson={onRemovePerson}
    fetching={query.isFetching || readerRoster?.isFetching || contributorStates.some((state) => state.fetching)}
    error={query.error ?? readerRoster?.error ?? contributorStates.find((state) => state.error)?.error ?? null}
    onRetry={() => { retry(); void readerRoster?.refetch(); contributorStates.forEach((state) => state.onRetry?.()); }}
    onGrant={grantAccess}
    onRevoke={revokeAccess}
    />
  </AccessVisibilityRegistration.Provider></AccessRoleRegistration.Provider>;
}

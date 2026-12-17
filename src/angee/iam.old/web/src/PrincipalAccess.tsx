import { modelLabelSegment } from "@angee/metadata";
import { useAuthoredQuery } from "@angee/refine";
import {
  Code,
  ErrorBanner,
  InlineEmpty,
  NavLink,
  RowsListView,
  RecordReference,
  SectionHeading,
  Tooltip,
  textRoleVariants,
  titleCase,
  useRecordChromeContext,
  useResourceRecordHref,
  useResourceRoute,
  type ListColumn,
  type RecordTabDescriptor,
} from "@angee/ui";
import * as React from "react";

import {
  IAM_ROLE_MUTATION_INVALIDATES,
  IamPrincipalAccess,
  type IAMPrincipalGrant,
  type IAMPrincipalPermission,
  type IAMPrincipalRole,
} from "./documents";
import { useIamT } from "./i18n";

type AccessTargetRow = Pick<
  IAMPrincipalGrant | IAMPrincipalPermission,
  "resource" | "target_id" | "target_model"
>;

function AccessTarget({ row }: { row: AccessTargetRow }): React.ReactElement {
  if (!row.target_model) return <Code truncate>{row.resource}</Code>;
  return <RoutedAccessTarget row={row} targetModel={row.target_model} />;
}

function RoutedAccessTarget({
  row,
  targetModel,
}: {
  row: AccessTargetRow;
  targetModel: string;
}): React.ReactElement {
  const recordHref = useResourceRecordHref(targetModel);
  const collectionHref = useResourceRoute(targetModel);
  const href = (row.target_id ? recordHref?.(row.target_id) : undefined) ?? collectionHref;
  return href
    ? <NavLink href={href} variant="inline">{row.resource}</NavLink>
    : <Code truncate>{row.resource}</Code>;
}

type PrincipalGrantRow = Pick<
  IAMPrincipalGrant, "id" | "resource" | "target_id" | "target_model" | "relation" | "source_label" | "direct" | "caveat_name"
>;

/** Show explicit grant evidence supplied by the caller's authorized read. */
export function PrincipalGrants({ grants, fetching, recordLabels = false, emptyContent }: {
  grants: readonly PrincipalGrantRow[];
  fetching: boolean;
  recordLabels?: boolean;
  emptyContent?: React.ReactNode;
}): React.ReactElement {
  const t = useIamT();
  const references = React.useMemo(() => recordLabels ? grants.flatMap((row) =>
    row.target_model && row.target_id ? [{ model: row.target_model, id: row.target_id }] : []) : undefined, [grants, recordLabels]);
  const columns = React.useMemo<readonly ListColumn<PrincipalGrantRow>[]>(() => [
    {
      field: "resource",
      header: t("principalAccess.target"),
      render: (row) => recordLabels && row.target_model && row.target_id
        ? <span className="grid min-w-0">
          <RecordReference model={row.target_model} id={row.target_id} references={references} />
          <span className={textRoleVariants({ role: "caption" })}>{titleCase(modelLabelSegment(row.target_model))}</span>
        </span>
        : <AccessTarget row={row} />,
    },
    { field: "relation", header: t("principalAccess.relation") },
    recordLabels ? {
      // Embedded lists are narrow: truncate on one line (never split words); hover shows the whole label.
      field: "source_label", header: t("principalAccess.source"),
      render: (row) => <Tooltip label={row.source_label}>
        <span tabIndex={0} className="block max-w-full truncate rounded-6 outline-none focus-visible:focus-ring">{row.source_label}</span>
      </Tooltip>,
    } : { field: "source_label", header: t("principalAccess.source"), subline: "source" },
    { field: "direct", header: t("principalAccess.scope"), render: (row) => t(row.direct ? "principalAccess.direct" : "principalAccess.inherited") },
    { field: "caveat_name", header: t("principalAccess.condition") },
  ], [recordLabels, references, t]);
  return <RowsListView rows={grants} columns={columns} fetching={fetching} selectable={false} scope="local"
    presentation={recordLabels ? "embedded" : undefined}
    pageSize={recordLabels ? Math.max(grants.length, 1) : undefined}
    emptyContent={emptyContent ?? t("principalAccess.noGrants")} />;
}

/** Return the one IAM-owned Access tab for any record exposing a principal subject. */
export function usePrincipalAccessRecordTab(): RecordTabDescriptor {
  const t = useIamT();
  return React.useMemo(
    () => ({
      id: "access",
      label: t("principalAccess.tab"),
      icon: "auth",
      render: () => <PrincipalAccessTab />,
    }),
    [t],
  );
}

/**
 * Administrative roles, explicit grants, and schema permission paths for a
 * principal: three titled sections of one tab body (a record tab never nests a
 * second tab strip).
 */
export function PrincipalAccessTab(): React.ReactElement {
  const t = useIamT();
  const chrome = useRecordChromeContext();
  const subject = typeof chrome.record?.assignment_subject === "string"
    ? chrome.record.assignment_subject
    : "";
  const query = useAuthoredQuery(
    IamPrincipalAccess,
    subject ? { subject } : undefined,
    { enabled: Boolean(subject), models: IAM_ROLE_MUTATION_INVALIDATES, errorNotification: false },
  );
  const access = query.data?.iam_principal_access;
  const roles = React.useMemo(() => access?.roles ?? [], [access?.roles]);
  const grants = React.useMemo(() => access?.grants ?? [], [access?.grants]);
  const permissions = React.useMemo(() => access?.permissions ?? [], [access?.permissions]);
  const scope = React.useCallback(
    (row: { direct: boolean }) => (row.direct ? t("principalAccess.direct") : t("principalAccess.inherited")),
    [t],
  );
  const roleColumns = React.useMemo<readonly ListColumn<IAMPrincipalRole>[]>(() => [
    { field: "role_name", header: t("principalAccess.role"), subline: "role" },
    { field: "namespace", header: t("principalAccess.namespace") },
    { field: "source_label", header: t("principalAccess.source"), subline: "source" },
    { field: "direct", header: t("principalAccess.scope"), render: scope },
  ], [scope, t]);
  const permissionColumns = React.useMemo<readonly ListColumn<IAMPrincipalPermission>[]>(() => [
    { field: "resource", header: t("principalAccess.target"), render: (row) => <AccessTarget row={row} /> },
    { field: "permission", header: t("principalAccess.permission") },
    { field: "source", header: t("principalAccess.source"), render: (row) => <Code truncate>{row.source}</Code> },
    { field: "direct", header: t("principalAccess.scope"), render: scope },
    { field: "caveat_name", header: t("principalAccess.condition") },
  ], [scope, t]);

  if (chrome.record && !subject) return <InlineEmpty label={t("principalAccess.missingSubject")} />;
  if (query.error) return <ErrorBanner description={query.error.message} />;

  // Until the enclosing record and then its access resolve, the lists draw their own skeleton rows and
  // the sections claim no count.
  const list = { fetching: !chrome.record || query.isFetching, selectable: false, scope: "local" } as const;
  return (
    <div className="grid gap-6">
      <section className="grid gap-2">
        <SectionHeading label={t("principalAccess.roles")} count={access ? roles.length : undefined} />
        <RowsListView rows={roles} columns={roleColumns} {...list} emptyContent={t("principalAccess.noRoles")} />
      </section>
      <section className="grid gap-2">
        <SectionHeading label={t("principalAccess.grants")} count={access ? grants.length : undefined} />
        <PrincipalGrants grants={grants} fetching={list.fetching} />
      </section>
      <section className="grid gap-2">
        <SectionHeading label={t("principalAccess.permissions")} count={access ? permissions.length : undefined} summary={t("principalAccess.permissionsDescription")} />
        <RowsListView rows={permissions} columns={permissionColumns} {...list} emptyContent={t("principalAccess.noPermissions")} />
      </section>
    </div>
  );
}

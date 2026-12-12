import * as React from "react";
import { useModelMetadata } from "@angee/metadata";

import { Button } from "../../ui/button";
import { Tabs, tabsVariants } from "../../ui/tabs";
import { DropdownMenu } from "../../ui/dropdown-menu";
import { useOverflowCount } from "../../lib/use-overflow-count";
import { useUiT } from "../../i18n";
import { useBreadcrumbLeafLabel } from "../../chrome/Breadcrumb";
import { renderGlyph } from "../../chrome/Glyph";
import { ControlBandProvider } from "../../layouts/ControlBand";
import { CommandBand } from "../resource/CommandBand";
import { cn } from "../../lib/cn";
import { ContainerOutlet } from "../../lib/container-outlet";
import { DraftScopeProvider } from "../../lib/idempotency-key";
import { ErrorBanner } from "../../fragments/ErrorBanner";
import { EmptyState } from "../../fragments/EmptyState";
import type { RecordHeaderProps } from "../../fragments/RecordHeader";
import { Skeleton, SkeletonStatus } from "../../ui/skeleton";
import { errorMessage } from "../../feedback";
import {
  RecordChromeProvider,
} from "../resource/record-chrome-context";
import { RecordActionBar } from "./RecordActionBar";
import { SaveDiscardActions, dirtyControlBandClassName } from "./SaveDiscardActions";
import { ActionFormProvider } from "./ActionFormProvider";
import type {
  ActionDescriptor,
  FieldDescriptor,
  PageFieldKind,
} from "../page";
import {
  useFormViewSurface,
  type FormViewPane,
  type RecordPanelContext,
  type RecordPresentation,
  type RecordToolbarContext,
  type UseFormViewSurfaceProps,
} from "./form-view-surface";
import {
  FORM_VIEW_COLUMN_CLASS,
  FormViewLines,
  FormViewPaneGroup,
  FormViewRail,
  FormViewRecordHeader,
  FormViewSheet,
} from "./form-view-body";
import type { EditableLineSupplementalColumn, EditableLinesProps } from "./EditableLines";
import { recordRepresentationValue, titleText } from "./form-view-model";
import { useRuntimeViewAs } from "../../runtime";
import { useAppRuntime } from "../../runtime";
import { resolveTabLabel } from "../page";
import { SectionHeading } from "./SectionHeading";
import { RecordRailGroup } from "./form-view-rail";
import { usePublishActiveRecordForm } from "./record-field-marks";

export { SectionHeading, type SectionHeadingProps } from "./SectionHeading";
export { RecordRailGroup, type RecordRailField, type RecordRailGroupProps } from "./form-view-rail";

export {
  acknowledgeFormSubmit,
} from "./form-view-surface";

export { FORM_CONTAINERS } from "./form-containers";

export type FieldKind = PageFieldKind;
export type FormField = FieldDescriptor;

export type {
  FormNextSave,
  FormSubmit,
  FormSubmitAcknowledgement,
  FormSubmitContext,
  FormViewAcknowledgedSource,
  RecordPresentation,
  RecordPanelContext,
  RecordFieldFocusOptions,
  RecordTabDescriptor,
  RecordToolbarContext,
} from "./form-view-surface";

export interface FormViewProps extends UseFormViewSurfaceProps {
  /** Suppress contributed record toolbar controls in a passive embedded peek. */
  hideRecordChrome?: boolean;
  /** Publish this routed record's representation into the current breadcrumb. */
  publishBreadcrumbLabel?: boolean;
  /** Override the record heading from the same live create/edit form context. */
  title?: React.ReactNode | ((context: RecordToolbarContext) => React.ReactNode);
  /** The eyebrow above the title: the record's kind and container ("Vendor bill · Apexive"). */
  eyebrow?: React.ReactNode | ((context: RecordToolbarContext) => React.ReactNode);
  /** Use the shared record header's density without changing the record's scrolling layout. */
  headerDensity?: RecordHeaderProps["density"];
  submitLabel?: React.ReactNode;
  toolbarStart?:
    | React.ReactNode
    | ((context: RecordToolbarContext) => React.ReactNode);
  toolbar?: React.ReactNode;
  /** Saved-record content rendered below, but outside, the form element. */
  recordExtras?: (context: RecordPanelContext) => React.ReactNode;
  /** Read-only content shown after the heading and before the document body; a function reads the record, as `headerExtras` does. */
  beforeBody?: React.ReactNode | ((context: RecordToolbarContext) => React.ReactNode);
  /** Non-form content rendered after the sheet's sections for both create and edit. */
  formExtras?: (context: RecordToolbarContext) => React.ReactNode;
  /** Compact read-only content rendered with the record heading. */
  headerExtras?: (context: RecordToolbarContext) => React.ReactNode;
  /** One concise domain context line under the record title. */
  contextLine?: (context: RecordToolbarContext) => React.ReactNode;
  /** Place the first two unlabeled groups side by side within the sheet. */
  groupLayout?: "stacked" | "paired";
  /** Editable line fields shown before the user expands advanced line details. */
  linePrimaryFields?: readonly string[];
  /** Authored header, help text, choices or widget for named editable line fields. */
  lineFields?: EditableLinesProps["fields"];
  /** Read-only domain projections rendered beside editable line fields. */
  lineSupplementalColumns?: readonly EditableLineSupplementalColumn[];
  /** Domain-owned filters applied to relation pickers on editable lines. */
  lineRelationFilters?: EditableLinesProps["relationFilters"];
  /** Content under the editable lines (totals and the like); nothing else shows it. */
  lineFooter?: (context: RecordToolbarContext) => React.ReactNode;
  /** Record chrome density and height behavior. */
  recordPresentation?: RecordPresentation;
  /**
   * What a saved record's form shows when its id reads no record (loaded, without a load error),
   * given that id and the default state ("Record unavailable"), which it may render when it has
   * nothing else to show. Omitted, the default shows.
   */
  renderUnavailable?: (id: string, unavailable: React.ReactElement) => React.ReactNode;
  className?: string;
}

/**
 * Thin form shell. `useFormViewSurface` owns declarations through submit/diff;
 * the section owners below only bind that view model to shared UI primitives.
 */
function FormViewComponent(props: FormViewProps): React.ReactElement {
  const model = useModelMetadata(props.resource);
  const identity = `${model?.resource?.schemaName ?? "default"}:${model?.resource?.modelLabel ?? props.resource}:${props.id ?? "create"}`;
  return <FormViewInstance
    key={identity}
    {...props}
  />;
}

/** Existing public FormView export also exposes form-owned declaration seams. It guards
 * unsaved edits against route moves (`useUnsavedChangesNavigationGuard`), so it renders under
 * the app's router and `ModalsHost`, editable or not: without the router it throws at render
 * `useUnsavedChangesNavigationGuard must be used under the app's router.` A test or a story
 * provides both through the shared providers (`createUiTestProviders` or
 * `AppShellTestProviders` with `router`, the workshop's routed fixtures).
 * @kind surface
 */
export const FormView = Object.assign(FormViewComponent, {
  RailGroup: RecordRailGroup,
  SectionHeading,
});

function FormViewInstance(props: FormViewProps): React.ReactElement {
  const surface = useFormViewSurface(props);
  // A create form inside this form (a relation field's, an embedded list's) names its draft under this one's.
  return <DraftScopeProvider scope={surface.draftScope}>
    <ActionFormProvider {...surface.form}><FormViewContent {...props} surface={surface} /></ActionFormProvider>
  </DraftScopeProvider>;
}

function FormViewContent({ surface, ...props }: FormViewProps & {
  surface: ReturnType<typeof useFormViewSurface>;
}): React.ReactElement {
  const { i18n } = useAppRuntime();
  const preview = useRuntimeViewAs();
  const previewBlocked = Boolean(preview.viewAs || preview.pending);
  const {
    readOnly = false,
    submitLabel,
    toolbarStart,
    toolbar,
    title,
    eyebrow,
    headerDensity,
    recordExtras,
    formExtras,
    headerExtras,
    contextLine,
    groupLayout = "stacked",
    linePrimaryFields,
    lineFields,
    lineSupplementalColumns,
    lineRelationFilters,
    lineFooter,
    recordPresentation = "document",
    publishBreadcrumbLabel = false,
    hideRecordChrome = false,
    renderUnavailable,
    className,
  } = props;
  const {
    t,
    activeRecordTab,
    setActiveRecordTab,
    isCreate,
    formReadOnly,
    formTakesEdits,
    formIsDirty,
    displayRecord,
    loadError,
    saveErrors,
    saveBanner,
    saveConflict,
    saveKeyConflict,
    declaredActions,
    genericActions,
    actionsBlocked,
    recordChromeContext: surfaceChromeContext,
    recordActions,
    recordPanelContext,
    recordToolbarContext,
    recordTabList,
    panes,
    tabbed,
    recordTabPending,
    visibleDeleteAction,
    loading,
    pending,
    submitForm,
    discardChanges,
    applyPatch,
    reload,
  } = surface;
  const { primary: primaryRecordActions, menu: menuRecordActions } = recordActions;
  const formModel = surfaceChromeContext?.canonicalResource;
  const formId = surfaceChromeContext?.recordId;
  const focusField = recordPanelContext?.focusField;
  const activeForm = React.useMemo(() => formModel && formId && focusField && !hideRecordChrome ? {
    model: formModel, id: formId, focusField,
  } : null, [formModel, formId, focusField, hideRecordChrome]);
  usePublishActiveRecordForm(activeForm);
  const [toolbarHost, setToolbarHost] = React.useState<HTMLElement | null>(null);
  const recordChromeContext = React.useMemo(
    () => surfaceChromeContext && { ...surfaceChromeContext, toolbarHost },
    [surfaceChromeContext, toolbarHost],
  );
  const actionAvailable = (action: ActionDescriptor) => !isCreate && (!formReadOnly || action.run || action.submit);
  const availableDeclaredActions = declaredActions.filter(actionAvailable);
  const availableGenericActions = genericActions.filter(actionAvailable);
  useBreadcrumbLeafLabel(
    isCreate ? t("resourceToolbar.create") : titleText(
      recordRepresentationValue(displayRecord, surface.modelMetadata),
      "",
    ) || null,
    publishBreadcrumbLabel,
  );
  const awaitingRecord = !isCreate && displayRecord == null && loading;
  if (!isCreate && !awaitingRecord && displayRecord == null) {
    if (loadError) return <ErrorBanner title={t("form.loadFailed")}
      description={errorMessage(loadError, t("form.loadFailed"))}
      actions={<Button type="button" size="sm" onClick={() => void reload()}>{t("collection.retry")}</Button>} />;
    const unavailable = <EmptyState icon="lock" title={t("record.unavailable")} className="min-h-64 p-8" />;
    return props.id && renderUnavailable ? <>{renderUnavailable(props.id, unavailable)}</> : unavailable;
  }
  const toolbarStartNode =
    typeof toolbarStart === "function"
      ? toolbarStart(recordToolbarContext)
      : toolbarStart;
  // The sheet is the record's own fields outside its pane groups, always shown; panes follow it.
  // One pane renders without a strip, beneath the sheet under its own heading.
  const lonePane = tabbed ? undefined : panes[0];
  const recordTabById = new Map(recordTabList.map((tab) => [tab.id, tab]));
  const fullBleed = (pane: FormViewPane) => recordTabById.get(pane.id)?.presentation === "full-bleed";
  const workspace = recordPresentation === "workspace";
  // A full-bleed pane fills the height under the sheet and the strip; the sheet then scrolls in
  // its own region. Every other record flows, a workspace record inside its own scroll area.
  const fillActive = panes.some((pane) => pane.id === activeRecordTab && fullBleed(pane));
  const lineProps = {
    linePrimaryFields,
    lineFields,
    lineSupplementalColumns,
    lineRelationFilters,
    lineFooter: lineFooter && !awaitingRecord ? () => lineFooter(recordToolbarContext) : undefined,
  };
  const sheetBody = awaitingRecord ? (
    <SkeletonStatus loadingLabel={t("form.loading")} className="grid gap-4 py-5">
      <Skeleton shape="text" className="h-6 w-2/3" />
      <Skeleton className="h-32 w-full" />
    </SkeletonStatus>
  ) : <FormViewSheet surface={surface} groupLayout={groupLayout} beforeBody={typeof props.beforeBody === "function" ? props.beforeBody(recordToolbarContext) : props.beforeBody} {...lineProps} />;
  const hasRail = surface.railGroups.length > 0;
  const sheetContent = <div className="@container w-full">
    <div className={cn("grid gap-6", hasRail && "@min-[52rem]:grid-cols-[minmax(0,1fr)_14rem]")}>
      <div className="min-w-0">
        {sheetBody}
        {!awaitingRecord && formExtras ? <div className="pt-2">{formExtras(recordToolbarContext)}</div> : null}
      </div>
      <FormViewRail surface={surface} />
    </div>
  </div>;
  const sheet = recordChromeContext
    ? <RecordChromeProvider value={recordChromeContext}>{sheetContent}</RecordChromeProvider>
    : sheetContent;
  const recordExtrasPanel =
    !awaitingRecord && recordPanelContext && recordExtras && !fillActive ? (
      <div className={cn(FORM_VIEW_COLUMN_CLASS, "pb-12")}>
        {recordExtras(recordPanelContext)}
      </div>
    ) : null;
  const paneStrip = tabbed ? <FormPaneStrip panes={panes} value={activeRecordTab} onChange={setActiveRecordTab} />
    : lonePane ? <SectionHeading label={resolveTabLabel(lonePane.label, i18n)} count={lonePane.badge}
    className="border-b border-border-subtle pb-1" /> : null;
  const paneContent = (pane: FormViewPane): React.ReactNode => {
    if (awaitingRecord || recordTabPending) return null;
    const active = activeRecordTab === pane.id;
    if (pane.id === surface.linesPane) return <FormViewLines surface={surface} {...lineProps} />;
    const paneSection = surface.paneSections.find((section) => section.pane === pane.id);
    if (paneSection) return <FormViewPaneGroup surface={surface} section={paneSection} />;
    const tab = recordTabById.get(pane.id);
    // Only the active pane, or one asked to stay mounted, has content: the strip's own selection
    // can trail the record's for a render, and an inactive pane must not mount meanwhile.
    if (!tab || !recordPanelContext || (!active && !tab.keepMounted)) return null;
    return tab.render({ ...recordPanelContext, active });
  };
  // Every pane reads the record the way the sheet's sections do.
  const renderPane = (pane: FormViewPane) => {
    const content = paneContent(pane);
    return content != null && recordChromeContext
      ? <RecordChromeProvider value={recordChromeContext}>{content}</RecordChromeProvider>
      : content;
  };
  // Every pane is a panel of the form's one Tabs root, keyed by its id, however many panes there are:
  // a pane coming or going never rebuilds another. Tabbed, a panel is labelled by its tab; a lone pane
  // has no tab, so its panel renders the plain region beneath the sheet, under the pane's heading.
  const paneRegions = panes.map((pane) => {
    const paneClass = fullBleed(pane) ? "flex min-h-0 flex-1 flex-col overflow-hidden pt-0" : cn(FORM_VIEW_COLUMN_CLASS, "pt-3 pb-12");
    // The lines pane stays mounted so its draft rows and their errors survive switching panes.
    const keepMounted = pane.id === surface.linesPane || recordTabById.get(pane.id)?.keepMounted;
    return <Tabs.Panel key={pane.id} value={pane.id} keepMounted={keepMounted} className={paneClass}
      render={tabbed ? undefined : ({ ref, children }) => <div ref={ref} className={paneClass}>{children}</div>}>
      <ControlBandProvider host={undefined}>{renderPane(pane)}</ControlBandProvider>
    </Tabs.Panel>;
  });
  const formTitle = awaitingRecord ? undefined : typeof title === "function" ? title(recordToolbarContext) : title;
  const formEyebrow = awaitingRecord ? undefined : typeof eyebrow === "function" ? eyebrow(recordToolbarContext) : eyebrow;
  const headerExtra = awaitingRecord ? undefined : headerExtras?.(recordToolbarContext);
  // A declared context line replaces the generic subtitle even when it says nothing for this record.
  const headerContextLine = awaitingRecord ? undefined : contextLine ? (contextLine(recordToolbarContext) ?? <></>) : undefined;
  const recordHeader = (compact = false) => {
    const header = <FormViewRecordHeader surface={surface} compact={compact} awaiting={awaitingRecord} title={formTitle}
      density={compact ? "compact" : headerDensity} eyebrow={formEyebrow} extra={headerExtra} contextLine={headerContextLine} />;
    return recordChromeContext
      ? <RecordChromeProvider value={recordChromeContext}>{header}</RecordChromeProvider>
      : header;
  };

  const handleFormKeyDown = (event: React.KeyboardEvent<HTMLFormElement>) => {
    const titleEditor = event.target instanceof HTMLTextAreaElement
      && event.target.dataset.formTitle === "true";
    if (
      (!isCreate && !titleEditor) ||
      event.key !== "Enter" ||
      event.defaultPrevented ||
      event.nativeEvent.isComposing ||
      (!titleEditor && (!(event.target instanceof HTMLInputElement) || event.target.type !== "text"))
    ) {
      return;
    }
    event.preventDefault();
    void submitForm();
  };
  // Contributed band buttons render inside the action bar, before its overflow menu:
  // the menu is the band's last verb control whatever contributes a button.
  const contributedBandVerbs = !awaitingRecord && !readOnly && recordChromeContext && primaryRecordActions.length > 0
    ? <ContainerOutlet entries={primaryRecordActions} /> : null;
  const rawControlBand = readOnly && props.hideRecordChrome && !toolbarStartNode && !toolbar ? null : (
    <CommandBand
      className={formIsDirty ? dirtyControlBandClassName : undefined}
      editable={formTakesEdits}
      verbs={<>
        {toolbarStartNode}
        <SaveDiscardActions
          isDirty={formIsDirty}
          alwaysShowSave={isCreate}
          saveIntent={isCreate ? "create" : "save"}
          saveLabel={submitLabel}
          pending={pending}
          saveDisabled={formReadOnly || previewBlocked}
          onDiscard={discardChanges}
          onSave={() => { void submitForm(); }}
        />
        <span ref={setToolbarHost} className="contents" />
        {!isCreate && !awaitingRecord && (
          availableDeclaredActions.length > 0 ||
          availableGenericActions.length > 0 ||
          visibleDeleteAction !== undefined ||
          (!readOnly && menuRecordActions.length > 0)
        ) ? (
          <RecordActionBar
            record={displayRecord ?? null}
            actions={availableDeclaredActions}
            genericActions={availableGenericActions}
            applyPatch={applyPatch}
            reload={reload}
            deleteAction={visibleDeleteAction}
            contributedActions={
              !readOnly && recordChromeContext && menuRecordActions.length > 0 ? (
                <ContainerOutlet entries={menuRecordActions} />
              ) : undefined
            }
            contributedVerbs={contributedBandVerbs ?? undefined}
            blocked={actionsBlocked}
            menuTrigger="icon"
            fillBand
          />
        ) : contributedBandVerbs}
      </>}
      chrome={recordChromeContext && !props.hideRecordChrome ? recordChromeContext : null}
      end={toolbar}
    />
  );
  const controlBand = recordChromeContext
    ? <RecordChromeProvider value={recordChromeContext}>{rawControlBand}</RecordChromeProvider> : rawControlBand;

  const errorBanners = <>
    {loadError ? <ErrorBanner title={t("form.loadFailed")}
      description={errorMessage(loadError, t("form.loadFailed"))}
      actions={<Button type="button" size="sm" disabled={loading} onClick={() => void reload()}>{t("collection.retry")}</Button>} /> : null}
    <ErrorBanner
      {...saveBanner}
      // A spent key is told in the form's own words, true however the person got here (a different
      // record after a discard, or the same one corrected after a lost answer); it offers nothing to
      // undo, since saving again is the person's call.
      messages={saveKeyConflict ? [t("form.createdEarlier")] : saveErrors}
      title={t(saveConflict ? "form.saveConflict" : saveKeyConflict ? "form.createdEarlierTitle" : "form.saveFailed")}
      actions={saveConflict ? (
        <Button type="button" variant="secondary" size="sm" onClick={() => { discardChanges(); reload(); }}>
          {t("form.reloadSaved")}
        </Button>
      ) : undefined}
    />
  </>;

  // One Tabs root, with or without a strip, is the record's sheet background around the form and
  // its panes: panes coming, going or switching never remount the form, and keep-mounted panes
  // keep their drafts.
  const rootClass = cn("bg-sheet",
    fillActive ? "flex h-full min-h-0 flex-col" : workspace ? "h-full min-h-0 overflow-auto" : "min-h-full",
    className);
  return <Tabs value={activeRecordTab ?? null} onValueChange={setActiveRecordTab} variant="card" className={rootClass}>
    <form
      className={fillActive ? "contents" : undefined}
      onKeyDown={handleFormKeyDown}
      onSubmit={(event) => {
        void submitForm(event);
      }}
    >
      {controlBand}
      {workspace ? (
        <div className="sticky top-0 z-10 flex-none border-b border-border-subtle bg-sheet px-4 py-3">
          {recordHeader(true)}
          {errorBanners}
        </div>
      ) : null}
      <div className={fillActive ? "max-h-[50%] min-h-0 flex-none overflow-auto" : undefined}>
        <div className={cn(FORM_VIEW_COLUMN_CLASS, "flex flex-col gap-6 pt-6", panes.length > 0 ? "pb-6" : "pb-12")}>
          {workspace ? null : <>{recordHeader()}{errorBanners}</>}
          {sheet}
        </div>
      </div>
    </form>
    {paneStrip ? <div className={cn(FORM_VIEW_COLUMN_CLASS, "flex-none")}>{paneStrip}</div> : null}
    {paneRegions}
    {recordExtrasPanel}
  </Tabs>;
}

/** Form panes share the app menu's measured overflow; the selected pane stays visible. */
function FormPaneStrip({ panes, value, onChange }: {
  panes: readonly FormViewPane[];
  value: string | undefined;
  onChange: (value: string) => void;
}): React.ReactElement {
  const t = useUiT();
  const { i18n } = useAppRuntime();
  const [containerRef, measurementRef, visible, overflow] = useOverflowCount(panes, panes.findIndex((pane) => pane.id === value));
  const styles = tabsVariants({ variant: "card" });
  const label = (pane: FormViewPane) => <>{renderGlyph(pane.icon)}{resolveTabLabel(pane.label, i18n)}
    {pane.badge != null ? <Tabs.Count>{pane.badge}</Tabs.Count> : null}</>;
  return <div ref={containerRef} className="relative min-w-0 overflow-hidden">
    <div ref={measurementRef} inert aria-hidden="true"
      className="pointer-events-none invisible absolute left-0 top-0 flex w-max">
      {panes.map((pane) => <span key={pane.id} className={styles.tab()}>{label(pane)}</span>)}
      <span className={styles.tab()}>{t("chrome.more")}{renderGlyph("chevron-down")}</span>
    </div>
    <Tabs.List>
      {visible.map((index) => {
        const pane = panes[index]!;
        return <Tabs.Tab key={pane.id} value={pane.id}>{label(pane)}</Tabs.Tab>;
      })}
      {overflow.length ? <DropdownMenu.Root modal={false}>
        <DropdownMenu.Trigger className={styles.tab({ className: "min-w-0" })} aria-label={t("form.moreSections")}>
          {t("chrome.more")}{renderGlyph("chevron-down")}
        </DropdownMenu.Trigger>
        <DropdownMenu.Portal>
          <DropdownMenu.Positioner side="bottom" align="end" sideOffset={4}>
            <DropdownMenu.Content>
              {overflow.map((index) => {
                const pane = panes[index]!;
                return <DropdownMenu.Item key={pane.id} onClick={() => onChange(pane.id)}>{label(pane)}</DropdownMenu.Item>;
              })}
            </DropdownMenu.Content>
          </DropdownMenu.Positioner>
        </DropdownMenu.Portal>
      </DropdownMenu.Root> : null}
    </Tabs.List>
  </div>;
}

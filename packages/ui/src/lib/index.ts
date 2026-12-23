// Styling foundation: the one class-merge config, the `cn` helper, and the
// `tv` recipe factory every component recipe is built on.

export { cn } from "./cn";
export { formatNumber, numberFormatter, type NumberInput } from "./format-number";
export { appLabelTitle, titleCase } from "./titleCase";
export { optionGroups } from "./option-groups";
export { rowValueAtPath } from "@angee/metadata";
export { isLabelKey, modelDisplayLabel, resolveLabelKey, statusLabel, type LabelKey, type LabelKeyResolver } from "./labels";
export { tv, recipeAxes, type VariantProps } from "./variants";
export { ANGEE_TW_MERGE_CONFIG } from "./tailwind-merge-config";
export {
  TONES,
  isTone,
  isFeedbackIntent,
  FILLS,
  toneFill,
  toneClass,
  INTENT_GLYPHS,
  FEEDBACK_INTENTS,
  stateToneFromValue,
  type Tone,
  type Fill,
  type FeedbackIntent,
  type ToneValueBuckets,
} from "./tones";
export { useRender } from "./slot";
export { useLatestRef } from "./use-latest-ref";
export { useDebouncedText } from "./use-debounced-text";
export { LARGE_VIEWPORT_QUERY, useMediaQuery } from "./use-media-query";
export * from "./color-scheme";
export { useContainerQuery } from "./use-container-query";
export { createClientKey } from "./client-key";
export {
  DraftScopeProvider,
  useDraftScope,
  useIdempotencyDraftOwner,
  useIdempotencyKeys,
  useIdempotencyKeyState,
  type IdempotencyKeys,
  type IdempotencyKeyState,
} from "./idempotency-key";
export type {
  UseRenderComponentProps,
  UseRenderRenderProp,
} from "./slot";
export { ContainerOutlet, containerContents, containerHasContent } from "./container-outlet";
export {
  DND_MIME,
  writeDndPayload,
  readDndPayload,
  dragHasAcceptedType,
  dragHasFiles,
  useDndKitSensors,
  useDraggable,
  dragSourceProps,
  useDropTarget,
  useFileDropTarget,
  type DndPayload,
  type DragSourceProps,
  type UseDropTargetOptions,
  type UseFileDropTargetOptions,
} from "./dnd";
export { InAppLinkProvider, hrefLocation, routerNavigator, routerPreloader, useInAppLink, useInAppNavigator, type InAppLinkHandlers, type InAppNavigator, type InAppPreloader } from "./in-app-link";
export { EMPTY_VALUE } from "./empty-value";

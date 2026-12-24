import * as React from "react";
import { Switch as BaseSwitch } from "@base-ui/react/switch";
import type {
  SwitchRootProps as BaseSwitchRootProps,
  SwitchThumbProps as BaseSwitchThumbProps,
} from "@base-ui/react/switch";

import { tv, type VariantProps } from "../lib/variants";
import { useDisabledReason } from "./disabled-reason";
import { textRoleVariants } from "./text";
import { widgetControlPresentationProps, type WidgetControlSurfaceProps } from "./widget-control";

/**
 * @kind token
 */
export const switchVariants = tv({
  slots: {
    root: "relative inline-flex shrink-0 cursor-pointer items-center rounded-full bg-border-strong outline-none transition-colors focus-visible:focus-ring data-[checked]:bg-brand data-[disabled]:cursor-not-allowed data-[disabled]:opacity-60",
    thumb:
      "pointer-events-none block translate-x-0.5 rounded-full bg-sheet shadow-sm transition-transform data-[checked]:translate-x-4",
    row: "flex items-center justify-between gap-3",
    rowText: "min-w-0 space-y-0.5",
    label: "text-13 font-medium text-fg",
    description: textRoleVariants({ role: "caption" }),
  },
  variants: {
    size: {
      sm: {
        root: "h-5 w-9",
        thumb: "size-4",
      },
      md: {
        root: "h-6 w-10",
        thumb: "size-5",
      },
    },
    /** A row framed on its own, or flush inside a host that already frames it. */
    frame: {
      inset: { row: "rounded-6 border border-border-subtle bg-sheet px-3 py-2" },
      flush: {},
    },
  },
  defaultVariants: {
    size: "sm",
    frame: "inset",
  },
});

type SwitchRecipeProps = VariantProps<typeof switchVariants>;

export type SwitchRootProps = Omit<BaseSwitchRootProps, "className"> &
  Pick<SwitchRecipeProps, "size"> & Pick<WidgetControlSurfaceProps, "presentation"> & {
    className?: string;
  };

/**
 * @owner Switch
 */
export const SwitchRoot = React.forwardRef<HTMLElement, SwitchRootProps>(
  function SwitchRoot({ className, size = "sm", presentation, ...props }, ref) {
    const styles = switchVariants({ size, ...widgetControlPresentationProps(presentation) });
    return (
      <BaseSwitch.Root
        ref={ref}
        className={styles.root({ className })}
        {...props}
      />
    );
  },
);
SwitchRoot.displayName = "SwitchRoot";

export type SwitchThumbProps = Omit<BaseSwitchThumbProps, "className"> &
  Pick<SwitchRecipeProps, "size"> & {
    className?: string;
  };

/**
 * @owner Switch
 */
export const SwitchThumb = React.forwardRef<
  HTMLSpanElement,
  SwitchThumbProps
>(function SwitchThumb({ className, size = "sm", ...props }, ref) {
  const styles = switchVariants({ size });
  return (
    <BaseSwitch.Thumb
      ref={ref}
      className={styles.thumb({ className })}
      {...props}
    />
  );
});
SwitchThumb.displayName = "SwitchThumb";

export type SwitchProps = Omit<SwitchRootProps, "children"> & {
  thumbClassName?: string;
  /**
   * Why the switch cannot change; a reason disables it (null, false and "" are no
   * reason), as `Checkbox.disabledReason` does a box. The reason is the switch's
   * tooltip and its accessible description, and the switch stays focusable so
   * keyboard users reach it; a click, Space or Enter changes nothing, and the switch
   * swallows Space so it does not scroll the page. A switch given this prop, even with
   * no reason, keeps one element tree as its reason comes and goes.
   */
  disabledReason?: React.ReactNode;
};

/**
 * @kind primitive
 */
export const Switch = React.forwardRef<HTMLElement, SwitchProps>(
  function Switch(props, ref) {
    const {
      size: sizeProp = "sm", presentation, thumbClassName, disabled, disabledReason,
      "aria-describedby": describedBy, ...rest
    } = props;
    const size = widgetControlPresentationProps(presentation).size ?? sizeProp;
    const explained = useDisabledReason("disabledReason" in props, disabledReason, describedBy);
    const { reason } = explained;
    // Base UI skips a disabled switch's key handlers, so a switch a reason keeps focusable
    // swallows Space itself, which would scroll the page; its capture handler still runs.
    const swallowSpace: SwitchProps["onKeyDownCapture"] = (event) => {
      rest.onKeyDownCapture?.(event);
      if (event.key === " ") event.preventDefault();
    };
    return explained.explain(
      <SwitchRoot
        ref={ref}
        size={size}
        presentation={presentation}
        aria-describedby={explained.describedBy}
        {...rest}
        // Base UI ignores a disabled switch's activation and marks it `aria-disabled`; a
        // reason keeps it in the tab order, where Base UI would take it out.
        disabled={disabled || reason !== null}
        {...(reason === null ? {} : { tabIndex: rest.tabIndex ?? 0, onKeyDownCapture: swallowSpace })}
      >
        <SwitchThumb size={size} className={thumbClassName} />
      </SwitchRoot>,
    );
  },
);
Switch.displayName = "Switch";

export type SwitchRowProps = Omit<SwitchProps, "className"> & Pick<SwitchRecipeProps, "frame"> & {
  label: React.ReactNode;
  /** A line under the label; the switch's accessible description, before any reason. */
  description?: React.ReactNode;
  className?: string;
  switchClassName?: string;
};

/**
 * @owner Switch
 */
export const SwitchRow = React.forwardRef<HTMLElement, SwitchRowProps>(
  function SwitchRow(
    { label, description, className, switchClassName, frame, "aria-describedby": describedBy, ...props },
    ref,
  ) {
    const styles = switchVariants({ frame });
    const descriptionId = React.useId();
    return (
      <label className={styles.row({ className })}>
        <span className={styles.rowText()}>
          <span className={styles.label()}>{label}</span>
          {description ? (
            <span id={descriptionId} className={styles.description()}>{description}</span>
          ) : null}
        </span>
        <Switch
          ref={ref}
          className={switchClassName}
          aria-describedby={[describedBy, description ? descriptionId : null].filter(Boolean).join(" ") || undefined}
          {...props}
        />
      </label>
    );
  },
);
SwitchRow.displayName = "SwitchRow";

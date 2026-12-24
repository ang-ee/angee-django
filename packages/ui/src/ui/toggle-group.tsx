import * as React from "react";
import {
  ToggleGroup as BaseToggleGroup,
  type ToggleGroupChangeEventDetails,
  type ToggleGroupProps as BaseToggleGroupProps,
} from "@base-ui/react/toggle-group";

import { tv, type VariantProps } from "../lib/variants";
import { useDisabledReason } from "./disabled-reason";
import { Toggle, type ToggleProps } from "./toggle";

/**
 * @kind token
 */
export const toggleGroupVariants = tv({
  slots: {
    root:
      "inline-flex min-w-0 items-center data-[orientation=vertical]:flex-col data-[orientation=vertical]:items-stretch",
    item:
      "min-w-0 text-fg-muted hover:text-fg disabled:opacity-50 aria-disabled:cursor-not-allowed aria-disabled:opacity-50 data-[pressed]:text-fg",
  },
  variants: {
    variant: {
      pills: {
        root: "flex-wrap gap-1.5",
        item: "rounded-full border border-border-subtle bg-sheet px-3 data-[pressed]:border-brand data-[pressed]:bg-brand data-[pressed]:text-on-brand",
      },
      segmented: {
        root: "gap-0.5 rounded-6 border border-border-subtle bg-inset p-0.5",
        item: "rounded-6 border border-transparent data-[pressed]:bg-sheet data-[pressed]:shadow-xs",
      },
      toolbar: {
        root: "gap-0.5 rounded-6 bg-sheet/80 p-0.5",
        item: "rounded-6 data-[pressed]:bg-brand data-[pressed]:text-on-brand data-[pressed]:hover:bg-brand data-[pressed]:hover:text-on-brand",
      },
      card: {
        root: "gap-3",
        item: "rounded-6 text-fg hover:text-fg data-[pressed]:text-fg",
      },
    },
    size: {
      xs: {
        item: "h-5 px-1.5 text-2xs",
      },
      sm: {
        item: "h-6 px-2 text-2xs",
      },
      md: {
        item: "h-8 px-2.5 text-13",
      },
    },
  },
  defaultVariants: {
    variant: "segmented",
    size: "sm",
  },
});

type ToggleGroupRecipeProps = VariantProps<typeof toggleGroupVariants>;

export type ToggleGroupVariant = NonNullable<
  ToggleGroupRecipeProps["variant"]
>;
export type ToggleGroupSize = NonNullable<ToggleGroupRecipeProps["size"]>;

type ToggleGroupContextValue = {
  variant: ToggleGroupVariant;
  size: ToggleGroupSize;
};

const ToggleGroupContext = React.createContext<ToggleGroupContextValue>({
  variant: "segmented",
  size: "sm",
});

export type ToggleGroupRootProps = Omit<
  BaseToggleGroupProps<string>,
  "className"
> &
  ToggleGroupRecipeProps & {
    className?: string;
  };

/**
 * @owner ToggleGroup
 */
export const ToggleGroupRoot = React.forwardRef<
  HTMLDivElement,
  ToggleGroupRootProps
>(function ToggleGroupRoot(
  { className, variant = "segmented", size = "sm", ...props },
  ref,
) {
  const styles = toggleGroupVariants({ variant, size });
  const contextValue = React.useMemo(
    () => ({ variant, size }),
    [variant, size],
  );
  return (
    <ToggleGroupContext.Provider value={contextValue}>
      <BaseToggleGroup
        ref={ref}
        className={styles.root({ className })}
        {...props}
      />
    </ToggleGroupContext.Provider>
  );
});
ToggleGroupRoot.displayName = "ToggleGroupRoot";

export type ToggleGroupItemProps = Omit<
  ToggleProps,
  "className" | "variant" | "size"
> &
  ToggleGroupRecipeProps & {
    className?: string;
  };

/**
 * @owner ToggleGroup
 */
export const ToggleGroupItem = React.forwardRef<
  HTMLButtonElement,
  ToggleGroupItemProps
>(function ToggleGroupItem({ className, variant, size, ...props }, ref) {
  const context = React.useContext(ToggleGroupContext);
  const resolvedVariant = variant ?? context.variant;
  const resolvedSize = size ?? context.size;
  const styles = toggleGroupVariants({
    variant: resolvedVariant,
    size: resolvedSize,
  });
  return (
    <Toggle
      ref={ref}
      variant="ghost"
      size="sm"
      className={styles.item({ className })}
      {...props}
    />
  );
});
ToggleGroupItem.displayName = "ToggleGroupItem";

/**
 * @kind primitive
 */
export const ToggleGroup = Object.assign(ToggleGroupRoot, {
  Root: ToggleGroupRoot,
  Item: ToggleGroupItem,
});

export interface SegmentedControlOption<Value extends string = string> {
  value: Value;
  label: React.ReactNode;
  disabled?: boolean;
  title?: string;
  ariaLabel?: string;
}

export type SegmentedControlProps<Value extends string = string> = Omit<
  ToggleGroupRootProps,
  "children" | "defaultValue" | "multiple" | "onValueChange" | "value"
> & {
  options: readonly SegmentedControlOption<Value>[];
  /** The chosen option; without it the control keeps its own choice, from `defaultValue`. */
  value?: Value;
  defaultValue?: Value;
  onValueChange?: (
    value: Value,
    eventDetails: ToggleGroupChangeEventDetails,
  ) => void;
  /**
   * The item a caller focuses (a form's `controlRef`): the pressed item, else the
   * first item that is not disabled.
   */
  controlRef?: React.Ref<HTMLButtonElement>;
  /**
   * Why no option can be chosen; a reason disables the control (null, false and ""
   * are no reason), as `Checkbox.disabledReason` does a box, whatever `disabled` says.
   * The reason is the group's tooltip and each item's accessible description, and the
   * items stay in the tab order, marked `aria-disabled` (Base UI drops a natively
   * disabled toggle from the roving focus), so keyboard users reach it; choosing, by
   * click, Space or Enter, changes nothing. A control given this prop, even with no
   * reason, keeps one element tree as its reason comes and goes.
   */
  disabledReason?: React.ReactNode;
};

/**
 * @kind primitive
 */
export function SegmentedControl<Value extends string = string>(props: SegmentedControlProps<Value>) {
  const {
    options,
    value,
    defaultValue,
    onValueChange,
    controlRef,
    disabled,
    disabledReason: _disabledReason,
    "aria-describedby": _describedBy,
    ...rest
  } = props;
  const explained = useDisabledReason(props);
  const locked = explained.reason !== null;
  const [own, setOwn] = React.useState(defaultValue);
  const chosen = value === undefined ? own : value;
  function handleValueChange(
    nextValues: string[],
    eventDetails: ToggleGroupChangeEventDetails,
  ) {
    // An option is chosen, never cleared: pressing the chosen one again keeps it.
    const next = options.find((option) => option.value === nextValues.at(-1))?.value;
    if (locked || next === undefined) return;
    if (value === undefined) setOwn(next);
    onValueChange?.(next, eventDetails);
  }
  const pressed = options.findIndex((option) => option.value === chosen && !option.disabled);
  const focused = pressed >= 0 ? pressed : options.findIndex((option) => !option.disabled);

  return explained.explain(
    <ToggleGroupRoot
      value={chosen ? [chosen] : []}
      multiple={false}
      onValueChange={handleValueChange}
      aria-describedby={explained.describedBy}
      // A reason keeps the items reachable: no native `disabled`, which would drop them from the focus.
      disabled={locked ? false : disabled}
      {...rest}
    >
      {options.map((option, index) => (
        <ToggleGroupItem
          key={option.value}
          ref={index === focused ? controlRef : undefined}
          value={option.value}
          disabled={option.disabled}
          aria-disabled={locked || undefined}
          aria-describedby={locked ? explained.describedBy : undefined}
          title={option.title}
          aria-label={option.ariaLabel}
        >
          {option.label}
        </ToggleGroupItem>
      ))}
    </ToggleGroupRoot>,
  );
}

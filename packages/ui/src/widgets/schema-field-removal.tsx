import { createContext, useContext, type ReactElement, type ReactNode } from "react";

/** Asked before a schema field is removed; false keeps the field. ``path`` is the widget's own field path. */
export type ConfirmSchemaFieldRemoval = (name: string, path: string | undefined) => boolean | Promise<boolean>;

const SchemaFieldRemovalContext = createContext<ConfirmSchemaFieldRemoval | null>(null);

/**
 * Let a host confirm the removal of a field in any descendant `jsonSchemaFields`
 * editor, for example when other parts of the host read that field. Without a
 * provider a field is removed at once. Lives apart from the widget so a host
 * does not load the widget's chunk to provide it.
 * @kind null
 * @reason Provider infrastructure: schema field removal context.
 */
export function SchemaFieldRemovalProvider({ confirm, children }: {
  confirm: ConfirmSchemaFieldRemoval;
  children: ReactNode;
}): ReactElement {
  return <SchemaFieldRemovalContext.Provider value={confirm}>{children}</SchemaFieldRemovalContext.Provider>;
}

/**
 * @owner SchemaFieldRemovalProvider
 */
export function useSchemaFieldRemoval(): ConfirmSchemaFieldRemoval | null {
  return useContext(SchemaFieldRemovalContext);
}

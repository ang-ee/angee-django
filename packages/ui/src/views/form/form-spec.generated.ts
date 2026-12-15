/* Generated from src/angee/base/form_spec.py. Do not edit. */

export type FormSpecDocument = FormSpecWire & {
  type?: "object";
  [k: string]: unknown;
};
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "NonEmptyText".
 */
export type NonEmptyText = string;
export type PropertyOrder = NonEmptyText[];
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "JsonValue".
 */
export type JsonValue =
  | string
  | number
  | boolean
  | JsonValue[]
  | {
      [k: string]: JsonValue;
    }
  | null;
export type Options = Option[];
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "Filter".
 */
export type Filter = FilterGroup | FilterClause;
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "FieldType".
 */
export type FieldType = "string" | "integer" | "number" | "boolean" | "object" | "array" | "null";
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "NonNegativeInt".
 */
export type NonNegativeInt = number;

/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "Field".
 */
export interface FormSpecWire {
  title?: string;
  description?: NonEmptyText;
  readOnly?: boolean;
  propertyOrder?: PropertyOrder;
  widget?: NonEmptyText;
  label?: NonEmptyText;
  addLabel?: NonEmptyText;
  removeLabel?: NonEmptyText;
  placeholder?: NonEmptyText;
  hidden?: boolean;
  showWhen?: ShowWhen;
  layout?: "context" | "input";
  omittable?: boolean;
  presenceRequired?: boolean;
  defaultValue?: JsonValue;
  options?: Options;
  relation?: Relation;
  widgetOptions?: WidgetOptions;
  type?: FieldType | "any" | FieldType[];
  required?: string[];
  nullable?: boolean;
  minimum?: number;
  maximum?: number;
  default?: JsonValue;
  const?: JsonValue;
  format?: NonEmptyText;
  pattern?: string;
  enum?: JsonValue[];
  discriminator?: Discriminator;
  minLength?: NonNegativeInt;
  maxLength?: NonNegativeInt;
  minItems?: NonNegativeInt;
  maxItems?: NonNegativeInt;
  properties?: {
    [k: string]: FormSpecWire;
  };
  $defs?: {
    [k: string]: FormSpecWire;
  };
  definitions?: {
    [k: string]: FormSpecWire;
  };
  items?: FormSpecWire;
  if?: FormSpecWire;
  then?: FormSpecWire;
  else?: FormSpecWire;
  not?: FormSpecWire;
  oneOf?: FormSpecWire[];
  anyOf?: FormSpecWire[];
  allOf?: FormSpecWire[];
  $ref?: string;
  additionalProperties?: boolean | FormSpecWire;
  prefixItems?: FormSpecWire[];
}
/**
 * Show the field only while the sibling field holds one of the listed values.
 *
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "ShowWhen".
 */
export interface ShowWhen {
  field: NonEmptyText;
  /**
   * @minItems 1
   */
  in: [JsonValue, ...JsonValue[]];
}
/**
 * An option whose additional attributes carry JSON extension values.
 *
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "Option".
 */
export interface Option {
  value: JsonValue;
  label: NonEmptyText;
  disabled?: boolean;
  [k: string]: JsonValue | NonEmptyText | boolean | undefined;
}
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "Relation".
 */
export interface Relation {
  resource: NonEmptyText;
  permission?: string;
  labelField?: NonEmptyText;
  filters?: Filter[];
  create?: RelationCreate;
}
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "FilterGroup".
 */
export interface FilterGroup {
  operator: "and" | "or";
  key?: string;
  value: Filter[];
}
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "FilterClause".
 */
export interface FilterClause {
  operator:
    | "eq"
    | "ne"
    | "eqs"
    | "nes"
    | "lt"
    | "gt"
    | "lte"
    | "gte"
    | "in"
    | "nin"
    | "ina"
    | "nina"
    | "contains"
    | "ncontains"
    | "containss"
    | "ncontainss"
    | "between"
    | "nbetween"
    | "null"
    | "nnull"
    | "startswith"
    | "nstartswith"
    | "startswiths"
    | "nstartswiths"
    | "endswith"
    | "nendswith"
    | "endswiths"
    | "nendswiths";
  field: NonEmptyText;
  value?: JsonValue;
}
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "RelationCreate".
 */
export interface RelationCreate {
  resource: NonEmptyText;
  defaultValues?: {
    [k: string]: JsonValue;
  };
  actionLabel?: NonEmptyText;
  title?: NonEmptyText;
}
export interface WidgetOptions {
  [k: string]: JsonValue;
}
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "Discriminator".
 */
export interface Discriminator {
  propertyName: NonEmptyText;
}
/**
 * This interface was referenced by `undefined`'s JSON-Schema
 * via the `definition` "Annotations".
 */
export interface Annotations {
  title?: string;
  description?: NonEmptyText;
  readOnly?: boolean;
  propertyOrder?: PropertyOrder;
  widget?: NonEmptyText;
  label?: NonEmptyText;
  addLabel?: NonEmptyText;
  removeLabel?: NonEmptyText;
  placeholder?: NonEmptyText;
  hidden?: boolean;
  showWhen?: ShowWhen;
  layout?: "context" | "input";
  omittable?: boolean;
  presenceRequired?: boolean;
  defaultValue?: JsonValue;
  options?: Options;
  relation?: Relation;
  widgetOptions?: WidgetOptions;
  [k: string]: unknown;
}

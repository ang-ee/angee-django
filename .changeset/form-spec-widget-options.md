---
"@angee/ui": minor
---

FormSpec fields carry `widgetOptions` to the widget as `field.widgetOptions`. `jsonSchemaFields` reads `valueField`
to show and edit a sibling object of per-field values (a fallback answer) beside each field, in its JSON view, with a
validity line; `SchemaFieldRemovalProvider` lets a host confirm a field's removal. The object widget passes `row` and
`onRowChange` to its children so sibling writes compose.

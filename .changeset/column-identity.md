---
"@angee/ui": minor
---

Resolve a column's table identity in one place: `columnId(column)`, its `id` else its `field`, and `resolvedColumns(columns)`, which every table definition, visibility and selection read goes through. Two columns of one identity, which would share their visibility, sizing and sorting state, are refused in development.

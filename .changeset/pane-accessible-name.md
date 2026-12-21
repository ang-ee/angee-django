---
"@angee/ui": minor
---

`PaneRow` and `PaneLabel` take `aria-label`. A named `PaneRow` is a `group` of that name
holding its control, leading control and verb, so the row is found by role
(`getByRole("group", { name })`); its control keeps the name its content gives it. A named
`PaneLabel` names its list item (`getByRole("listitem", { name })`). Without the prop, or with
an empty one, both render as before. A pane that wrapped a row in its own
`<span role="group" aria-label>` passes the name to the row instead.

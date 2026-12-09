---
"@angee/ui": minor
---

`GraphView` nodes take `icon` (a registry name, drawn in a 28px tile before the title). Nodes are 12px-radius cards
with 14px padding, a 14px title and an 11px key; selection is a 2px brand border. Ports are 10px with a 2px border,
centred on the node edge, on 26px outcome rows. The dot grid is 16px and React Flow's attribution is hidden.
Zoom out, the zoom level, zoom in and Fit are one floating group at the bottom left; `actions` adds a second group
beside it. The initial view shows the whole graph when it fits at `initialView.minZoom`, else starts the flow axis
at the anchor. `GraphEditor` moves Tidy (was Auto-layout) and Delete (shown only while something deletable is
selected) into that floating group, takes `leadingActions` and `trailingActions`, draws links 1.5px wide and
defaults nodes to 200x104.

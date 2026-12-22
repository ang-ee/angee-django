"""Settings contributed by decisions: its kinds, and the generic record attention and related counts it supplies."""

SETTINGS = {
    # How each decision kind reads on a card, in the inbox and on the timeline: the kind exactly as its asker
    # asks it, mapped to {"label": ..., "description": ...} (``DecisionKind``). An asking addon adds its own kinds
    # with "ANGEE_DECISIONS_KINDS:append" (README, "Kinds"); a kind nobody declares reads as its key.
    # Checked at start-up (decisions.E005).
    "ANGEE_DECISIONS_KINDS": {},
    "ANGEE_GRAPHQL_RESOURCE_FILTERS:append": ["angee.decisions.attention.resource_filters"],
    "ANGEE_GRAPHQL_RELATED_COUNTS:append": ["angee.decisions.schema.related_counts"],
    "ANGEE_TIMELINE_KINDS:append": ["angee.decisions.timeline.timeline_kinds"],
}

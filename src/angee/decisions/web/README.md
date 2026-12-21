# Decisions web

`DecisionCard` shows the question, concerned record links, context, proposal
alternatives and their changes. One alternative uses radio buttons; a proposal
with `multiple` uses checkboxes. The card submits chosen keys and the observed
revision and `values={record_public_id: {field: value}}` through the decision mutation.
A closed card names the reviewer, answer time, selected alternatives, supplied
values from `verdict_values` and selected item counts from `verdict_items`.
On a successful Decide, a readable returned answer updates its exact query
cache entry, so the card closes before related reads finish. An unreadable
answer leaves Confirm locked at the submitted revision until the card receives
a newer state. A later read at the same or a newer revision supplies the
authoritative card state. Only a locally accepted answer moves focus to the
closed summary.

The inbox uses the resource owner's list, filter and routing components.
A dependent adds controls to its toolbar through `decisions.inbox#toolbar` and
narrows it through `decisions.inbox#scope`: each child is a `DecisionInboxScope`
returning a filter for the page's route search, or nothing. The inbox combines
those filters into its list's base filter, beneath the presets and the filter
box, so a menu that mounts the inbox in another app is narrowed too. A toolbar
control sets the search key a scope reads.
The workflow owner's `RecordTimeline` embeds the same card beside a record or
record set. Askers contribute origin information through `decisions#origin`.

`decisionFieldMarks` supplies the form bridge's unconfirmed marks from open
questions' alternative field writes.
`attentionColumn()` combines the derived open-decision fact with the row's tags
whose vocabulary records set `attention`; it resolves every badge through the
composed `statusTones` owner. `openDecisionFilter` filters the decision fact
without requesting a count query.
A free correction is a direct record edit followed by choosing an alternative
without actions. A field action is `{}`, `{"set": value}`, or `{"choose": {}}`.
Selecting an alternative with `choose` reveals that model field's standard widget
through `@angee/ui`'s `FieldDescriptorControl`: form metadata defaults resolve
scalars and `RelationFieldWidget` supplies server search and metadata-backed inline
create. `choose.filter` optionally supplies a Hasura condition, such as
`{"name": {"_neq": "Hidden"}}`, combined with the picker's search. Inline create
saves immediately and selects the new public id. Many-to-many answers use lists
of related public ids; an empty list clears the relation. Confirm requires a supplied
value for every selected `choose` field; field metadata owns null/blank validity. Changing
the revision clears keys, values and selected items. Decisions supplies no separate answer form.

An alternative that offers `items` says how many; once chosen, its items follow the
alternatives as a group of checkboxes with a "Select all" box, and the card submits
`items={alternative_key: [item_key, ...]}` in authored order, an empty list when none
is selected. A record item reads as its record's link, a typed item as its label. An
item the reader may not read arrives as its key alone (`Decision.proposal_for`): the card
shows it as an item they cannot see, and its checkbox stays disabled with the reason.
A closed card names how many items each chosen alternative kept, and the decision's
page lists them with the selected ones marked.

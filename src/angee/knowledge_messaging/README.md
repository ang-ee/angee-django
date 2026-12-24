# Knowledge and messaging

Comments on knowledge pages, and a record's bound pages shown as dated notes.
Neither addon depends on the other: knowledge keeps vaults and pages without
messaging, and messaging threads any record that opts in. A host that wants
people to discuss pages composes this bridge.

## Comments on pages

The bridge gives `knowledge.Page` messaging's `ThreadedModelMixin` (`models.Page`):
each page keeps one comment thread, shown in the record's Comments pane. The
page's own permissions admit it: `read` reads the thread, `comment` posts and
`write` moderates. `permissions.extends.zed` lends those to the thread, its
messages, parts, reactions, recipients, edges, followers and source links,
through the thread's `parent`. A trashed page withholds its thread as it
withholds itself, from all but its managers, and restoring it brings the thread
back. A markdown page shares its page's thread: `knowledge.Page` is the topmost
REBAC-typed model of its family.

Knowledge stored page comments in messaging's tables before this bridge existed,
so an existing deployment keeps them: enable the bridge with knowledge and
messaging, and no data moves.

## Notes on a record

For dated, role-scoped notes, use `RecordNotesStream({ target, role, vault,
heading, composer })` from `@angee/knowledge-messaging` in a record section or
`recordNotesTab({ label, role, vault, heading, composer, sequence, when })` as
an aside child; the tab shows where knowledge's Pages group does. `vault` is the
public vault id. The stream reads page content through knowledge's binding
query, renders it with messaging's `RecordThreadStream`, and offers its inline
composer only when the record can be bound and that vault projects `write`.
Knowledge's `RecordBindingManager.create_note` creates each note.

# Parties and knowledge

A person's pages in the people vault: a folder page per person, and the notes a
source writes about them. Neither addon depends on the other: knowledge binds
pages to any record, a party among them, without this addon, and parties keeps
its people without knowledge. A host that keeps pages about people composes this
bridge.

## The people vault

This addon's install tier provisions the unowned people vault
(`parties_knowledge.vault_people`, `PEOPLE_VAULT`). Platform administrators manage it. Its ordinary
record grants are `viewer`, `commenter`, `editor` and `manager`, delegated through
`share`. The interim policy has no global contact or vault roles, so install
resources add no such role grants. Record bindings inherit their page or vault
root; a party link by itself does not grant access.

A person's pages sit in a folder page bound to their party under the `folder`
role (`party.folder_page(vault=, title=)`); people add pages below it with the
page tree's own create-under. **Whoever can read the people vault reads every
person's pages, including the pages of people they cannot read in parties**, and
whoever can write it writes them; finer control between readers is a later
version, by ruling. By default those readers are platform admins and the
holders of parties' roles. A binding places a page on the person's record, in its Pages
group under the page's own title, and grants nothing. The verb locks the party
first, so two requests make one folder. A person makes it by the vault's own
permissions (the folder page and its binding are writes in the vault); an import,
in a system context, makes it as system work (`PageManager.create_in` without an
actor). After a merge the survivor holds both folders: the oldest is its folder,
no third is made, and nothing is lost.

An importer writes a source's text about a person with
`party.write_sourced_page(vault=, role=, folder_title=, title=, body=, written=)`.
The note is the person's page bound under `role`,
the consumer's name for that text (`remember`, say): a slug, stripped, and
never knowledge's own `related` or `folder`. It is found by that binding, the
oldest live one, so a person may rename or move it and it stays the source's;
after a merge the survivor's oldest is it and none is made. Only a new note
takes `title`, under the person's folder: a title is unique in its vault and a
taken one refuses the note, saying so, so a consumer names it with the person's
name, the text's subject and, to stay unique among namesakes, the person's
public id (`Ada Example: remember (pty_…)`); staff may rename it afterwards. The
importer passes the text it last wrote there (a directory mapping reads it from
its link with `DirectoryMapping.applied`). The same text writes nothing. A
changed text replaces a note that still holds what the source last wrote,
compare-and-set on its body hash. A note a person has edited since is never
written over: the newer text is appended below their text, quoted under the
line "Newer text from the source, not written over this page's edits:", for them
to take or leave, and the source's record history keeps it too. A note stays
when the mapping or the link goes; unbinding it from the person in the Pages
group detaches it, and the next changed text makes a new note. Integrate's
record conflicts are not used for this: on a pull-only stream a conflict
resolves only by keeping the source's side, whose re-application would find the
edit again, and it would mark the person's whole contact failed.

## Upgrading from knowledge's people vault

Knowledge provisioned the people vault before this addon did. An existing
deployment copies
[`compose_migrations/resources/rehome_people_vault.py`](compose_migrations/resources/rehome_people_vault.py)
into its `runtime/resources/migrations/`, pins its placeholder dependency and
migrates before the next resources load, so the ledger row moves with the seed
and no second people vault is made.

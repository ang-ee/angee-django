# Notion connections

Install `angee.knowledge_integrate_notion` in the project's `INSTALLED_APPS`.
Open **Integrations → Notion**, create a connection, save it and choose
**Connect**: Notion's sign-in page opens, you pick the workspace pages to share,
and Notion returns to the connection with its OAuth credential attached. Connect
uses the `notion` OAuth registration this addon installs. The deployment
supplies a Notion [public integration](https://developers.notion.com/docs/authorization)'s
client id and secret once, on **Integrations → OAuth providers → Notion** or
through `ANGEE_INTEGRATE_OAUTH_CLIENTS`, and registers
`<console origin>/integrate/oauth/callback` as its redirect URI. Connect stays
hidden until that registration has a client id; Notion's exchange also needs
the secret. Integrate keeps one Notion grant per user: a user's later Connect
attaches that grant instead of opening Notion again, so share further pages with
the integration in Notion rather than connecting a second time.

An internal integration's **API token** remains an alternative: create or select
it in the credential picker instead. Credentials are encrypted and managed by
`angee.integrate`; the Notion addon stores no token of its own.

Use the inherited **Resume** and **Test connection** actions on a saved
connection. Credential attachment and Resume validate the token through Notion's
[`GET /v1/users/me`](https://developers.notion.com/reference/get-self) endpoint
using the integration owner's discovery lifecycle and HTTP transport. That
answer is the token's bot user, which names its workspace (`bot.workspace_id`).
The connection keeps the workspace its first discovery read: a token or grant of
another workspace fails discovery with "This connection belongs to another
Notion workspace; create a separate connection.", and its imported pages, cursor
and links stay as they were. An answer that names no workspace is refused. A
connection discovered before it kept a workspace is checked against the
workspace its Notion account was authorized for, which Notion's OAuth token
answer names and Connect keeps on the account. Only a connection with no such
account, one made with an API token, trusts the workspace its next discovery
reads, and records it. Give an internal Notion connection read-content
capability and access to the pages that will be imported.

Use **Sync now** to import the pages shared with that token into the connection's
private Knowledge vault. Connected, discovered bridges also use Integrate's
normal polling schedule. The form exposes the destination vault, shared sync
status, and the Streams panel for record-level issues and retries.

The bridge combines Notion search with data-source queries, imports database rows
as pages and data sources as folders, and attaches hierarchy after the identities
exist. Knowledge shows the Notion database schema and its paged child rows on the
existing data-source page. A row page shows its Notion properties beside its
Markdown, including properties that are absent from the current source schema. Knowledge owns page creation, permissions, body history, hashing and
backlinks. Integrate owns resumable cursors, source identity, retries and conflict
resolution; rerunning the sync updates the same pages.

After the first inventory, ordinary polls query data sources with a
[`last_edited_time` filter](https://developers.notion.com/reference/filter-data-source-entries)
and ascending timestamp sort. The retained cursor re-reads the entire boundary
minute, including equal timestamps, and keeps that boundary fixed across all
pages of a pass. Full inventories run once per `SyncStream.reconcile_interval`,
defaulting to one day to bound discovery/deletion delay without re-listing large
workspaces on every poll. Both mapped streams and the Knowledge pages stream use
this cadence. A long inventory resumes its committed cursor across cycles.
If the interval elapses during a delta, the next pass starts the inventory.
Notion declares `reconciles_on_pull`: its cursor owns native pagination and the
driver commits inventory completion with the final page.

Search supports timestamp sorting but no edited-since filter: the pages stream
reads newest-first until it passes the overlap boundary. Its known data sources
use the same filtered queries as mappings. The daily inventory also discovers
newly shared older pages; search omission still never deletes imported Knowledge.
The local hierarchy/link pass reuses retained snapshots to resolve dependencies.

**Rewrite page links** is enabled by default. Links and page mentions whose
targets have been imported into this connection's vault use Knowledge's native
wikilinks, including backlinks. The final identity pass resolves forward links;
later imports and title changes refresh their destinations. Turn the option off
and sync to keep Notion destinations instead. Unimported targets, self references,
and block anchors retain their original URL. Original exports remain on the
source observation, and remapping follows the same local-edit conflict policy.

Content comes from Notion's native
[Markdown export](https://developers.notion.com/reference/retrieve-page-markdown).
The addon translates Notion's enhanced tags into ordinary Markdown for the shared
Knowledge renderer: references, media, embeds and link previews become links
(labelled by their kind when Notion exports no caption), toggles, columns and
meeting notes become readable sections, and tables become pipe tables. The
tab-indented children of toggle headings stay content, not code. Colors and
layout are omitted; the original export is retained on the source observation.
Fenced code remains literal. Embed placeholders in otherwise complete exports
become labeled links back to the Notion block; the bridge does not claim to
reproduce the embedded content. Media links keep Notion's own URL, so a
Notion-hosted file link expires as Notion's signed URLs do.
When Notion omits blocks from an export, the bridge follows the listed block
IDs within a bounded request and size budget. It places retrievable subtrees
only at their matching Markdown placeholders. A first import with remaining
omissions shows an incomplete-import notice and links to Notion, and its
source link retains a retryable issue. Incomplete refreshes preserve existing
bodies. Once Notion can return a complete document, the bridge applies it
through the usual local-edit conflict checks.

The database and row views use the last successfully applied source evidence.
A retained snapshot may be marked stale when a later revision is pending or
failed. Readers need access to both the Knowledge page and its source record.
The view shows unavailable or truncated values explicitly. Property views use
retained evidence, never fetch Notion on open, and show Notion-hosted files by
name because their download URLs expire. Knowledge edits and Markdown retain
their usual history and conflict checks.

This is a pull-only connection. Local edits become explicit conflicts; **Keep
remote** applies a fresh Notion read through the shared conflict action. No
changes are sent to Notion. Imported pages are retained if their source is
trashed or disappears from search, since Notion's
[search inventory is not exhaustive](https://developers.notion.com/reference/search-optimizations-and-limitations).
The connection's owner must remain active and able to write its destination
vault; changing owners never transfers access to the imported knowledge.

Workspace users and Notion sharing permissions are not imported. Notion's
[user API](https://developers.notion.com/reference/get-users) exposes profiles
when the connection has user-information capability; its listing omits guests
and is unavailable to personal access tokens. Email access requires the
corresponding [capability](https://developers.notion.com/reference/capabilities).
The documented [page API](https://developers.notion.com/reference/page) does not
provide a page-sharing ACL to mirror. Access to imported pages follows the
private vault's native Knowledge permissions; source access does not grant
other Angee users access. Retained source observations preserve any author IDs
returned by Notion without provisioning local accounts or inventing grants.

## Map data sources to native models

**Data source mappings** on the Notion connection form accepts one binding per
Notion data-source UUID. Use the data source ID from the API, and use each
property's opaque ID rather than its display name. A renamed Notion column
keeps its binding. The destination addon supplies the registered mapping key,
the names of its input slots, and its translator configuration.

```json
[
  {
    "data_source_id": "1b05a3ea-5dd6-437e-a203-80f09d381019",
    "mapping": "example_mapping",
    "field_map": {"title": "title", "description": "%3Fabc"},
    "translator_config": {},
    "sequence": 100,
    "enabled": true
  }
]
```

Lower sequence numbers are the initial scheduling preference. Waiting streams
take priority after a long pass, so references must tolerate arrival in a later
cycle; retained reference passes and native retries resolve them. The sequence and destination
mapping are fixed for an existing source partition. Field bindings and
translator settings can be updated and replay using the same native record
links. If a sync is running, retry the mapping change after it finishes. Set
`enabled` to false or remove the binding to withdraw that mapping's source
assertions. The native model and its local assertions are retained.
When a link is pinned or held by a conflict, resolve the hold to complete
withdrawal. Reenable the matching binding to resume imports into those same records.

Mapped streams check the selected data source's property IDs on the first run
and whenever the binding changes. They query the data source directly and retain
only selected values, including option IDs and relation UUIDs, for the
destination translator. A present null differs from a missing property.
Bind an input slot to `$body` only when it needs Notion's Markdown export.
An incomplete or inaccessible export blocks that mapped row only when the
binding uses it. A bounded reference pass over the current inventory resolves
forward references using the retained observations.

Notion read failures cannot establish absence. A confirmed move or trash
withdraws that source record's assertions. The native absence threshold applies
to rows missing from complete, nonempty reconciliation inventories, never delta
queries. A removal is first marked unavailable at the next daily inventory and
tombstoned when the stream's absence threshold is reached. An empty inventory checks
retained page identities directly, withdrawing confirmed moves or trash and
reporting unresolved access or contradictory inventory. Each mapped link retains
its Notion page identity and source URL. Knowledge has its own pages stream and
continues to import the shared pages independently of these bindings.

Inventory membership uses the link's `last_seen_at`, not its JSON payload. New
mapped payloads omit `inventory_started_at`. Existing payloads ignore that legacy
key and keep their bytes on unchanged observations; the next actual source
payload change removes it. No host schema or data migration is required. Existing
streams with no interval adopt the daily declaration when opened, and old cursors
finish their current full pass before keeping a delta watermark.

Enable `bind_knowledge` on a mapping to attach its source page to the mapped
record as a related Knowledge page. The page must belong to this connection,
have text or live children, and be editable by the connection owner along with
the mapped record. The binding references the existing Knowledge page, and
existing bindings stay in place when a mapping is disabled.

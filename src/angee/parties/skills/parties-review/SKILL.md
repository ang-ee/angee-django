---
name: parties-review
description: "Helps a person review parties' identity suggestions and applies the approved ones as that person: measure the queue by rule and engagement, collapse a handle suggested for two parties into one merge pair, present batches with console links and flags, merge, confirm, dismiss, keep separate, rename, re-measure and report. Uses the parties MCP tools."
---

# Parties Review

An agent helps a person work through what parties suggested about who is who, then applies only
what the person approved, as that person. Parties owns every verb used here; the agent measures,
groups, presents and calls them. Nothing here changes code. The tool contract is pinned by
`src/angee/parties/tests/test_parties_mcp.py`.

## Use when

- "Help me review my contact suggestions / the parties review queue."
- "Merge my duplicate contacts" or "who is this number?" across many suggestions at once.
- "Apply what I approved" after a review the person did with the agent.
- Not for changing a suggestion rule or the review page (`angee-design`, then the parties README), and
  not for directory sync settings (`integrate-bridges`).

## Owners

| File or module | Owns | Reference |
|---|---|---|
| `src/angee/parties/mcp_tools.py` | The agent's verbs, each a console GraphQL field run as the calling person | `register` |
| `src/angee/parties/schema.py` | The fields the tools wrap: the review queue, same-as pairs, merge, confirm, dismiss, keep separate, party update | `PartiesReviewQuery`, `PartiesIdentityMutation`, `_PARTY_STATEMENT_RESOURCE`, `_PARTY_RESOURCE` |
| `src/angee/parties/managers.py` | What is pending and why: handle statements, the review filter, the suggestion rules, same-person pairs | `PartyManager.handle_statements`, `PartyStatementQuerySet.to_review`, `PartyManager.reconcile_suggestions`, `PartyManager._reconcile_twins`, `PartyManager._suggest_twins`, `PartyManager._reconcile_national_numbers`, `PartyQuerySet.same_as_pairs` |
| `src/angee/parties/models.py` | Review confidence, the survivor's merge, the handle's resolution | `Party.REVIEW_CONFIDENCE`, `Party.merge_fields`, `Party.apply_handle` |
| `src/angee/provenance/statements.py` | A stance's confirm and dismiss, and the merge collapse of two stances on one key | `Statement.confirm`, `Statement.dismiss`, `StatementManager.merge` |
| `src/angee/base/models/merge.py` | The merge verb and its locks | `MergeableMixin.merge` |
| `src/angee/parties/tasks.py`, `autoconfig.py` | The hourly suggestion refresh | `refresh_handle_suggestions`, `SETTINGS` (`CELERY_BEAT_SCHEDULE`) |
| `src/angee/parties/resources/install/010_provenance.rule.yaml` | The rule keys that state suggestions | `parties.normalized_twin`, `parties.national_number`, `parties.display_name`, `parties.signature_phone`, `parties.email_domain`, `parties.same_as` |
| `src/angee/parties/web/src/index.ts` | The console routes the links open | `parties.review`, `parties.merge`, `parties.statements`, `parties.records`, `parties.handles` |

## Reuse first

- The parties MCP tools, never a shell write: `list_review_queue`, `list_same_as_pairs`,
  `confirm_party_statement`, `dismiss_party_statement`, `dismiss_same_as`, `merge_parties`, `update_party`,
  `search_parties`, `read_party` (`register` in `src/angee/parties/mcp_tools.py`). They act as the
  authenticated person (`ActorMiddleware` in `src/angee/mcp/middleware.py`), so REBAC and every owner
  verb apply unchanged.
- The console's own review surfaces for the person: the Review page and the merge page
  (`ReviewPage`, `MergePage` in `src/angee/parties/web/src/`); the agent links to them, it builds no page.
- `rebac.actor_context(person)` for any read-only measurement in a stack shell, so the person's scope
  bounds what the agent counts.

## Steps

1. **Check the tools and the person.** Confirm the MCP session lists the review tools (Verify) and
   that it is authenticated as the person whose contacts these are: the owner of the parties, not a
   service account or an administrator acting for them. Take the console's base URL from the stack
   (`angee --root "$ANGEE_ROOT" status`, or the address the person opens the console at); never
   hard-code a host. **Owner rule:** a person's decision is written by that person
   ([GraphQL actor and write contracts](../../../../../docs/backend/guidelines.md#graphql-actor-and-write-contracts)).

2. **Measure the queue, read-only.** `list_review_queue` returns the pending handle statements
   (asserted, normal rank, below `Party.REVIEW_CONFIDENCE`, no preferred decision:
   `PartyStatementQuerySet.to_review`) with the handle, the suggested party and its kind, the
   confidence and `asserted_by`. Page with `limit` (at most 50) and `offset` until a page comes back short. `list_same_as_pairs` returns the
   open same-person pairs (page with `after`). Group the statements by the rule that stated them; where
   `asserted_by` shows only the source kind (the rule principal is not readable to the person), group
   by `source_kind` and the confidence instead. Prioritise by engagement: messages exchanged with the
   handle in conversations where the person also wrote. Parties holds no messages and no parties tool
   counts them; take the count read-only, as the person, from the messaging addon's own reads when it
   is installed, and otherwise order by confidence then age and say so. Also note phone or email values
   two live parties share (the twin rule's `0.3` pairs). A `parties.national_number` suggestion is a
   card's number stored without its `+`, read as the one international number the person has a
   handle of; it is always `0.3` and never links by itself, so it waits for the person's confirm or
   dismiss whatever else happens.

3. **Collapse before presenting.** One handle with pending statements for two different parties may
   mean the two parties are one person: present the pair once, as a candidate merge pair, not as two
   links, and flag it when the address is plausibly shared (a household line, a switchboard, a team
   mailbox): the rule held back for exactly that reason. A same-as pair whose parties are already that
   pair is the same row. A third party on a handle whose other two were already merged is a candidate
   for the next merge into that survivor.

4. **Present a batch.** A table per batch, sorted by engagement (highest first), one row per pair or
   handle:

   | Messages | Pair or handle → suggested party | Flags | Link |
   |---|---|---|---|
   | count | `left` ⇄ `right`, or `handle` → `party` | ⚠️ as below | console link |

   Links, from the console base URL: a merge pair `/parties/review/merge/<left pty_>/<right pty_>`; a
   single suggestion `/parties/statements/<pst_>`; a party `/parties/records/<pty_>`; a handle
   `/parties/handles/<hdl_>`. The person must be signed in to the
   console as the owning account, or the pages show nothing. Flag with ⚠️: a person against an
   organization (`concrete_kind`); very different names; a third duplicate of a person already merged;
   a number a family or company shares. Never merge a flagged row without the person's explicit yes.
   For each merge row, say which card survives and why before acting: prefer the card the person
   maintains (their own edits, a directory's record) and the older one. Say which name the survivor
   will carry (its own, unless the person picks another) and ask before merging, not after.

5. **Shared number between a person and an organization.** A company line on an employee's card is
   the usual case. Ask whose number it is. Confirm the suggestion to the owner
   (`confirm_party_statement`) and dismiss the other (`dismiss_party_statement`): the dismissal is a
   durable anti-link, which a later rule run never outranks (`Statement.dismiss`). A number listed on
   the other contact's own address-book card is that directory's fact: removing it means editing the
   card at its source, or the next sync brings it back. Leave it unless the person asks.

6. **Apply only what the person approved, as the person.** Through the tools, never raw SQL and never
   a system context for a person's decision:
   - a merge: `merge_parties(into_id=<survivor>, from_id=<other>)`, one call per merged party
     (`MergeableMixin.merge`), with `field_overrides={"display_name": "<chosen name>"}` when the person
     picked the other card's or a new name, so the merge records it as their confirmed choice
     (`Party.keep_merge_fields`); the two parties' stances on one key collapse to one
     (`StatementManager.merge`);
   - a link: `confirm_party_statement(sqid=<pst_>)`; a wrong link: `dismiss_party_statement(sqid=<pst_>)`;
   - two people who only share an address: `dismiss_same_as(a_id=<pty_>, b_id=<pty_>)`, the durable
     keep-separate decision.
   A refused call (missing permission, a party changed meanwhile) is reported, not retried another way.

7. **Offer renames after merges.** List each survivor whose own name won without the person choosing
   it: "kept *X*; better name *Y*?". Apply only a yes, through `update_party(sqid=<survivor>,
   display_name=...)`, the party resource's update verb; a name chosen before the merge goes through
   `field_overrides` instead (step 6).

8. **Where each suggestion is reviewed.** Handle statements are on the parties Review page
   (`/parties/review`, one statement at `/parties/statements/<pst_>`); pairs are on the merge page.
   A workflow may also ask the person about a party as a decision; link the decision's own console
   page from its addon and let the person answer it there, since the workflow applies the answer.

9. **Re-measure and report.** Re-run step 2. Report what resolved; what stays for the person, with
   links; and what the hourly `parties.refresh_handle_suggestions` will pick up: after a merge of the
   parties that made a number ambiguous, the twin rule states the handle again for the one survivor
   and the link applies on its next run (`PartyManager._reconcile_twins`), unless the person dismissed
   it. Trashing one holder links nothing. A `parties.national_number` suggestion collapses onto the
   survivor too but stays a suggestion for review: list it among what stays for the person. The refresh has no MCP verb; it runs on its beat schedule.

10. **Keep personal data out of shared places.** Names, numbers, handles and record ids stay in the
    conversation and the person's local files: never in work-state notes, commits, pull requests,
    issues or hosted services.

## Do not

- Merge, dismiss or keep separate without the person's explicit approval of that row: each tool's description says so (`register` in `src/angee/parties/mcp_tools.py`).
- Write through a stack shell, raw SQL or `system_context` for a person's decision: the MCP tools run the owner verbs as the person ([GraphQL actor and write contracts](../../../../../docs/backend/guidelines.md#graphql-actor-and-write-contracts)).
- Present a handle suggested for two parties as two links: it is one candidate pair (step 3).
- Delete a number from a contact a directory syncs: edit it at the source, if the person asks (step 5).
- Copy names, numbers or ids into notes, commits or hosted services (step 10).

## Verify

- The session lists the tools: `list_review_queue`, `list_same_as_pairs`, `confirm_party_statement`,
  `dismiss_party_statement`, `dismiss_same_as`, `merge_parties`, `update_party` (MCP `tools/list`, or the
  agent's granted tool catalogue). Missing tools mean `angee.parties` or `angee.mcp` is not installed,
  or the agent's grants do not include them (`mcp-tools`, [MCP tools guide](../../../mcp/skills/mcp-tools/SKILL.md)).
- A read as the person returns their own suggestions; an empty queue for a person who has contacts
  means the session is not authenticated as them.
- After applying, re-measure (step 9): each approved merge pair is gone from both lists, each confirmed
  handle shows its party, each dismissal stays dismissed.
- Framework checks for the tools: `src/angee/parties/tests/test_parties_mcp.py` in the parties suite
  ([Python and composition contracts](../../../../../docs/checks.md#python-and-composition-contracts)).

## Pitfalls

- A merge is undone only by reverting its changeset in history; a flagged pair waits for the person's yes (`MergeableMixin.merge`).
- The queue tool reads at most 50 rows a call: page with `offset`, and re-read after applying, since decisions move rows out (`list_review_queue`).
- An agent session authenticated as a service account sees and decides nothing of the person's: the tools act as whoever the bearer names (`ActorMiddleware` in `src/angee/mcp/middleware.py`).
- The merged-away party's card in a pull-only directory stays linked to the survivor; editing a number there is a source edit (step 5, `Party.merge_fields`).

## Read next

- [Parties README](../../README.md), [Provenance README](../../../provenance/README.md)
- [Glossary: Relationship Management](../../../../../docs/glossary.md#relationship-management), [Glossary: Backend](../../../../../docs/glossary.md#backend)
- Skills: `mcp-tools`, `provenance-attribution`, `angee-design`

# Knowledge contribution workflows

`angee.workflows_knowledge` is the thin adapter between typed workflows and
the knowledge owners. It contributes a virtual reverse relation on
`knowledge.Page` for contribution questions and run-owned grant cleanup.
The addon adds no database table or column.

- `knowledge_read_page` accepts the console's canonical `knowledge.Page`
  subject, resolves its Markdown child through the page owner, and reads it up
  to a configurable body-length bound (20,000 characters by default). It
  returns the page's vault and optional parent folder, so drafts can be filed
  beside either a nested or top-level brief.
- `knowledge_file_page_text` projects any producer's successful `text` to
  this addon's filing shape. The workflow engine performs that projection; the
  knowledge adapter does not import an agent adapter's output type.
- `knowledge_file_pages` renders ordered titles, then asks
  `PageManager.create_markdown_pages` to validate and create the complete
  batch or none. Its title template sees only `prefix`, `number`, and the
  item's title.
- `knowledge_check_contribution` asks the page owner to offer the subject
  vault to a destination before later workflow work runs.
- `knowledge_contribute_pages` asks destination writers one
  `knowledge_contribution` question and dispatches acceptance to the page
  owner's atomic copy verb. Each copy is guarded by the page-owned revision the
  accepter reviewed and stores its nullable source in `Page.copied_from`. A
  decline creates no copies.

The data-changing steps run in DATABASE mode. Read, file and offer act as the
workflow actor. The contribution step asks as that actor, then creates accepted
copies as the active person who answered. Decisions use their own stored root and explicit named assignees; accepting also
requires the person’s current destination write permission.

The install tier ships the published `knowledge_research` and
`knowledge_contribution` workflows, an ownerless agent named **Knowledge
writer**, and the declaration granting the `knowledge_research` service user
`comment` on that agent. The demo tier adds only a folder and a short brief. Planning uses
one `agent_call`: it does not retry. If the agent cannot answer, the step
settles `no_answer`, writes the reason in its note, and the run ends neutrally
with “No plan was produced.” No page is written. Mapped writers receive
standalone instructions and are never told to read the brief; they search only
what the agent's service user can read.

On a fresh stack, an operator first selects a usable model for **Knowledge
writer**, provisions the in-process agent, then grants the agent's service user
read access to every vault its writing conversations should search. A grants
row can name the agent xref with `subject_field: user`; the selected vault
grants remain a manual deployment step. Where model approvals are locked, the selected model must also
be approved for the agent.

Contributions require comment on the destination and share on each source vault.
The knowledge owner grants ordinary viewer shares on the sources to the
destination's current named writers, then the workflow assigns those reviewers
explicitly. The shared grant writer marks these grants for the run. Terminal
cleanup releases them on acceptance, decline, withdrawal, failure or cancellation;
pre-existing standing shares and overlapping contributions remain. A source
manager can revoke access immediately through the normal sharing surface. Later
destination membership changes grant no source access. Acceptance rechecks the page revisions and the
accepting person's destination write permission before copying.

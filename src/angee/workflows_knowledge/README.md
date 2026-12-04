# Knowledge research and contribution workflows

`angee.workflows_knowledge` is the thin adapter between typed workflows and the
knowledge page owners. It contributes one virtual reverse relation on
`knowledge.Page` for contribution questions; that donor adds no database table
or column and the addon keeps no private registry.

- `knowledge_read_page` accepts the console's canonical `knowledge.Page`
  subject, resolves its Markdown child through the page owner, and reads it with
  its containing folder up to a configurable body-length bound (20,000
  characters by default). A folder or another page kind is refused readably.
- `knowledge_file_pages` validates a complete ordered map result before creating
  Markdown children through `PageManager.create_in`; its title template sees
  only `prefix`, `number`, and the item's stripped `title`.
- `knowledge_contribute_pages` accepts the same canonical page subject, resolves
  every contributed page's Markdown child through the page owner, establishes
  the source-vault contribution link, asks destination writers one
  `knowledge_contribution` question, and, when accepted, has the answerer copy
  the unchanged Markdown pages into the destination through
  `PageManager.create_in`. Each copy retains its source in knowledge's durable
  `PageDerivation` edge. A decline creates no copies.

All three steps run in DATABASE mode. The first two act as the workflow actor.
The contribution step asks and grants as the workflow actor, then creates an
accepted copy as the active person who answered. Destination writers receive
decision `read_granted` and `owner_eligible` only for questions of kind
`knowledge_contribution`; a writer of the same page does not gain access to any
other kind of question.

The install tier ships the published `knowledge-research` and
`knowledge-contribution` workflows and an ownerless research writer, so they are
present even when demo data is disabled. The demo tier adds only a folder and a
short brief. The planner gives each mapped writer a self-contained instruction:
the writer is never told to read the private brief and searches only what its
agent service user can read.

The research writer deliberately names neither an owner nor a model. Platform
administrators manage an ownerless installed agent. On a fresh stack, an
operator must assign a usable model, provision the agent, and grant its derived
service user read access to every vault it should search. If deployment
approvals are locked, the operator must also approve a text model for the exact
`workflow_inference` role used by planning. No shipped grant gives the service
user vault access because a grants resource cannot name the user derived from an
agent row.

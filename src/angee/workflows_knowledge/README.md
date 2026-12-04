# Knowledge research and contribution workflows

`angee.workflows_knowledge` is the thin adapter between typed workflows and the
knowledge page owners. It contributes one virtual reverse relation on
`knowledge.Page` for contribution questions; that donor adds no database table
or column and the addon keeps no private registry.

- `knowledge_read_page` reads a Markdown subject and its containing folder, up
  to a configurable body-length bound (20,000 characters by default).
- `knowledge_file_pages` validates a complete ordered map result before creating
  Markdown children through `PageManager.create_in`; its title template sees
  only `prefix`, `number`, and the item's stripped `title`.
- `knowledge_contribute_pages` establishes the source-vault contribution link,
  asks destination writers one `knowledge_contribution` question, and, when
  accepted, has the answerer copy the unchanged Markdown pages into the
  destination through `PageManager.create_in`. Each copy retains its source in
  knowledge's durable `PageDerivation` edge. A decline creates no copies.

All three steps run in DATABASE mode. The first two act as the workflow actor.
The contribution step asks and grants as the workflow actor, then creates an
accepted copy as the active person who answered. Destination writers receive
decision `read_granted` and `owner_eligible` only for questions of kind
`knowledge_contribution`; a writer of the same page does not gain access to any
other kind of question.

The demo tier ships `knowledge-research`, `knowledge-contribution`, a research
writer, a folder, and a short brief. The planner gives each mapped writer a
self-contained instruction: the writer is never told to read the private brief
and searches only what its agent service user can read.

The research writer deliberately names no model. An operator must provision it
and assign a usable model before a conversation can run. If deployment approvals
are locked, a text model approved for the exact `workflow_inference` role must
also exist for planning. No shipped grant gives the agent's service user read
access to a vault, because a grants resource cannot name the service user derived
from an agent row; the operator must grant that access separately.

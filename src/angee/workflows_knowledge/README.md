# Knowledge workflow steps

`angee.workflows_knowledge` is the thin adapter between typed workflows and the
knowledge page owners. It adds no models or private registry.

- `knowledge_read_page` reads a Markdown subject and its containing folder, up
  to a configurable body-length bound (20,000 characters by default).
- `knowledge_file_pages` validates a complete ordered map result before creating
  Markdown children through `PageManager.create_in`; its title template sees
  only `prefix`, `number`, and the item's stripped `title`.
- `knowledge_rename_pages` replaces a configured title suffix through the page
  manager's title-only rename verb and leaves non-matching titles unchanged.

All three steps run in DATABASE mode as the workflow actor. Their generic
contracts contain no workflow-specific document vocabulary; authored prompts,
schemas, title templates, suffixes and approval choices belong to workflow
declarations.

The bundled workflow, agent, folder, and abstract are demo-tier examples only.
The agent deliberately names no model: an operator must provision it and assign
a usable model before a conversation can run. If deployment approvals are
locked, a text model approved for the exact `workflow_inference` role must also
exist for the planning step. No shipped grant gives the agent's service user
read access to the demo vault, because a grants resource cannot name the service
user derived from an agent row; the operator must grant that access separately.

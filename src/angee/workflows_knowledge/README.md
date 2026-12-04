# Knowledge workflow steps

`angee.workflows_knowledge` is the thin adapter between typed workflows and the
knowledge page owners. It adds no models or private registry.

- `knowledge_read_page` reads a Markdown subject and its containing folder.
- `knowledge_file_pages` validates a complete ordered map result before creating
  Markdown children through `PageManager.create_in`.
- `knowledge_rename_pages` replaces a configured title suffix through the page
  manager's title-only rename verb and leaves non-matching titles unchanged.

All three steps run in DATABASE mode as the workflow actor. Their generic
contracts contain no workflow-specific document vocabulary; authored prompts,
schemas, suffixes and approval choices belong to workflow declarations.

# Passage search with pgvector

This optional addon searches current passages in Knowledge Markdown pages,
Messaging bodies and Party notes. A vault selects `retrieval_class="pgvector"`.
Channels and parties opt in with `search_index_enabled`. Each selection owner
can choose an embedding model. Changing the selection requires model read
access and authorizes document egress to that deployment. Agents owns deployment
approval and capability checks for provider calls and publication.

The shared Python API is [`search`](retrieval.py). The console GraphQL field
and MCP tool expose it as `search_sources`. Each hit carries an excerpt, its
field and heading path, exclusive Unicode character offsets in the canonical
document, and a citation with the registered resource model, public record ID
and title. The result reports ranking limits as `truncated` and vector arm
failures as `failures`.

Knowledge's `search_passages` GraphQL field and MCP tool return page hits with
optional passage locators, rank, backend-local score and vector arm failures.
`search_pages` returns pages from the same hybrid ranking. `related_pages`
combines current-model centroids with readable wikilinks.

## Database and migration ownership

Enable `angee.knowledge_graph_pgvector` in the host's `INSTALLED_APPS`. Its
[manifest](pyproject.toml) owns the dependencies on pgvector-python,
semantic-text-splitter and PyYAML.

PostgreSQL must have pgvector installed on the server. The
[pre_migrate receiver](signals.py) prepares the `vector` extension and the
`pg_trgm` extension used by retained migration histories. A restricted role
needs an administrator to install `vector` before migrations. The
[test prerequisites](../../../docs/checks.md#local-postgresql-prerequisites)
prepare template1 because `--nomigrations` bypasses pre_migrate. Selecting and
serving the pgvector backend requires PostgreSQL.

Hosts own their native migrations. Preserve the addon label, passage source
references and surviving passage and embedding rows when upgrading. Hosts
retiring experimental graph storage should archive those tables before applying
explicit removals, rename the opt-in field to preserve its values, and remove
`extraction_model`, `extraction_deployment` and `kinds` keys from the stored
embedding failure input on sources. The historical
[generic source migration template](compose_migrations/knowledge_graph_pgvector/generic_sources.py)
preserves passage identity when adopting older Page/Vault references.
The [extraction retirement template](compose_migrations/knowledge_graph_pgvector/retire_extraction.py)
and its Knowledge, Messaging and Parties companions perform the archived
experiment's irreversible cutover while retaining embeddings and retry state.
Run the host's native migration drift check across every composed app afterward:
consumer subclasses can have their own historical models carrying the same
selection and retry fields. Preserve their opt-in values with a rename and
normalize their retained retry snapshots before removing extraction fields.

## Incremental indexing

Source models own the canonical documents. Markdown pages retain native outline
offsets. Messaging supplies the whole plain BODY in native part order. Party
contributes its native notes, with a current notes-read gate.

Passage reconciliation compares the live source body, title, namespace,
embedding selection and deployment fingerprint. Reordered or unchanged
contextual text retains passage identity. Changed or removed text becomes
ineligible for retrieval immediately.

On-commit Jobs reload the complete source and serialize index work by typed
source identity. Reconciliation covers missed observations and selection
changes. Provider calls occur outside database transactions. Publication
rechecks current input, namespace and deployment approval. Index failures
record safe error types and retry eligibility.

## Ranking

The [ranking pipeline](retrieval.py) uses reciprocal rank fusion to combine
PostgreSQL full-text matches and exact cosine rankings from eligible embedding
spaces. A space must have current actor-readable passages and vectors to
receive the query. Query vectors are cached by deployment fingerprint and query
after approval. Full-text search and successful vector arms still return results
when a provider fails.

Raw passage and embedding rows are internal. Read through search so current
record access, field visibility and source revisions apply before ranking.
Search deduplicates hits by typed source identity and rechecks the live source
before returning an excerpt.

## Evaluation

Run the host command
`knowledge_retrieval_eval golden.yaml --actor reader@example.com --vault vlt_...`.
Supply YAML or JSON with a `cases` list, each containing a `query` and
`expected_pages` (readable exact page titles in the selected vaults). Evaluation
reports recall@10, mean reciprocal rank, category aggregates and visible
failures for lexical, vector and hybrid rankings. The same rankings are
available through [`PgvectorRetrievalBackend.rankings`](retrieval.py).

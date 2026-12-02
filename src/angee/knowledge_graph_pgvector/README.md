# Graph evidence with pgvector

This optional addon searches current passages in Knowledge Markdown pages,
Messaging bodies and Party notes. A vault selects `retrieval_class="pgvector"`.
Channels and parties opt in with `graph_index_enabled`. Each selection owner can
choose an embedding model and an entity extraction model. Selecting either model
authorizes document egress to that deployment. The writer needs model read
access on a changed selection. Paid calls and publication require exact
deployment approval and capability through Agents.

The shared Python API is [`search`](retrieval.py). Hits carry an excerpt, its
field and heading path, exclusive Unicode character offsets in the canonical
document, and a citation with the registered resource model, public record ID
and title. `include_graph` defaults to `False`. Pass `include_graph=True` to
request graph nodes and edges around the hits. The console GraphQL field and
MCP tool `graph_search` both request this projection. Graph edges include
readable supporting citations. The result reports ranking and traversal limits
as `truncated` and vector arm failures as `failures`.

Knowledge's `search_passages` GraphQL field and MCP tool return page hits
with optional passage locators, rank, backend-local score and vector arm
failures. `search_pages` returns pages from the same hybrid ranking.
`related_pages` combines current-model centroids with readable wikilinks
using stored evidence.

## Database and migration ownership

Enable `angee.knowledge_graph_pgvector` in the host's `INSTALLED_APPS`. Its
[manifest](pyproject.toml) owns the dependencies: pgvector-python,
semantic-text-splitter, NetworkX, SciPy (NetworkX's sparse PageRank backend),
and PyYAML (evaluation input), plus the Angee owners it composes.

PostgreSQL must have pgvector installed on the server. The native
[pre_migrate receiver](signals.py) is the single extension-creation owner for
`vector` and `pg_trgm`; it is a no-op on SQLite. A restricted role needs an
administrator to install `vector` in the database before migrations. `pg_trgm`
is trusted on supported PostgreSQL versions and needs database CREATE privilege.
The [test prerequisites](../../../docs/checks.md#local-postgresql-prerequisites)
prepare template1 because `--nomigrations` bypasses pre_migrate. SQLite refuses
pgvector selection and retrieval.

Hosts generate their own native migrations after composition. The addon
declarations own generic passage source references, namespace-local entities,
per-deployment embeddings, mention names, edges and their constraints. Adopt
the addon's data-upgrade template into a retained migration history to preserve
legacy passage identities and dependent evidence.

## Incremental indexing

Source models own their canonical document. Markdown pages retain native
outline offsets. Messaging supplies the whole plain BODY in native part order.
Party contributes its native notes, with a separate current notes-read gate.
Passage reconciliation compares the live source body, title, namespace,
selection and deployment fingerprints. Reordered or unchanged contextual text
retains evidence identity. Changed or removed text becomes ineligible for
retrieval immediately.

On-commit Jobs reload the complete source and serialize index work by typed
source identity. Reconciliation covers missed observations and selection
changes. Provider calls occur outside database transactions. Publication
rechecks current input, namespace and approved deployments. Index failures
record safe error types and retry eligibility. `ANGEE_KNOWLEDGE_GRAPH` supplies
validated [graph budgets](options.py).

## Retrieval and graph evidence

The [ranking pipeline](retrieval.py) uses reciprocal rank fusion to combine
PostgreSQL full-text search with exact cosine rankings from eligible embedding
spaces. Only a space with current actor-readable passages and vectors can
receive the query. Query vectors are cached by deployment fingerprint and query
after approval. The lexical arm and any successful vector arms continue if a
provider fails.

Raw passage, embedding, entity, mention and relationship rows are system
evidence. Read through the search API so permission, field and source freshness
apply before rank and candidate limits. A hit is deduplicated by typed source
identity. Projection validates the live source again before exposing an excerpt.

Entity extraction belongs to the selected namespace and vocabulary. The bounded
[graph projection](graph.py) starts from the passages behind the final hits and
adds readable evidence from stored mentions, edges and resolved wikilinks.
Related sources discovered during projection appear as graph nodes and
supporting citations. The hit list and ranking are finalized before projection.
A search with no valid hits returns empty `nodes` and `edges`. Names and
ordering derive from visible mention spellings. Across namespaces, only exact
normalized visible names of the same kind coalesce for traversal. Projection
uses only stored evidence.

## Evaluation

Run the host's `knowledge_retrieval_eval golden.yaml --actor reader@example.com
--vault vlt_...` management command. It resolves an active actor by natural key
and validates readable expected page titles. It compares the production hybrid
ranking with four evaluation variants: vector, lexical, hybrid+G0 (adds
one-hop wikilinks) and hybrid+G1 (adds wikilinks and entity-based personalized
PageRank). The same variants are available through
[`PgvectorRetrievalBackend.rankings`](retrieval.py). JSON output contains
recall@10, MRR, category aggregates and visible failures. Evaluation is
read-only.

[fixtures/golden.json](fixtures/golden.json) is a synthetic starter. Its corpus
uses Orion launch, Orion design, Lyra sensor, Atlas team and Atlas location pages.
Replace it with approved deployment questions and expected titles before judging
retrieval quality; the fixture is not evidence of a measured quality gain.

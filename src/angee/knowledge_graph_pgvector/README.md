# Graph evidence with pgvector

This optional addon searches current passages in Knowledge Markdown pages,
Messaging bodies and Party notes. A vault selects `retrieval_class="pgvector"`.
Channels and parties opt in with `graph_index_enabled`. Each selection owner can
choose an embedding model and an entity extraction model. Selecting either model
authorizes document egress to that deployment. The writer needs model read
access on a changed selection. Paid calls and publication require exact
deployment approval and capability through Agents.

Use `graph_search(query, first)` in the console GraphQL schema or the
`graph_search` MCP tool. The shared Python API is [search](retrieval.py).
Ranked hits carry an excerpt, its field and heading path, and exclusive Unicode
character offsets in the canonical document. Citations carry the registered
resource model, public record ID and title. Graph edges include their readable
supporting citations. The result reports bounded traversal and ranking as
`truncated`, and provider degradation as `failures`.

Knowledge's `search_passages` GraphQL field and MCP tool continue to return
page hits with optional passage locators, rank and backend-local score, along
with degraded vector arms. The `search_pages` and `related_pages` page
projections use the same ranking owners. Related pages combine current-model
centroids with readable wikilinks and require no provider call.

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

The [ranking pipeline](retrieval.py) combines exact cosine ranking within a
deployed embedding space, PostgreSQL websearch, resolved one-hop page links and
optional local entity evidence. Only a space with current actor-readable
passages and vectors can receive the query. Query vectors are cached by
deployment fingerprint and query after approval. Lexical, link and graph arms
continue if a provider fails. When fused scores tie, direct lexical and vector
support takes precedence over link and entity discovery.

Raw passage, embedding, entity, mention and relationship rows are system
evidence. Read through the search API so permission, field and source freshness
apply before rank and candidate limits. A hit is deduplicated by typed source
identity. Projection validates the live source again before exposing an excerpt.

Entity extraction belongs to the selected namespace and vocabulary. A bounded
[NetworkX traversal](graph.py) uses current visible passages and their
mentions as seeds. Names and ordering derive from visible mention spellings.
Across namespaces, only exact normalized visible names of the same kind
coalesce for traversal. Source nodes cite their underlying records and graph
links cite their readable supporting sources. The graph uses stored evidence
and does not call inference during traversal.

## Evaluation

Run the host's `knowledge_retrieval_eval golden.yaml --actor reader@example.com
--vault vlt_...` management command. It resolves an active actor by natural key,
validates readable expected page titles, and evaluates the production vector,
lexical, hybrid, hybrid+G0 and hybrid+G1 rankings. JSON output contains recall@10,
MRR, category aggregates and visible failures. It does not mutate the index.

[fixtures/golden.json](fixtures/golden.json) is a synthetic starter. Its corpus
uses Orion launch, Orion design, Lyra sensor, Atlas team and Atlas location pages.
Replace it with approved deployment questions and expected titles before judging
retrieval quality; the fixture is not evidence of a measured quality gain.

# Extraction evidence

Extraction retains immutable source, page and carrier rows together with a
schema candidate. A lineage foreign key groups revisions, and a tagged `outcome`
records success or an explicit failure code with grounding facts. Exactly one
protected `file` or `message` target grants inherited read access through its
field relation. Each source is a base `DerivedFrom` row with a canonical record
reference. Retention accepts the target file, or a part or attachment file of the target message.
Its explicit file or message-part link keeps part and page reads intersected
with source read access; result and outcome content require target read access.
The base evidence admission check authorizes the source set at retention and
again before inference. Profiles supply interpretation through
`ExtractionProfile`;
`ExtractionManager.prepare_pages` acquires bytes, and recognition and mapping
use `agents.InferenceModel.infer`. Message body fragments retain separate text
carriers and source references. The acquisition page limit applies to file
pages, and both raw message bytes and prepared text have size limits. Bounded acquisition
reports verified source reads, decoder failures, page and text limits, and derived
carrier storage failures with the fixed Django validation codes in
`AcquisitionFailure`. Access denial retains the native permission outcome.
Consumers hold a protected reference to
`Extraction` and read documents, lines and facts through
its typed accessors. An absent fact raises `KeyError`; a retained JSON null stays
`None`. Candidates awaiting identity correspondence cannot be read by identity.

Use `Extraction.objects.current_for(target, profile=..., schema=..., actor=...)`
to resolve a pinned source contract. The returned `CurrentExtraction.anchor` is
the first retained evidence row of the contract, suitable for a stable reference
alongside the logical document identity. `current_for_attempt(anchor, ...)` resolves
its current attempt. `current_documents` denotes identities whose selectors refer
to values in that attempt, including partial reads with proven correspondence.
A fresh attempt that cannot prove continuity of a previously grounded fact is
held for review. If a failed or held attempt retained an earlier map, those selectors
belong to `identity_authority`. Historical selectors cannot read current candidate
values. Profiles and schemas keep independent authority, with compatible retained
history reused. A different profile or schema cannot replace an anchored head.
An anchor pointing into another lineage is invalid and raises `ValidationError`;
it never resolves to that other history. Missing or inconsistent identity
authority and an incompatible head contract also raise `ValidationError`, even
when the affected revision is hidden. An otherwise valid but unreadable head,
first contract anchor or identity authority raises `PermissionDenied`.
If two older lineages match one target and contract, `current_for` raises
`ExtractionSourceAmbiguity` with the actor-readable retained candidates. A
consumer reports unresolved correspondence until an authorized owner proves an
anchor. Then `current_for_attempt` reads the selected history and
`retain_result(anchor=...)` captures fresh sources under the profile's
correspondence authority.

For a page of records holding extraction foreign keys, resolve them together:

```python
current = Extraction.objects.current_for_attempts(
    (record.extraction_id for record in page if record.extraction_id is not None),
    profile=profile_key,
    schema=evidence_schema,
    actor=reader,
)
for record in page:
    view = current.get(record.extraction_id)
```

Inputs and result keys are integer database primary keys, including superseded
attempts. Numeric strings, public IDs such as `ext_…`, booleans and other
non-integers raise `ValidationError` before any read; duplicate keys collapse.
Each value is the same `CurrentExtraction` returned by
`current_for_attempt` for that reader and pinned contract. Missing, unreadable,
incompatible or invalid entries are omitted (the single-record API raises
`PermissionDenied` or `ValidationError`). A hidden current head, first contract
anchor or identity authority never falls back to another readable revision.
Evidence loading takes three actor-scoped queries, one identity-integrity query
when needed, and the permission engine's bounded scope queries, independent of
page size and retained history length. Integrity checks do not grant read access:
all returned revisions come from the actor-scoped queries.
No results are cached across calls or readers. Call once from the consumer's
page-level `ReaderBatch` method, and keep per-record answers in its existing
`ReaderMemo`. Keep the page and its memo request-local, and remember an omitted
view with an explicit empty value such as `(None,)`, because `ReaderMemo` treats
`None` as a cache miss. A row read without that hint should use the same batch
owner for one row. Use `view.current_documents` for current identities and
`view.identity_authority` for historical selectors; a held candidate's result
does not acquire those selectors merely because it retains their map.

Use `with Extraction.objects.lock_current_for_attempt(anchor, ...) as current:`
when an authorized domain mutation depends on the resolved current evidence.
The native lineage lock prevents retention from replacing the head until the
transaction completes. Acquire it before locking any source File or Part.

`ExtractionProfile.require_retention` admits the concrete actor before capture.
The default requires target write. A declared profile can admit derived capture
on its own source authorization. Explicit remapping or retirement requires the
profile's correspondence authority. Extraction independently verifies the
readability of the target and sources and validates their retained digests and
carrier identities.

The `workflows_extraction` adapter's `document_extraction` definition prepares
pages once, maps recognition over raster pages, collects partial results, and
retains processed evidence or a source hold. `infer_evidence` consumes that
snapshot, using a pinned revision and explicit identity correspondence when
structure changes. Retention serializes revision allocation on the lineage head
and checks exact request reuse. Part carriers are stored and read back before
that transaction; under the lineage lock, retention rechecks the source digests
and each carrier's READY bytes. A failed allocation offers the carriers it
created to storage's `File.purge_if_unretained`, which keeps any that another
revision, share or edit retains.
`Extraction.objects.discard_exact(ids, actor=actor)` is the explicit managed reset
for complete lineages. It locks allocation, requires every current revision,
releases the head and deletes immutable children in dependency order. An outside
protected reference rolls back the whole operation. Source and carrier files
survive; their storage owner decides whether they can be purged.
`Extraction.objects.discard_after(kept_id, ids, actor=actor)` resets only the
revisions newer than one a record still cites: under the same lock and checks it
requires exactly those revisions, deletes them and moves the head back to
`kept_id`. The kept revision and older ones stay unchanged, and the next retention
allocates the revision after it.

Inference preserves source-grounded facts and retained
carriers. Revisions reference the same digest-bound part files instead of copying
the full carrier value into each part row. It rechecks source access before model work; explicit correspondence
finalizes the held candidate without another inference call.
An extraction reports whether a mapping model is configured. If a needed model
is absent or unusable, `infer_evidence` settles on `inference_failed` with a
reader-facing reason so the graph can route to review; implementation failures
still fail the step. Provider refusals retain safe diagnostic codes under the
outcome without replacing the evidence or source-hold decision. Recovery and
replay can show the same reason without exposing provider response content.
An output-limit finish is a failure for mapping and recognition, even when
the returned JSON parses or the transcription contains valid text.
Transient requests retain a safe reason on the workflow attempt and retry hold.
Retry and duplicate-effect acknowledgement follow the usual workflow policy.

A registered profile can supply trusted `mapping_instructions` to guide the
mapping request. The default is empty. The inference owner still treats all
retained evidence as untrusted data and derives source claims locally.

Acquisition and inference run as IO steps with fenced heartbeats, declared retry
policy and retained artifacts. Non-idempotent inference marks its effect before
calling the model. Preparation and recognition store carrier contents in
protected files; step payloads carry references and digests. File access is
checked again when a later step reads them.

Profiles, schemas, acquisition bounds and model request settings belong to
author-controlled node config. `ExtractionProfile.parse_config` and frozen
Pydantic config models validate declarations at publication, including the
registered profile, its settings and the versioned object schema. Run input supplies record
references and revision correspondence. The shipped definition declares the
built-in plain text profile and schema.

The shipped definition runs prepare, a `map` of page recognition, then process.
Processing consumes the workflow runner's typed `MapItem` results directly; the map's
`failed` edge also routes to processing, so a failed page becomes a source hold
while its siblings' evidence is retained.

`ExtractionProfile` owns its registry setting,
`ANGEE_EXTRACTION_PROFILE_CLASSES`; the domain manifest
owns native parser dependencies. [`ExtractionManager`](managers.py) owns revision and
authority validation. [`schema.py`](schema.py) exposes read-only evidence through
the framework resource owner and actor-scoped relations.

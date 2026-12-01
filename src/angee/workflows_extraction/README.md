# Extraction workflow adapter

This addon owns the `document_extraction` workflow resource and its four steps.
The independent `angee.extraction` addon owns evidence, profiles, acquisition,
inference, schema, and permissions. Steps pass typed carrier references to that
domain and return typed workflow settlements. The runner owns retries and
attempt diagnostics; extraction owns the retained result and its source access.

The inference models are run input, not step configuration. The composing
workflow binds one choice to both the step that recognizes pages and the step
that records which models produced the evidence, so the evidence names the model
it ran with. The input fields carry the agents model picker for their
`ExtractionRole`, so the start form offers the catalogue models of each role.
Each step admits its given model through `InferenceModel.objects.choose` with
`catalogue_default=False`: an empty choice records evidence without inference
instead of falling back to the catalogue default.

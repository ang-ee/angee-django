# Native in-process inference

Angee's catalogue selects a Pydantic AI model through the vendor addon. The
backend resolves credentials synchronously, then returns an async context that
owns the official SDK client's lifetime. OpenAI-compatible backends, including
Ollama, specialize the OpenAI binding; Anthropic retains its OAuth headers and
required wire preamble. Vendor request/response serialization belongs to the
native model adapters.

Use the OpenAI backend for OpenAI-compatible servers such as llama.cpp, with
their API base URL on the provider. Hosted OpenAI requires an attached
credential; a configured compatible endpoint can omit one. An attached
credential still wins, and an absent credential never falls back to an
environment API key. Compatible catalogues admit non-OpenAI model names while
preserving configured model filters. Use the Ollama backend for Ollama's native
discovery and request settings; its default is localhost, but its provider URL
can point to a remote server.

Ollama refresh updates model use from native `/api/show` capabilities for both
catalogue handles: decision models become Decision, embedding models become Embedding, completion with vision
becomes Multimodal, and text completion becomes Chat. When capabilities are
unavailable or unrecognized, refresh preserves curated model uses.

Ollama refresh also records where each model runs. Native `/api/tags` reports a
`remote_host` and `remote_model` for a model the server forwards upstream, such
as a pulled cloud model. Refresh stores that host as `config.remote_host` on both
catalogue handles, or an empty string for a model the server runs itself.
[`InferenceModel.runs_locally`](../../src/angee/agents/models.py) reads it:
`True` when the provider endpoint serves the model, `False` when it forwards
requests to `remote_host`, and `None` when placement is unknown because the read
failed, omitted the model or the backend reports none. Content that must stay on
the provider's own host requires `runs_locally is True`. Refresh never infers
placement from a `-cloud` or `:cloud` name, and an unanswered refresh resets a
model to unknown.

The integration's **Test connection** action reads the selected backend's live
model catalogue without updating catalogue rows or generating inference. An
empty catalogue still proves connectivity. The manual backend reports that it
has no connection to test.

For one request from synchronous Django code:

```python
from pydantic_ai.messages import ModelRequest, SystemPromptPart, UserPromptPart

response = model.chat(
    [ModelRequest(parts=[SystemPromptPart("Be concise."), UserPromptPart("Hello")])],
    model_settings={"max_tokens": 128},
)
print(response.text)
print(response.usage.input_tokens, response.usage.output_tokens)
```

`InferenceProvider.chat` accepts keyword-only `model=...`, `messages=...`,
`model_settings=...`, `model_request_parameters=...`, and `credential=...`.
[`InferenceModel.chat`](../../src/angee/agents/models.py) resolves its wire
model name and takes native messages as its first argument. It returns
`pydantic_ai.messages.ModelResponse`.

For structured output, call `model.require_usable(actor, role, uses=uses)` at the
entry of the authorized operation. Declare accepted model uses with
`InferenceModelUse` members, then call `model.infer(messages, output_schema=schema)`.
`InferenceResult` exposes the native `response`, normalized
`usage`, and decoded `output` object. JSON text, fenced JSON, and native output
tools share the agents decoder. Function-tool declarations return calls in the
native response and leave `output` unset. A malformed structured response raises
`InferenceOutputError`, retaining its `response` and `usage` for accounting.

A workflow step chooses its model with a picker. A consumer states each of its
roles once, as an [`InferenceRole`](../../src/angee/agents/models.py): a `StrEnum`
member whose `accepted_model_uses` names the catalogue uses that may serve it, as
`ExtractionRole` does. A step's Pydantic config, or its run input, declares one
field per role with
[`inference_model_field`](../../src/angee/agents/models.py), which the Studio and
the start form render as a picker of the callable catalogue models of the role's
uses:

```python
class ReadConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mapping_model: str | None = inference_model_field(Role.MAPPING)
```

Where the model is needed, the step asks
[`InferenceModel.objects.choose`](../../src/angee/agents/models.py) for it,
passing the role, the run's own choice as `model` when its input has one and the
field as `configured`. The order is fixed: the run's model, then the step's
configured model, then the catalogue default (the first `usable` model, defaults
first). A model that is given but cannot serve the role is refused with the
`require_usable` reason, or as missing when it no longer exists; it never falls
back to the next choice, so a stale configured model stops the step that needs
it. Choose at the point of need, after the step's own admission and bypasses, so
a document that needs no model never meets a stale one. `choose` returns `None`
when nothing is given and the catalogue offers no model. A step whose retained
evidence must name the model it was given passes `catalogue_default=False`, so
an empty choice stays empty. Saving or publishing a workflow draft admits each
configured model for the person doing it, through the same `choose`, and reports
a refusal as a `config_reference` issue. Leave the field empty in installed
workflow resources: the catalogue default then applies.

Typed decision inference uses `model.decide(state, questions, actor=actor, role="classification")`
with TypeSafe SDK questions (`Choice`, `Noul`, `Score`) and its native
`SystemOneResponse`. This method rechecks read access, the role's deployment
approval and the `decision` capability on every request. Native answers retain their
probabilities and token usage; confidence is not a calibrated correctness
guarantee or a human approval. Decision models are selected separately from
mapping and recognition. They cannot extract invoice JSON or perform OCR, and a
chat model cannot answer a decision: only a deployment that serves the System
One protocol can, which is what the Decision use records, so a decision role's
picker offers Decision models only. A stock Ollama install serves no such model,
so its decision steps fall back to asking a person; classifying locally requires
deploying a model that serves System One and reports the `decision` capability.

Ollama decision requests use its System One protocol through the native SDK,
with the same provider credential and explicit endpoint policy. The SDK owns
`/v1/systemone`; the adapter removes the provider URL's terminal `/v1` before
passing its API root. Proxies and redirects remain disabled, requests are
uncompressed, and SDK retries are disabled so the calling workflow owns recovery.

The direct chat call makes one logical model request; the SDK may retry transport
failures. Declare tools with native
`ModelRequestParameters(function_tools=[ToolDefinition(...)])`; returned tool
calls remain response parts. Only a session runtime runs a tool loop. For async
sessions, call `agent.inference_model()` from the synchronous Django boundary,
then `async with binding as model` inside the runner. Custom backends implement
`model(handle, *, credential=None)` and return a native model context. They do
not add a second request/response protocol. Client contexts close on normal
completion, provider errors and cancellation.

[`InferenceModel.require_usable`](../../src/angee/agents/models.py) requires
the actor's read access, approved deployment identity and a live model with an
accepted use. Roles name approval policies independently of modality; callers
declare their accepted `uses`.

`ANGEE_INFERENCE_APPROVED_DEPLOYMENTS` is an optional approval lock on the models
a role may run. Unset, it leaves the catalogue unrestricted by deployment policy;
actor read access remains required. Once set, it maps each role to a list of
[`InferenceDeploymentApproval`](../../src/angee/agents/constants.py) entries,
which name a deployment rather than catalogue rows, so they can be written before
any row exists:

```yaml
ANGEE_INFERENCE_APPROVED_DEPLOYMENTS:
  mapping:
    - backend: ollama
      native_model: "qwen3:8b"
      endpoint: "http://localhost:11434/v1"
  recognition:
    - backend: ollama
      native_model: "glm-ocr:latest"
      endpoint: "http://localhost:11434/v1"
```

A deployment is approved when every key of one of its role's entries equals its
`deployment_identity()`. Pin `provider` to bind one provider account, and `model`
to bind one catalogue row. A role the lock does not name admits nothing, and a
malformed lock fails the `agents.E001` system check at startup. A step's picker
still offers models the lock refuses; saving the step's configuration and
`choose` refuse them. Endpoints compare in `InferenceBackend.endpoint`'s
canonical form, without a trailing slash: a provider with a blank base URL uses
its backend's default, such as Ollama's `http://localhost:11434/v1`. Provider and
credential persistence follows the
[Database routing rule](../backend/guidelines.md#rules).

[`InferenceBackend.is_transient_error`](../../src/angee/agents/backends.py)
classifies native HTTP 429/server errors and connection/timeout exceptions;
vendor adapters extend that policy with SDK exception types. Invalid local
timeout settings are terminal configuration errors. Adapter timestamps and
provider ids in the response are retained evidence, not stable hash or reuse keys.

[`normalize_inference_usage`](../../src/angee/agents/models.py) is the one
usage projection for direct requests and agent sessions. It emits non-zero
`input_tokens`, `output_tokens`, `tokens`, `requests`, and `tool_calls` values.
The [`agent_call` step](../../src/angee/workflows_agents/README.md#agent-call)
keeps a request's counters in its output's `usage`, even when the response
leads to the fallback.

The independent [`extraction`](../../src/angee/extraction/README.md) domain
uses `InferenceModel.infer` for grounded recognition and mapping. Its
[`workflows_extraction`](../../src/angee/workflows_extraction/README.md)
adapter owns the workflow graph and steps: `infer_evidence` reads a pinned
extraction revision, rechecks source access, and routes an unavailable model to
the `inference_failed` outcome with a reader-facing reason. Provider selection
and source retention stay with extraction and agents.

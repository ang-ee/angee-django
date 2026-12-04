"""Skill parsing, provider inference and the agent runtime registry."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import pytest
from anthropic.types import (
    Message,
    MessageDeltaUsage,
    RawContentBlockDeltaEvent,
    RawContentBlockStartEvent,
    RawContentBlockStopEvent,
    RawMessageDeltaEvent,
    RawMessageStartEvent,
    RawMessageStopEvent,
    RawMessageStreamEvent,
    TextBlock,
    TextDelta,
    Usage,
)
from asgiref.sync import async_to_sync
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from openai import AsyncOpenAI, DefaultHttpxClient
from openai.types.chat import ChatCompletion, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from openai.types.completion_usage import CompletionUsage
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelHTTPError,
    ModelOverloadedError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelRequestRejectedError,
    ModelServerError,
    ModelTimeoutError,
)
from pydantic_ai.messages import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage, RunUsage
from rebac import system_context
from typesafe_sdk import Choice as DecisionChoice
from typesafe_sdk import SystemOneResponse

from angee.agents.backends import InferenceBackend, InferenceDiagnostic, TransientInferenceError
from angee.agents.models import (
    IMAGE_INFERENCE_MODEL_USES,
    INFERENCE_OUTPUT_TOOL,
    TEXT_INFERENCE_MODEL_USES,
    InferenceFailure,
    InferenceModelStatus,
    InferenceModelUse,
    InferenceOutputError,
    check_inference_output_schema,
    classified_inference,
    decode_inference_output,
    normalize_inference_usage,
)
from angee.agents.models import Agent as AbstractAgent
from angee.agents.sdk_backends import SDKInferenceBackend
from angee.agents.testing.providers import make_provider as _provider
from angee.agents.testing.roles import Role
from angee.agents_integrate_anthropic.backend import AnthropicInferenceBackend
from angee.agents_integrate_ollama.backend import OllamaInferenceBackend
from angee.agents_integrate_openai.backend import OpenAIInferenceBackend
from angee.integrate.credentials import CredentialKind
from angee.integrate.testing.records import make_integration
from angee.integrate_vcs.testing import REPOS
from angee.integrate_vcs.testing import make_vcs_bridge as _vcs_bridge

InferenceModel = apps.get_model("agents", "InferenceModel")
InferenceProvider = apps.get_model("agents", "InferenceProvider")
Repository = apps.get_model("integrate_vcs", "Repository")
Skill = apps.get_model("agents", "Skill")
Source = apps.get_model("integrate_vcs", "Source")


SKILL_TREE = [
    {"path": "skills/calc/SKILL.md", "type": "blob", "oid": "a"},
    {"path": "skills/search/SKILL.md", "type": "blob", "oid": "b"},
    {"path": "skills/calc/README.md", "type": "blob", "oid": "c"},
]
SKILL_BLOBS = {
    "skills/calc/SKILL.md": "---\nname: Calculator\ndescription: arithmetic\n---\nbody",
    "skills/search/SKILL.md": "---\nname: Web Search\ndescription: search the web\n---\nbody",
}


def test_agent_runtime_registry_matches_implementation_keys() -> None:
    """Every selectable runtime declares the same stable key as its registry entry."""

    assert AbstractAgent._meta.get_field("runtime_class").check() == []


# --- Skill.parse_manifest (pure) ---------------------------------------------


def test_skill_manifest_reads_frontmatter() -> None:
    """The parser lifts name/description and keeps the rest as metadata."""

    descriptor = Skill.parse_manifest(b"---\nname: Calculator\ndescription: arithmetic\nversion: 2\n---\nbody")
    assert descriptor["name"] == "Calculator"
    assert descriptor["description"] == "arithmetic"
    assert descriptor["metadata"] == {"version": 2}


def test_skill_manifest_coerces_typed_values_json_safe() -> None:
    """An unquoted date becomes a ``date`` YAML-side; the parser keeps metadata JSON-safe."""

    descriptor = Skill.parse_manifest(b"---\nname: Dated\nreleased: 2024-01-15\n---\n")
    assert descriptor["metadata"] == {"released": "2024-01-15"}
    json.dumps(descriptor["metadata"])  # must not raise


def test_skill_manifest_tolerates_missing_or_malformed_frontmatter() -> None:
    """No frontmatter (or an unterminated block) yields an empty descriptor, not an error."""

    assert Skill.parse_manifest(b"# just a heading")["name"] == ""
    assert Skill.parse_manifest(b"---\nnot: [valid")["metadata"] == {}


# --- skill discovery ----------------------------------------------------------


def test_skill_source_refresh_materializes_and_prunes(db: None) -> None:
    """A skill source refresh walks the tree for ``SKILL.md`` and upserts/prunes rows."""

    del db
    vcs = _vcs_bridge("skills", config={"stub_repos": REPOS, "stub_tree": SKILL_TREE, "stub_blobs": SKILL_BLOBS})
    vcs.discover_repositories()
    with system_context(reason="test"):
        repository = Repository.objects.get(name="acme/widgets")
        source = Source.objects.create(repository=repository, kind="skill", path="skills")

    # README.md is ignored — only the two SKILL.md markers materialize.
    assert source.refresh() == 2
    with system_context(reason="test read"):
        skills = [(skill.name, skill.path) for skill in Skill.objects.filter(source=source).order_by("name")]
    assert skills == [("Calculator", "skills/calc"), ("Web Search", "skills/search")]

    # Drop the search skill from the tree → the next refresh prunes its row. Reload
    # the source so it reads the updated config fresh (the action path loads it anew),
    # rather than the related chain cached on this Python object.
    with system_context(reason="test"):
        vcs.config = {"stub_repos": REPOS, "stub_tree": SKILL_TREE[:1], "stub_blobs": SKILL_BLOBS}
        vcs.save(update_fields=["config", "updated_at"])
        source = Source.objects.get(pk=source.pk)
    assert source.refresh() == 1
    with system_context(reason="test read"):
        assert [skill.name for skill in Skill.objects.filter(source=source)] == ["Calculator"]


# --- inference catalogue sync -------------------------------------------------


def test_inference_provider_refresh_upserts_models(db: None) -> None:
    """Refreshing a provider upserts one ``InferenceModel`` per advertised spec."""

    del db
    provider = _provider(
        "anthropic",
        backend_class="stub_inference",
        name="Anthropic",
        config={
            "stub_models": [
                {
                    "handle": "claude-opus-4-8",
                    "display_name": "Claude Opus 4.8",
                    "model_use": "chat",
                    "context_window": 200000,
                },
                {"handle": "claude-haiku-4-5", "model_use": "chat"},
            ]
        },
    )

    assert provider.refresh_models() == 2
    with system_context(reason="test read"):
        models = {model.name: model for model in InferenceModel.objects.filter(provider=provider)}
    assert set(models) == {"claude-opus-4-8", "claude-haiku-4-5"}
    assert models["claude-opus-4-8"].display_name == "Claude Opus 4.8"
    assert models["claude-opus-4-8"].context_window == 200000
    # The spec omits display_name → it defaults to the wire handle.
    assert models["claude-haiku-4-5"].display_name == "claude-haiku-4-5"


def test_inference_provider_materializes_backend_defaults(db: None) -> None:
    """Provider backend defaults land on direct child-row creates."""

    del db
    provider = make_integration(
        "provider-defaults",
        model=InferenceProvider,
        backend_class="anthropic",
    )

    assert provider.name == "Anthropic"


def test_manual_backend_advertises_no_models(db: None) -> None:
    """The built-in ``manual`` backend lists nothing — its catalogue is hand-curated."""

    del db
    provider = _provider("manual-vendor", backend_class="manual", name="Manual")
    assert provider.refresh_models() == 0
    with system_context(reason="test read"):
        assert InferenceModel.objects.filter(provider=provider).count() == 0


def test_sdk_backend_loads_client_class_by_dotted_path() -> None:
    """SDK backends declare their client class path; the shared base imports it."""

    class DemoSDKBackend(SDKInferenceBackend):
        label = "Demo"
        client_class_path = "types.SimpleNamespace"
        sdk_package_name = "types"

    assert DemoSDKBackend(SimpleNamespace())._load_client_class() is SimpleNamespace


def test_sdk_backend_client_class_override_skips_dotted_import() -> None:
    """Tests and custom backends can still inject a client class directly."""

    class DemoSDKBackend(SDKInferenceBackend):
        label = "Demo"
        client_class = SimpleNamespace
        client_class_path = "missing_provider_sdk.Client"
        sdk_package_name = "missing-provider-sdk"

        def _client_kwargs(self, *, credential: Any | None = None) -> dict[str, Any]:
            del credential
            return {}

    assert type(DemoSDKBackend(SimpleNamespace()).client()).__name__ == "SimpleNamespace"


def test_sdk_backend_wraps_missing_client_package_error() -> None:
    """Missing SDK imports fail with the backend's install hint."""

    class MissingSDKBackend(SDKInferenceBackend):
        label = "Missing"
        client_class_path = "missing_provider_sdk.Client"
        sdk_package_name = "missing-provider-sdk"

    with pytest.raises(RuntimeError, match="missing-provider-sdk.*Missing inference backend"):
        MissingSDKBackend(SimpleNamespace())._load_client_class()


def test_sdk_backend_still_requires_a_credential_by_default() -> None:
    """The no-auth SDK seam does not weaken credential-requiring backends."""

    class RequiredSDKBackend(SDKInferenceBackend):
        label = "Required"

    with pytest.raises(ValueError, match="Required inference requires an attached credential"):
        RequiredSDKBackend(SimpleNamespace(credential=None))._credential_auth()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("extra_body", {"model": "unchecked-model"}),
        ("extra_headers", {"Authorization": "Bearer unchecked"}),
        ("extra_query", {"api-version": "unchecked"}),
    ],
)
def test_inference_backend_rejects_caller_transport_overrides(key: str, value: object) -> None:
    """Request settings cannot bypass the approved provider deployment."""

    backend = InferenceBackend(SimpleNamespace())

    with pytest.raises(ValueError, match="cannot override provider transport"):
        backend.request_settings({key: value})  # type: ignore[typeddict-item]


def test_normalize_inference_usage_accepts_run_usage_and_tool_calls() -> None:
    """Session and direct inference share every workflow budget axis."""

    assert normalize_inference_usage(RunUsage(input_tokens=3, output_tokens=2, requests=2, tool_calls=1)) == {
        "input_tokens": 3,
        "output_tokens": 2,
        "tokens": 5,
        "requests": 2,
        "tool_calls": 1,
    }


def test_ollama_request_settings_admit_only_deployment_keep_alive() -> None:
    """The Ollama owner admits its one named extra-body extension only."""

    backend = OllamaInferenceBackend(SimpleNamespace(config={"keep_alive": "7m"}))

    assert backend.request_settings({"extra_body": {"keep_alive": "7m"}})["extra_body"] == {"keep_alive": "7m"}
    with pytest.raises(ValueError, match="do not admit extra_body keys"):
        backend.request_settings({"extra_body": {"model": "unchecked-model"}})
    with pytest.raises(ValueError, match="cannot override provider transport"):
        backend.request_settings({"extra_headers": {"Authorization": "Bearer unchecked"}})


def test_ollama_backend_keeps_an_explicit_gateway_credential() -> None:
    """An attached credential wins over Ollama's unauthenticated fallback."""

    freshened: list[bool] = []
    credential = SimpleNamespace(
        kind=CredentialKind.STATIC_TOKEN,
        ensure_fresh=lambda **kwargs: freshened.append(True),
        secret_value=lambda: "gateway-key",
    )
    backend = OllamaInferenceBackend(SimpleNamespace(credential=None))

    assert backend._credential_auth(credential=credential) == {"api_key": "gateway-key"}
    assert freshened == [True]


def test_ollama_backend_owns_protocol_details_and_provider_identity() -> None:
    """The compatible subclass owns its JSON envelope and provider identity."""

    assert OllamaInferenceBackend._build_model is not OpenAIInferenceBackend._build_model
    assert OllamaInferenceBackend.effective_defaults() == {
        "name": "Ollama",
        "status": "draft",
        "vendor": "ollama",
    }


@pytest.mark.parametrize("generation_limit", [2048, "2048", 2048.0])
def test_ollama_backend_accepts_exact_integral_generation_limits(generation_limit: object) -> None:
    backend = OllamaInferenceBackend(
        SimpleNamespace(credential=None, base_url="", config={"generation_limit": generation_limit})
    )

    assert backend.request_settings(None)["max_tokens"] == 2048


def test_ollama_backend_extends_the_native_provider_profile() -> None:
    """Models bind pydantic-ai's Ollama provider; the backend adds only its output envelope."""

    backend = OllamaInferenceBackend(SimpleNamespace(credential=None, base_url="", config={}))
    model = backend._build_model("qwen3:8b", AsyncOpenAI(api_key="not-required", base_url=backend.default_base_url))

    assert model.system == "ollama"
    assert model.profile["supports_json_schema_output"] is True
    assert model.profile["openai_supports_strict_tool_definition"] is False
    assert model.profile["native_output_requires_schema_in_instructions"] is True
    assert model.profile["default_structured_output_mode"] == "native"


def test_openai_model_filtering_admits_chat_and_embeddings() -> None:
    """Hosted discovery admits embeddings alongside the existing chat prefixes."""

    backend = OpenAIInferenceBackend(SimpleNamespace(config={}, base_url=""))

    assert backend._is_catalogue_model("gpt-4.1") is True
    assert backend._is_catalogue_model("llama3.2:latest") is False
    assert backend._is_catalogue_model("text-embedding-3-large") is True


@pytest.mark.parametrize("base_url", ["", "https://api.openai.com/v1", "https://API.OpenAI.COM./v1/"])
def test_openai_hosted_endpoints_require_owned_credentials(base_url: str, monkeypatch: Any) -> None:
    """An ambient SDK key never substitutes for hosted-provider credentials."""

    monkeypatch.setenv("OPENAI_API_KEY", "ambient-key-must-not-be-used")
    backend = OpenAIInferenceBackend(SimpleNamespace(credential=None, base_url=base_url, config={}))
    assert backend.requires_credential
    with pytest.raises(ValueError, match="requires an attached credential"):
        backend._client_kwargs()
    with pytest.raises(ValueError, match="requires an attached credential"):
        backend._async_client_kwargs()
    assert not backend._is_catalogue_model("llama3.2:latest")


@pytest.mark.parametrize("attached", [False, True])
def test_openai_compatible_endpoint_binds_owned_auth_sync_and_async(attached: bool, monkeypatch: Any) -> None:
    """Explicit compatible deployments use an attached key or a harmless SDK placeholder."""

    monkeypatch.setenv("OPENAI_API_KEY", "ambient-key-must-not-be-used")
    credential = (
        SimpleNamespace(
            kind=CredentialKind.STATIC_TOKEN,
            ensure_fresh=lambda: None,
            secret_value=lambda: "gateway-key",
        )
        if attached
        else None
    )
    provider = SimpleNamespace(credential=credential, base_url="https://gateway.example.test/v1", config={})
    backend = OpenAIInferenceBackend(provider)
    expected_key = "gateway-key" if attached else "not-required"
    assert not backend.requires_credential
    client = backend.client()
    try:
        assert client.api_key == expected_key
        assert str(client.base_url) == "https://gateway.example.test/v1/"
    finally:
        client.close()
    captured = []

    def async_client(**kwargs: Any) -> AsyncOpenAI:
        captured.append(kwargs)
        return AsyncOpenAI(**kwargs)

    backend.async_client_class = async_client

    async def bind() -> None:
        async with backend.model("llama3.2:latest"):
            pass

    async_to_sync(bind)()
    assert captured == [{"api_key": expected_key, "base_url": provider.base_url}]


def test_openai_compatible_model_discovery_keeps_config_and_deny_policy(monkeypatch: Any) -> None:
    """Compatible catalogues admit llama while explicit filters and deny rules still win."""

    provider = SimpleNamespace(credential=None, base_url="https://gateway.example.test/v1", config={})
    backend = OpenAIInferenceBackend(provider)
    client = SimpleNamespace(
        models=SimpleNamespace(
            list=lambda: [
                SimpleNamespace(id="llama3.2:latest"),
                SimpleNamespace(id="text-embedding-3-large"),
            ]
        )
    )
    monkeypatch.setattr(backend, "client", lambda: nullcontext(client))
    assert [spec.handle for spec in backend.list_models()] == [
        "llama3.2:latest",
        "openai/llama3.2:latest",
        "text-embedding-3-large",
        "openai/text-embedding-3-large",
    ]
    provider.config = {"model_allow_prefixes": ["gpt-"]}
    assert backend.list_models() == []
    provider.config = {"model_allow_prefixes": [], "model_deny_prefixes": ["llama"]}
    assert not backend._is_catalogue_model("llama3.2:latest")
    provider.config = {"model_deny_prefixes": ["text-embedding-"]}
    assert not backend._is_catalogue_model("text-embedding-3-large")


@pytest.mark.parametrize(
    "base_url, ready", [("", False), ("https://api.openai.com/v1", False), ("https://gateway.example.test/v1", True)]
)
@pytest.mark.parametrize("renders_service", [False, True])
def test_openai_endpoint_credential_policy_is_shared_with_agent_readiness(
    base_url: str,
    ready: bool,
    renders_service: bool,
) -> None:
    """No-auth SDK deployments are ready only for runtimes that consume them in-process."""

    provider = SimpleNamespace(credential=None, base_url=base_url, config={})
    provider.backend = OpenAIInferenceBackend(provider)
    agent = SimpleNamespace(
        model_id=1,
        model=SimpleNamespace(provider=provider),
        runtime_backend=SimpleNamespace(renders_service=renders_service),
        inference_credential_for_runtime=lambda: None,
    )
    assert AbstractAgent.inference_credential_ready(agent) is (ready and not renders_service)


class _FakeModelPage:
    """SDK-shaped iterable page over one or more model batches."""

    def __init__(self, *pages: list[Any]) -> None:
        self.pages = pages

    def __iter__(self) -> Iterator[Any]:
        for page in self.pages:
            yield from page


class _FakeAnthropicModels:
    """Small fake for the Anthropic SDK models resource."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.calls: list[dict[str, Any]] = []

    def list(self, **kwargs: Any) -> _FakeModelPage:
        """Return SDK-shaped model pages."""

        self.calls.append(kwargs)
        return _FakeModelPage(
            [
                SimpleNamespace(
                    id="claude-sonnet-4-6",
                    display_name="Claude Sonnet 4.6",
                    max_input_tokens=200000,
                    max_tokens=64000,
                    capabilities={"vision": True},
                )
            ],
            [
                SimpleNamespace(
                    id="claude-opus-4-8",
                    display_name="Claude Opus 4.8",
                    max_input_tokens=200000,
                    max_tokens=32000,
                    capabilities={"vision": True},
                )
            ],
        )


class _FakeAnthropicMessages:
    """Small fake for the Anthropic SDK messages resource."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        """Record a message request and return an SDK-shaped response."""

        self.calls.append(kwargs)
        return Message(
            id="msg_1",
            type="message",
            role="assistant",
            model="claude-sonnet-4-6",
            content=[TextBlock(type="text", text="pong")],
            stop_reason="end_turn",
            stop_sequence=None,
            usage=Usage(input_tokens=3, output_tokens=1),
        )


def _anthropic_event_stream(message: Message) -> bytes:
    """Encode an SDK message as the server-sent events of a streamed Messages response."""

    events: list[RawMessageStreamEvent] = [
        RawMessageStartEvent(type="message_start", message=message.model_copy(update={"content": []})),
    ]
    for index, block in enumerate(message.content):
        assert isinstance(block, TextBlock)
        events += [
            RawContentBlockStartEvent(
                type="content_block_start", index=index, content_block=TextBlock(type="text", text="")
            ),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=index, delta=TextDelta(type="text_delta", text=block.text)
            ),
            RawContentBlockStopEvent(type="content_block_stop", index=index),
        ]
    events += [
        RawMessageDeltaEvent.model_validate(
            {
                "type": "message_delta",
                "delta": {"stop_reason": message.stop_reason, "stop_sequence": message.stop_sequence},
                "usage": MessageDeltaUsage(output_tokens=message.usage.output_tokens),
            }
        ),
        RawMessageStopEvent(type="message_stop"),
    ]
    return b"".join(f"event: {event.type}\ndata: {event.model_dump_json()}\n\n".encode() for event in events)


class _FakeAnthropicClient:
    """Small fake for ``anthropic.Anthropic``."""

    instances: list[Any] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.models = _FakeAnthropicModels(self)
        self.messages = _FakeAnthropicMessages(self)
        self.instances.append(self)


class _FakeOpenAIModels:
    """Small fake for the OpenAI SDK models resource."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.calls: list[dict[str, Any]] = []

    def list(self, **kwargs: Any) -> _FakeModelPage:
        """Return SDK-shaped model pages."""

        self.calls.append(kwargs)
        return _FakeModelPage(
            [
                SimpleNamespace(
                    id="gpt-4.1",
                    owned_by="openai",
                ),
                SimpleNamespace(id="text-embedding-3-large", owned_by="openai"),
            ],
            [
                SimpleNamespace(id="gpt-4.2", owned_by="openai"),
                SimpleNamespace(id="gpt-image-1", owned_by="openai"),
                SimpleNamespace(id="gpt-4o-transcribe", owned_by="openai"),
            ],
        )


class _FakeOpenAICompletions:
    """Small fake for the OpenAI SDK chat completions resource."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        """Record a chat completion request and return an SDK-shaped response."""

        self.calls.append(kwargs)
        return ChatCompletion(
            id="chatcmpl_1",
            choices=[
                Choice(
                    finish_reason="stop",
                    index=0,
                    message=ChatCompletionMessage(role="assistant", content="pong"),
                )
            ],
            created=1,
            model="gpt-4.1",
            object="chat.completion",
            usage=CompletionUsage(prompt_tokens=3, completion_tokens=1, total_tokens=4),
        )


class _FakeOpenAIChat:
    """Small fake for the OpenAI SDK chat resource."""

    def __init__(self, client: Any) -> None:
        self.completions = _FakeOpenAICompletions(client)


class _FakeOpenAIClient:
    """Small fake for ``openai.OpenAI``."""

    instances: list[Any] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.models = _FakeOpenAIModels(self)
        self.chat = _FakeOpenAIChat(self)
        self.instances.append(self)


def test_anthropic_backend_refresh_syncs_native_and_broker_models(
    db: None,
    monkeypatch: Any,
) -> None:
    """Anthropic model sync emits native and broker-prefixed handles from the SDK."""

    del db
    _FakeAnthropicClient.instances.clear()
    monkeypatch.setattr(AnthropicInferenceBackend, "client_class", _FakeAnthropicClient)
    provider = _provider(
        "anthropic-sdk",
        backend_class="anthropic",
        name="Anthropic",
        material={"api_key": "api-key"},
    )

    assert provider.refresh_models() == 4

    client = _FakeAnthropicClient.instances[-1]
    assert client.closed
    assert client.kwargs == {"api_key": "api-key"}
    assert client.models.calls == [{"limit": 1000}]
    with system_context(reason="test read"):
        models = {model.name: model for model in InferenceModel.objects.filter(provider=provider)}
    assert set(models) == {
        "claude-sonnet-4-6",
        "anthropic/claude-sonnet-4-6",
        "claude-opus-4-8",
        "anthropic/claude-opus-4-8",
    }
    assert models["claude-sonnet-4-6"].display_name == "Claude Sonnet 4.6"
    assert models["claude-sonnet-4-6"].context_window == 200000
    assert models["claude-sonnet-4-6"].max_output_tokens == 64000
    assert models["anthropic/claude-sonnet-4-6"].display_name == "Claude Sonnet 4.6 (anthropic)"
    assert models["anthropic/claude-sonnet-4-6"].config["provider_model"] == "claude-sonnet-4-6"
    assert models["claude-opus-4-8"].display_name == "Claude Opus 4.8"


def test_anthropic_model_chat_uses_native_messages_and_strips_broker_prefix(db, inference_http):
    provider = _provider("anthropic-chat", backend_class="anthropic", name="Anthropic", material={"api_key": "api-key"})
    with system_context(reason="test anthropic chat"):
        model = InferenceModel.objects.create(provider=provider, name="anthropic/claude-sonnet-4-6")
    response = model.chat(
        [ModelRequest(parts=[SystemPromptPart("Policy"), SystemPromptPart("Be brief."), UserPromptPart("Ping")])],
        model_settings={"max_tokens": 12, "temperature": 0.2, "top_p": 0.9},
    )
    requests, clients = inference_http
    payload = json.loads(requests[-1].content)
    assert payload["model"] == "claude-sonnet-4-6"
    assert payload["messages"] == [{"role": "user", "content": [{"type": "text", "text": "Ping"}]}]
    assert payload["max_tokens"] == 12
    assert payload["temperature"] == 0.2
    assert payload["top_p"] == 0.9
    assert "Policy" in json.dumps(payload["system"])
    assert "Be brief." in json.dumps(payload["system"])
    assert response.text == "pong"
    assert response.usage.input_tokens == 3
    assert response.usage.output_tokens == 1
    assert response.provider_response_id == "msg_1"
    assert all(client.is_closed() for client in clients)


def test_anthropic_backend_uses_auth_token_for_oauth_credentials(db, inference_http):
    from angee.agents.runtimes import ANTHROPIC_OAUTH_SYSTEM_PREAMBLE

    provider = _provider(
        "anthropic-oauth-chat",
        kind=CredentialKind.OAUTH,
        backend_class="anthropic",
        name="Anthropic",
        material={"access_token": "oauth-token"},
    )
    with system_context(reason="test anthropic oauth chat"):
        model = InferenceModel.objects.create(provider=provider, name="claude-sonnet-4-6")
    assert model.chat([ModelRequest(parts=[UserPromptPart("Ping")])]).text == "pong"
    requests, clients = inference_http
    assert requests[-1].headers["authorization"] == "Bearer oauth-token"
    assert "oauth-2025-04-20" in requests[-1].headers["anthropic-beta"]
    assert json.loads(requests[-1].content)["system"][0] == {"type": "text", "text": ANTHROPIC_OAUTH_SYSTEM_PREAMBLE}
    assert all(client.is_closed() for client in clients)


def test_openai_backend_refresh_syncs_native_and_broker_models(
    db: None,
    monkeypatch: Any,
) -> None:
    """OpenAI model sync emits native and broker-prefixed handles from the SDK."""

    del db
    _FakeOpenAIClient.instances.clear()
    monkeypatch.setattr(OpenAIInferenceBackend, "client_class", _FakeOpenAIClient)
    provider = _provider(
        "openai-sdk",
        backend_class="openai",
        name="OpenAI",
        material={"api_key": "api-key"},
    )

    assert provider.refresh_models() == 6

    client = _FakeOpenAIClient.instances[-1]
    assert client.closed
    assert client.kwargs == {"api_key": "api-key"}
    assert client.models.calls == [{}]
    with system_context(reason="test read"):
        models = {model.name: model for model in InferenceModel.objects.filter(provider=provider)}
    assert set(models) == {
        "gpt-4.1",
        "openai/gpt-4.1",
        "gpt-4.2",
        "openai/gpt-4.2",
        "text-embedding-3-large",
        "openai/text-embedding-3-large",
    }
    for name in ("text-embedding-3-large", "openai/text-embedding-3-large"):
        assert models[name].model_use == InferenceModelUse.EMBEDDING
        assert "embedding_dimensions" not in models[name].capabilities
        assert models[name].context_window == 8192
    assert models["gpt-4.1"].display_name == "gpt-4.1"
    assert models["gpt-4.1"].config == {
        "provider_model": "gpt-4.1",
        "source": "openai",
        "owned_by": "openai",
    }
    assert models["openai/gpt-4.1"].display_name == "gpt-4.1 (openai)"
    assert models["openai/gpt-4.1"].config["provider_model"] == "gpt-4.1"
    assert models["gpt-4.2"].display_name == "gpt-4.2"


@pytest.mark.parametrize("base_url", ["", "http://ollama.internal:11434/v1", "https://models.example.invalid/ollama/v1"])
def test_ollama_backend_lists_tagged_models_without_a_credential(monkeypatch: Any, base_url: str) -> None:
    """Ollama uses its native show endpoint once per physical listed model."""

    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if request.url.path.endswith("/v1/models"):
            return httpx2.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {"id": "llama3.2:latest", "object": "model", "owned_by": "library"},
                        {"id": "nomic-embed-text:latest", "object": "model", "owned_by": "library"},
                        {"id": "qwen2.5-coder:7b", "object": "model", "owned_by": "library"},
                    ],
                },
            )
        assert request.url.path.endswith("/api/show")
        model_id = json.loads(request.content)["model"]
        if model_id == "nomic-embed-text:latest":
            return httpx2.Response(503, json={"error": "native metadata unavailable"})
        if model_id == "llama3.2:latest":
            return httpx2.Response(
                200,
                json={
                    "details": {"family": "llama"},
                    "model_info": {"llama.context_length": 131072},
                    "parameters": "temperature 0.8\nnum_ctx 32768",
                },
            )
        return httpx2.Response(
            200,
            json={
                "details": {},
                "model_info": {
                    "qwen.context_length": 65536,
                    "qwen.vision.context_length": 8192,
                },
            },
        )

    http_client = DefaultHttpxClient(transport=httpx2.MockTransport(handle), trust_env=False, follow_redirects=False)
    backend = OllamaInferenceBackend(SimpleNamespace(credential=None, base_url=base_url, config={}))
    monkeypatch.setattr("openai.DefaultHttpxClient", lambda **kwargs: http_client)
    try:
        specs = backend.list_models()
    finally:
        http_client.close()

    assert [spec.handle for spec in specs] == [
        "llama3.2:latest",
        "ollama/llama3.2:latest",
        "nomic-embed-text:latest",
        "ollama/nomic-embed-text:latest",
        "qwen2.5-coder:7b",
        "ollama/qwen2.5-coder:7b",
    ]
    assert {spec.config["source"] for spec in specs} == {"ollama"}
    assert all(spec.model_use == "" for spec in specs)
    assert all("model_use" not in spec.upsert_defaults() for spec in specs)
    assert [json.loads(request.content)["model"] for request in requests[1:]] == [
        "llama3.2:latest",
        "nomic-embed-text:latest",
        "qwen2.5-coder:7b",
    ]
    endpoint = base_url or OllamaInferenceBackend.default_base_url
    assert [str(request.url) for request in requests] == (
        [f"{endpoint}/models"] + [f"{endpoint.removesuffix('/v1')}/api/show"] * 3
    )
    by_handle = {spec.handle: spec for spec in specs}
    assert by_handle["llama3.2:latest"].context_window == 131072
    assert by_handle["ollama/llama3.2:latest"].context_window == 131072
    assert by_handle["llama3.2:latest"].config["ollama_num_ctx"] == 32768
    assert by_handle["ollama/llama3.2:latest"].config["ollama_num_ctx"] == 32768
    assert by_handle["nomic-embed-text:latest"].context_window == 0
    assert by_handle["qwen2.5-coder:7b"].context_window == 0
    assert all(spec.max_output_tokens == 0 for spec in specs)


@pytest.mark.parametrize(
    "capabilities, expected_use",
    [
        (["completion"], "chat"),
        (["completion", "vision", "tools"], "multimodal"),
        (["embedding"], "embedding"),
        (["embedding", "vision"], "embedding"),
        (["embedding", "completion"], "embedding"),
        (["completion", "decision"], "decision"),
        (["completion", "vision", "tools", "decision"], "decision"),
        (None, ""),
        ([], ""),
        (["tools", "thinking"], ""),
        (["vision"], ""),
        ("completion", ""),
        (["completion", {}], ""),
    ],
)
def test_ollama_discovery_uses_native_capabilities_without_name_guesses(
    monkeypatch: Any, capabilities: Any, expected_use: str,
) -> None:
    """Native modality reaches both handles; unknown metadata contributes no override."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(200, json={"data": [{"id": "opaque-model:latest", "object": "model"}]})
        return httpx2.Response(200, json={} if capabilities is None else {"capabilities": capabilities})

    with DefaultHttpxClient(transport=httpx2.MockTransport(handle)) as http_client:
        monkeypatch.setattr("openai.DefaultHttpxClient", lambda **kwargs: http_client)
        backend = OllamaInferenceBackend(SimpleNamespace(credential=None, base_url="", config={}))
        specs = backend.list_models()

    assert [spec.handle for spec in specs] == ["opaque-model:latest", "ollama/opaque-model:latest"]
    assert [spec.model_use for spec in specs] == [expected_use, expected_use]
    assert all(("model_use" in spec.upsert_defaults()) is bool(expected_use) for spec in specs)


def test_ollama_refresh_repairs_alias_uses_and_preserves_curated_defaults(
    db: None, monkeypatch: Any, settings: Any,
) -> None:
    """Native discovery repairs fallback candidates without changing preferred deployments."""

    provider = _provider("ollama-capabilities", backend_class="ollama", credential=None)
    with system_context(reason="test.agents.ollama.curated_models"):
        glm = InferenceModel.objects.create(
            provider=provider, name="glm-ocr:latest", model_use=InferenceModelUse.MULTIMODAL,
            context_window=131072, config={"source": "ollama", "provider_model": "glm-ocr:latest"},
        )
        qwen = InferenceModel.objects.create(provider=provider, name="qwen2.5:latest", is_default=True)
        InferenceModel.objects.create(provider=provider, name="ollama/glm-ocr:latest")
        InferenceModel.objects.create(provider=provider, name="nomic-embed-text:latest")
        InferenceModel.objects.create(provider=provider, name="ollama/nomic-embed-text:latest")
    capabilities = {
        "glm-ocr:latest": ["completion", "vision"],
        "qwen2.5:latest": ["completion", "tools"],
        "nomic-embed-text:latest": ["embedding"],
    }
    metadata = "native"

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(200, json={"data": [{"id": name, "object": "model"} for name in capabilities]})
        assert request.url.path.endswith("/api/show")
        if metadata == "failed":
            return httpx2.Response(503, json={"error": "metadata unavailable"})
        if metadata == "missing":
            return httpx2.Response(200, json={})
        return httpx2.Response(200, json={"capabilities": capabilities[json.loads(request.content)["model"]]})

    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    clients = []

    def client_factory(**kwargs):
        client = DefaultHttpxClient(transport=httpx2.MockTransport(handle), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr("openai.DefaultHttpxClient", client_factory)
    for metadata in ("native", "missing", "failed"):
        assert provider.refresh_models() == 6
        with system_context(reason="test.agents.ollama.refreshed_models"):
            models = {model.name: model for model in InferenceModel.objects.filter(provider=provider)}
        assert models[glm.name].pk == glm.pk
        assert models[glm.name].context_window == 131072
        assert models[glm.name].model_use == models[f"ollama/{glm.name}"].model_use == InferenceModelUse.MULTIMODAL
        assert models["nomic-embed-text:latest"].model_use == InferenceModelUse.EMBEDDING
        assert models["ollama/nomic-embed-text:latest"].model_use == InferenceModelUse.EMBEDDING
        assert [model.name for model in models.values() if model.is_default] == [qwen.name]
        mapping = tuple(InferenceModel.objects.usable(provider.owner, Role.MAPPING))
        recognition = tuple(InferenceModel.objects.usable(provider.owner, Role.RECOGNITION))
        assert mapping[0].pk == qwen.pk
        assert {model.name for model in mapping} == {
            glm.name, f"ollama/{glm.name}", qwen.name, f"ollama/{qwen.name}",
        }
        assert {model.name for model in recognition} == {glm.name, f"ollama/{glm.name}"}
    assert len(clients) == 3
    assert all(client.is_closed for client in clients)


def test_openai_backend_rejects_oauth_credentials(
    db: None,
    monkeypatch: Any,
) -> None:
    """The OpenAI SDK backend is explicit about accepting static API keys only."""

    del db
    _FakeOpenAIClient.instances.clear()
    monkeypatch.setattr(OpenAIInferenceBackend, "client_class", _FakeOpenAIClient)
    provider = _provider(
        "openai-oauth-chat",
        kind=CredentialKind.OAUTH,
        backend_class="openai",
        name="OpenAI",
        material={"access_token": "oauth-token"},
    )
    with system_context(reason="test openai oauth rejection"):
        model = InferenceModel.objects.create(provider=provider, name="gpt-4.1")

    with pytest.raises(ValueError, match="does not support OAuth"):
        model.chat([ModelRequest(parts=[UserPromptPart("Ping")])])
    assert _FakeOpenAIClient.instances == []


def test_openai_model_chat_uses_native_messages_and_strips_broker_prefix(db, inference_http):
    provider = _provider("openai-chat", backend_class="openai", name="OpenAI", material={"api_key": "api-key"})
    with system_context(reason="test openai chat"):
        model = InferenceModel.objects.create(provider=provider, name="openai/gpt-4.1")
    response = model.chat(
        [ModelRequest(parts=[SystemPromptPart("Policy"), UserPromptPart("Ping")])],
        model_settings={"max_tokens": 12, "temperature": 0.2, "top_p": 0.9},
    )
    requests, clients = inference_http
    payload = json.loads(requests[-1].content)
    assert payload["model"] == "gpt-4.1"
    assert payload["messages"] == [{"role": "system", "content": "Policy"}, {"role": "user", "content": "Ping"}]
    assert payload["max_tokens"] == 12
    assert "max_completion_tokens" not in payload
    assert payload["temperature"] == 0.2 and payload["top_p"] == 0.9
    assert response.text == "pong" and isinstance(response.parts[0], TextPart)
    assert response.usage.input_tokens == 3 and response.usage.output_tokens == 1
    assert response.provider_response_id == "chatcmpl_1"
    assert all(client.is_closed() for client in clients)


def test_openai_backend_can_configure_max_completion_tokens(db, inference_http):
    provider = _provider(
        "openai-max-completion",
        backend_class="openai",
        name="OpenAI",
        material={"api_key": "api-key"},
        config={"max_tokens_param": "max_completion_tokens"},
    )
    with system_context(reason="test openai max tokens"):
        model = InferenceModel.objects.create(provider=provider, name="gpt-4.1")
    assert model.chat([ModelRequest(parts=[UserPromptPart("Ping")])], model_settings={"max_tokens": 8}).text == "pong"
    requests, clients = inference_http
    payload = json.loads(requests[-1].content)
    assert payload["max_completion_tokens"] == 8 and "max_tokens" not in payload
    assert all(client.is_closed() for client in clients)


@pytest.mark.parametrize("base_url", ["", "http://ollama.internal:11434/v1", "https://models.example.invalid/ollama/v1"])
def test_ollama_backend_translates_native_thinking_setting(db, inference_http, base_url):
    """Ollama maps deployment and analytical defaults onto its SDK request."""

    provider = _provider(
        "ollama-chat",
        backend_class="ollama",
        name="Ollama",
        credential=None,
        base_url=base_url,
        config={"keep_alive": "7m", "generation_limit": 2048},
    )

    response = provider.chat(
        model="qwen3.6:35b-a3b",
        messages=[ModelRequest(parts=[UserPromptPart("Map retained evidence")])],
        model_settings={"temperature": 0, "thinking": False},
    )

    requests, clients = inference_http
    assert str(requests[-1].url) == f"{base_url or OllamaInferenceBackend.default_base_url}/chat/completions"
    payload = json.loads(requests[-1].content)
    assert payload["reasoning_effort"] == "none"
    assert payload["max_tokens"] == 2048
    assert payload["temperature"] == 0
    assert payload["keep_alive"] == "7m"
    assert "think" not in payload
    assert response.text == "pong"
    assert all(client.is_closed() for client in clients)


@pytest.mark.parametrize(
    "base_url",
    [
        "http:///v1",
        "ftp://localhost/v1",
        "http://user:pass@localhost/v1",
        "http://localhost/v1?token=secret",
        "http://localhost/v1#fragment",
        "http://localhost:0/v1",
        "http://localhost:65536/v1",
    ],
)
def test_ollama_backend_rejects_invalid_endpoints(base_url: str) -> None:
    backend = OllamaInferenceBackend(SimpleNamespace(credential=None, base_url=base_url, config={}))

    with pytest.raises(ValueError, match="HTTP.*endpoint"):
        backend._client_kwargs()


def test_ollama_backend_disables_environment_proxies_for_both_sdk_clients(
    monkeypatch: Any,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    # The backend imports the SDK's client hooks when it binds a client.
    monkeypatch.setattr("openai.DefaultHttpxClient", lambda **kwargs: calls.append(("sync", kwargs)) or object())
    monkeypatch.setattr("openai.DefaultAsyncHttpxClient", lambda **kwargs: calls.append(("async", kwargs)) or object())
    backend = OllamaInferenceBackend(SimpleNamespace(credential=None, base_url="https://ollama.internal/v1", config={}))

    assert backend._client_kwargs()["max_retries"] == 0
    assert backend._async_client_kwargs()["max_retries"] == 0

    assert calls == [
        ("sync", {"trust_env": False, "follow_redirects": False}),
        ("async", {"trust_env": False, "follow_redirects": False}),
    ]


@pytest.mark.parametrize("failure", ["timeout", "unavailable"])
def test_ollama_backend_does_not_repeat_failed_native_requests(monkeypatch, failure):
    """A bounded call reaches the local runner once, even for SDK-retryable errors."""

    requests = []

    async def respond(self, request):
        transport_http = httpx2 if isinstance(request, httpx2.Request) else httpx
        requests.append(request)
        if failure == "timeout":
            raise transport_http.ReadTimeout("local runner is busy", request=request)
        return transport_http.Response(
            503, json={"error": {"message": "local runner is busy", "type": "test"}}, request=request,
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", respond)
    backend = OllamaInferenceBackend(SimpleNamespace(credential=None, base_url="", config={}))

    with pytest.raises(ModelAPIError) as error:
        backend.chat(
            "local-model", [ModelRequest(parts=[UserPromptPart("Synthetic bounded request")])],
            model_settings={"timeout": 30},
        )

    assert len(requests) == 1
    assert requests[0].extensions["timeout"]["read"] == 30
    assert backend.is_transient_error(error.value)


@pytest.mark.parametrize("generation_limit", [0, -1, True, "unbounded", 1.5, "1.5", float("inf"), float("nan")])
def test_ollama_backend_rejects_invalid_generation_limits(generation_limit: object) -> None:
    backend = OllamaInferenceBackend(
        SimpleNamespace(credential=None, base_url="", config={"generation_limit": generation_limit})
    )

    with pytest.raises(ValueError, match="positive integer"):
        backend.request_settings(None)


@pytest.fixture()
def inference_http(monkeypatch, request):
    """Exercise real SDK/native adapters while replacing only HTTP transport."""
    from django.utils.module_loading import import_string

    scenario = getattr(request, "param", "success")
    requests = []
    clients = []

    async def respond(self, request):
        content = b"".join([chunk async for chunk in request.stream])
        requests.append(httpx2.Request(request.method, request.url, headers=request.headers, content=content))
        if isinstance(scenario, int):
            return httpx2.Response(
                scenario, json={"error": {"message": "provider rejected request", "type": "test"}}, request=request
            )
        if scenario == "tool":
            return httpx2.Response(
                200,
                json={
                    "id": "call-response",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gpt-4.1",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call-1",
                                        "type": "function",
                                        "function": {"name": "lookup", "arguments": '{"key":"value"}'},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                },
                request=request,
            )
        if request.url.path.endswith("/messages"):
            message = _FakeAnthropicMessages(None).create()
            if json.loads(content).get("stream"):
                return httpx2.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=_anthropic_event_stream(message),
                    request=request,
                )
            return httpx2.Response(200, json=message.model_dump(mode="json"), request=request)
        response = _FakeOpenAICompletions(None).create()
        if scenario == "structured":
            response.choices[0].message.content = '{"text":"pong"}'
        return httpx2.Response(200, json=response.model_dump(mode="json"), request=request)

    def client_class(path):
        cls = import_string(path)

        def build(**kwargs):
            kwargs.setdefault("base_url", "https://provider.invalid/v1")
            kwargs["max_retries"] = 0
            client = cls(**kwargs)
            clients.append(client)
            return client

        return build

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", respond)
    monkeypatch.setattr("angee.agents.sdk_backends.import_string", client_class)
    return requests, clients


@pytest.mark.parametrize("inference_http", ["tool"], indirect=True)
def test_direct_native_request_returns_tool_calls_without_executing_a_loop(db, inference_http):
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import ToolDefinition

    provider = _provider("openai-tools", backend_class="openai", material={"api_key": "api-key"})
    with system_context(reason="test direct inference tools"):
        model = InferenceModel.objects.create(provider=provider, name="gpt-4.1")
    result = model.infer(
        messages=[ModelRequest(parts=[UserPromptPart("Look up a value")])],
        output_schema=[
            ToolDefinition(
                name="lookup",
                parameters_json_schema={
                    "type": "object",
                    "properties": {"key": {"type": "string"}},
                    "required": ["key"],
                },
            )
        ],
    )
    requests, clients = inference_http
    assert len(requests) == 1
    assert json.loads(requests[0].content)["tools"][0]["function"]["name"] == "lookup"
    assert isinstance(result.response.parts[0], ToolCallPart)
    assert result.response.parts[0].args_as_dict() == {"key": "value"}
    assert result.response.usage.total_tokens == 5
    assert result.usage == {"input_tokens": 3, "output_tokens": 2, "tokens": 5, "requests": 1}
    assert result.output is None
    assert all(client.is_closed() for client in clients)


@pytest.mark.parametrize("backend_class", ["openai", "ollama"])
@pytest.mark.parametrize("inference_http", ["structured"], indirect=True)
def test_direct_inference_builds_one_structured_multimodal_envelope(
    db,
    inference_http,
    backend_class,
):
    provider = _provider(
        f"{backend_class}-structured-image",
        backend_class=backend_class,
        material={"api_key": "api-key"},
    )
    with system_context(reason="test structured multimodal inference"):
        model = InferenceModel.objects.create(provider=provider, name="gpt-4.1")

    output_schema = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    }
    result = model.infer(
        [ModelRequest(parts=[UserPromptPart("Read the image")])],
        output_schema=output_schema,
        images=(BinaryContent(b"image", media_type="image/jpeg"),),
        settings={"max_tokens": 16},
    )

    requests, clients = inference_http
    payload = json.loads(requests[-1].content)
    if backend_class == "ollama":
        assert payload["response_format"]["type"] == "json_schema"
        assert payload["response_format"]["json_schema"]["name"] == "inference_output"
        assert payload["response_format"]["json_schema"]["schema"] == output_schema
        instructions = payload["messages"][0]["content"]
        assert payload["messages"][0]["role"] == "system"
        shown = json.JSONDecoder().raw_decode(instructions[instructions.index("{"):])[0]
        assert {key: shown[key] for key in output_schema} == output_schema
    else:
        assert payload["tools"][0]["type"] == "function"
        assert payload["tools"][0]["function"]["name"] == "inference_output"
        assert payload["tools"][0]["function"]["parameters"] == output_schema
        assert payload["tool_choice"] == "required"
    assert "data:image/jpeg;base64,aW1hZ2U=" in json.dumps(payload["messages"])
    assert result.output == {"text": "pong"}
    assert result.usage == {"input_tokens": 3, "output_tokens": 1, "tokens": 4, "requests": 1}
    assert all(client.is_closed() for client in clients)


@pytest.mark.parametrize("inference_http,retryable", [(429, True), (400, False)], indirect=["inference_http"])
def test_native_provider_errors_preserve_retry_classification_and_close_clients(
    db, inference_http, retryable
):
    from pydantic_ai.exceptions import ModelHTTPError

    provider = _provider("openai-errors", backend_class="openai", material={"api_key": "api-key"})
    with pytest.raises(ModelHTTPError) as error:
        provider.chat(model="gpt-4.1", messages=[ModelRequest(parts=[UserPromptPart("Fail")])])
    requests, clients = inference_http
    assert len(requests) == 1
    assert provider.backend.is_transient_error(error.value) is retryable
    assert all(client.is_closed() for client in clients)


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 529, 599])
def test_inference_backend_classifies_transient_http_status(status):
    """Integrate's status rule owns retry policy: a request timeout, a rate limit, and a server error a later
    attempt can outlive."""

    assert InferenceBackend(SimpleNamespace()).is_transient_error(ModelHTTPError(status, "test-model"))


@pytest.mark.parametrize("status", [400, 401, 403, 409, 425, 501, 505, 600])
def test_inference_backend_does_not_retry_nontransient_http_status(status):
    assert not InferenceBackend(SimpleNamespace()).is_transient_error(ModelHTTPError(status, "test-model"))


@pytest.mark.parametrize(
    "error", [TimeoutError(), ConnectionError(), httpx.ReadTimeout("timeout"), httpx.ConnectError("connection")]
)
@pytest.mark.parametrize("wrapped", [False, True])
def test_inference_backend_classifies_transport_exception_types(error, wrapped):
    if wrapped:
        wrapper = ModelAPIError("test-model", "transport failure")
        wrapper.__cause__ = error
        error = wrapper
    assert InferenceBackend(SimpleNamespace()).is_transient_error(error)


@pytest.mark.parametrize(
    ("error_type", "retryable"),
    [
        (ModelConnectionError, True),
        (ModelTimeoutError, True),
        (ModelRateLimitError, True),
        (ModelOverloadedError, True),
        (ModelServerError, True),
        (ModelQuotaExceededError, False),
        (ModelRequestRejectedError, False),
    ],
)
def test_inference_backend_classifies_typed_provider_failures(error_type, retryable):
    """The SDK's typed failures decide retry policy, whatever transport raised them (httpx2 included)."""

    error = error_type("test-model", "provider failure")
    error.__cause__ = httpx2.ReadTimeout("stream stalled")
    assert InferenceBackend(SimpleNamespace()).is_transient_error(error) is retryable


@pytest.mark.parametrize("message", ["timeout", "rate limit", "temporarily unavailable", "try again"])
def test_inference_backend_never_guesses_transient_from_message(message):
    assert not InferenceBackend(SimpleNamespace()).is_transient_error(ValueError(message))


@pytest.mark.parametrize("backend_class", [OpenAIInferenceBackend, AnthropicInferenceBackend])
def test_native_connection_error_wrapping_remains_transient(backend_class):
    import anthropic
    import openai

    connection_error = (
        anthropic.APIConnectionError if backend_class is AnthropicInferenceBackend else openai.APIConnectionError
    )
    error = ModelAPIError("test-model", "Connection error")
    error.__cause__ = connection_error(request=httpx2.Request("POST", "https://provider.invalid"))
    assert backend_class(SimpleNamespace()).is_transient_error(error)


@pytest.mark.parametrize(
    "timeout", [0, -1, float("nan"), float("inf"), "invalid", httpx.Timeout(-1), httpx.Timeout(5, read=0)]
)
def test_invalid_timeout_is_configuration_error_before_binding(timeout, monkeypatch):
    backend = InferenceBackend(SimpleNamespace())
    monkeypatch.setattr(backend, "model", lambda *args, **kwargs: pytest.fail("provider was bound"))
    with pytest.raises(ValueError, match="timeout") as error:
        backend.chat("model", [], model_settings={"timeout": timeout})
    assert not backend.is_transient_error(error.value)


def test_unknown_inference_settings_are_rejected_before_binding(monkeypatch):
    backend = InferenceBackend(SimpleNamespace())
    monkeypatch.setattr(backend, "model", lambda *args, **kwargs: pytest.fail("provider was bound"))
    with pytest.raises(ValueError, match="Unknown inference request settings: mystery_knob"):
        backend.chat("model", [], model_settings={"mystery_knob": True})


@pytest.mark.parametrize("timeout", [-1, float("nan"), float("inf"), "invalid"])
def test_invalid_provider_timeout_is_configuration_error_before_sdk_client(timeout, monkeypatch):
    credential = SimpleNamespace(ensure_fresh=lambda: pytest.fail("credential was refreshed"))
    provider = SimpleNamespace(credential=credential, base_url="", config={"timeout_seconds": timeout})
    backend = OllamaInferenceBackend(provider)
    monkeypatch.setattr("openai.DefaultHttpxClient", lambda **kwargs: pytest.fail("provider client constructed"))
    with pytest.raises(ValueError, match="timeout") as error:
        backend._client_kwargs()
    assert not backend.is_transient_error(error.value)


@pytest.mark.parametrize("timeout", [None, 5, httpx.Timeout(5, read=None)])
def test_native_valid_timeout_settings_are_preserved(timeout):
    assert InferenceBackend(SimpleNamespace()).request_settings({"timeout": timeout}) == {"timeout": timeout}


@pytest.mark.parametrize("text", ['{"value":3}', '```json\n{"value":3}\n```', '```\n{"value":3}\n```'])
def test_structured_decoder_accepts_json_and_fenced_objects(text):
    assert decode_inference_output(ModelResponse(parts=[TextPart(text)])) == {"value": 3}


def test_structured_decoder_uses_native_output_tool():
    response = ModelResponse(parts=[ToolCallPart(INFERENCE_OUTPUT_TOOL, {"value": 3})])
    assert decode_inference_output(response) == {"value": 3}


@pytest.mark.parametrize(
    "parts",
    [
        [],
        [TextPart("[]")],
        [TextPart("```json")],
        [ToolCallPart(INFERENCE_OUTPUT_TOOL, "[]")],
        [ToolCallPart(INFERENCE_OUTPUT_TOOL, {}), ToolCallPart(INFERENCE_OUTPUT_TOOL, {})],
    ],
)
def test_structured_decoder_rejects_missing_ambiguous_or_nonobject_output(parts):
    with pytest.raises(ValueError):
        decode_inference_output(ModelResponse(parts=parts))


def test_inference_output_schema_requires_an_object_root():
    check_inference_output_schema({"type": "object", "properties": {}})
    with pytest.raises(ValidationError, match="object root"):
        check_inference_output_schema({"type": "array", "items": {}})


def test_transient_inference_error_exposes_a_safe_diagnostic_without_changing_its_contract():
    error = TransientInferenceError("private provider detail")
    assert error.diagnostic is None
    assert str(error) == "private provider detail"
    assert error.safe_diagnostic is InferenceDiagnostic.TEMPORARY_FAILURE


def test_infer_decoding_error_retains_usage(monkeypatch):
    model = InferenceModel(name="structured")
    response = ModelResponse(parts=[TextPart("[]")], usage=RequestUsage(input_tokens=3, output_tokens=2))

    def chat(messages, **kwargs):
        return response

    monkeypatch.setattr(model, "chat", chat)
    with pytest.raises(InferenceOutputError) as error:
        model.infer([], output_schema={"type": "object"})
    assert error.value.response is response
    assert error.value.usage == {"input_tokens": 3, "output_tokens": 2, "tokens": 5, "requests": 1}
    assert model._state.db is None


@pytest.mark.parametrize(("body", "expected"), [
    ("prompt is longer than the context length: private page text", InferenceDiagnostic.CONTEXT_LIMIT),
    ("unrecognised private rejection", InferenceDiagnostic.REQUEST_REJECTED),
])
def test_classified_inference_projects_reader_safe_http_diagnostics(monkeypatch, body, expected):
    model = InferenceModel(name="classified")
    rejected = ModelHTTPError(400, "private deployment", body)

    def reject(messages, **kwargs):
        raise rejected

    monkeypatch.setattr(model, "chat", reject)
    monkeypatch.setattr(model, "request_error_types", lambda: (ModelHTTPError,))
    monkeypatch.setattr(model, "is_transient_error", lambda error: False)
    with pytest.raises(InferenceFailure) as failed:
        classified_inference(model, [])

    assert failed.value.diagnostic is expected
    assert failed.value.request_error is True
    assert failed.value.detail == str(rejected)
    assert str(failed.value) == expected.message
    assert "private" not in str(failed.value)
    assert failed.value.__cause__ is rejected


def test_classified_inference_projects_a_vendor_declared_request_error(monkeypatch):
    class VendorRequestError(Exception):
        pass

    model = InferenceModel(name="classified")
    rejected = VendorRequestError("private vendor failure")

    def reject(messages, **kwargs):
        raise rejected

    monkeypatch.setattr(model, "chat", reject)
    monkeypatch.setattr(model, "request_error_types", lambda: (VendorRequestError,))
    monkeypatch.setattr(model, "is_transient_error", lambda error: False)
    with pytest.raises(InferenceFailure) as failed:
        classified_inference(model, [])

    assert failed.value.diagnostic is InferenceDiagnostic.REQUEST_FAILED
    assert failed.value.request_error is True
    assert failed.value.detail == "private vendor failure"
    assert str(failed.value) == InferenceDiagnostic.REQUEST_FAILED.message


def test_classified_inference_does_not_catch_an_undeclared_exception(monkeypatch):
    class VendorRequestError(Exception):
        pass

    model = InferenceModel(name="classified")
    unexpected = RuntimeError("unexpected integration defect")

    def reject(messages, **kwargs):
        raise unexpected

    monkeypatch.setattr(model, "chat", reject)
    monkeypatch.setattr(model, "request_error_types", lambda: (VendorRequestError,))
    with pytest.raises(RuntimeError) as failed:
        classified_inference(model, [])

    assert failed.value is unexpected


def test_classified_inference_reports_a_length_finish_with_response_accounting(monkeypatch):
    model = InferenceModel(name="classified")
    response = ModelResponse(
        parts=[TextPart("private partial answer")],
        finish_reason="length",
        usage=RequestUsage(output_tokens=8),
    )
    monkeypatch.setattr(model, "chat", lambda messages, **kwargs: response)

    with pytest.raises(InferenceFailure) as limited:
        classified_inference(model, [])

    assert limited.value.diagnostic is InferenceDiagnostic.OUTPUT_LIMIT
    assert limited.value.request_error is False
    assert limited.value.detail == "private partial answer"
    assert limited.value.response is response
    assert limited.value.usage["output_tokens"] == 8
    assert limited.value.usage["requests"] == 1


def test_classified_inference_reports_undecodable_output_with_response_accounting(monkeypatch):
    model = InferenceModel(name="classified")
    response = ModelResponse(
        parts=[TextPart("private invalid output")],
        usage=RequestUsage(input_tokens=3, output_tokens=2),
    )
    monkeypatch.setattr(model, "chat", lambda messages, **kwargs: response)

    with pytest.raises(InferenceFailure) as failed:
        classified_inference(model, [], output_schema={"type": "object"})

    assert failed.value.diagnostic is InferenceDiagnostic.INVALID_RESPONSE
    assert failed.value.request_error is False
    assert failed.value.detail
    assert failed.value.response is response
    assert failed.value.usage == {"input_tokens": 3, "output_tokens": 2, "tokens": 5, "requests": 1}
    assert str(failed.value) == InferenceDiagnostic.INVALID_RESPONSE.message


@pytest.mark.parametrize(
    "status,model_use,uses",
    [
        (InferenceModelStatus.RETIRED, InferenceModelUse.CHAT, {InferenceModelUse.CHAT}),
        (InferenceModelStatus.DEPRECATED, InferenceModelUse.MULTIMODAL, {InferenceModelUse.MULTIMODAL}),
        (InferenceModelStatus.AVAILABLE, InferenceModelUse.CHAT, {InferenceModelUse.IMAGE}),
        (InferenceModelStatus.AVAILABLE, InferenceModelUse.EMBEDDING, {InferenceModelUse.CHAT}),
    ],
)
def test_model_capability_rejects_unusable_lifecycle_and_modality(status, model_use, uses):
    model = InferenceModel(status=status, model_use=model_use)
    with pytest.raises(ValueError):
        model.require_capability(uses)


@pytest.mark.parametrize("model_use", list(InferenceModelUse))
def test_model_capability_accepts_each_explicit_model_use(model_use):
    """Consumers declare capabilities independently from their approval role names."""

    InferenceModel(model_use=model_use).require_capability({model_use})


@pytest.mark.parametrize("policy", [[], {"mapping": None}, {"mapping": {}}, {"mapping": ["bad-entry"]}])
def test_model_approval_distinguishes_malformed_policy_from_denial(settings, policy):
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = policy
    with pytest.raises(ValueError, match="policy is invalid"):
        InferenceModel().require_approved("mapping")


def test_model_requires_read_and_exact_approved_deployment(db, settings):
    provider = _provider("approved-ollama", backend_class="ollama")
    with system_context(reason="test.agents.authorization.seed"):
        model = InferenceModel.objects.create(provider=provider, name="llama")
        denied_actor = get_user_model().objects.create_user(username="no-model-read")
    identity = model.deployment_identity()
    assert identity["endpoint"] == provider.backend.endpoint == "http://localhost:11434/v1"
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"mapping": [identity]}
    with pytest.raises(PermissionDenied, match="cannot read"):
        model.require_usable(denied_actor, "mapping", uses={InferenceModelUse.CHAT})
    model.require_usable(provider.owner, "mapping", uses={InferenceModelUse.CHAT})
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"mapping": [{**identity, "endpoint": "http://localhost:9999/v1"}]}
    with pytest.raises(PermissionDenied, match="not approved"):
        model.require_usable(provider.owner, "mapping", uses={InferenceModelUse.CHAT})


def test_usable_models_filter_access_policy_capability_and_order_defaults(db, settings):
    provider = _provider("usable-ollama", backend_class="ollama")
    private = _provider("private-ollama", backend_class="ollama")
    with system_context(reason="test.agents.usable.seed"):
        ordinary = InferenceModel.objects.create(provider=provider, name="ordinary")
        default = InferenceModel.objects.create(provider=provider, name="default", is_default=True)
        unapproved = InferenceModel.objects.create(provider=provider, name="unapproved", is_default=True)
        retired = InferenceModel.objects.create(provider=provider, name="retired", status=InferenceModelStatus.RETIRED)
        embedding = InferenceModel.objects.create(
            provider=provider, name="embedding", model_use=InferenceModelUse.EMBEDDING,
        )
        hidden = InferenceModel.objects.create(provider=private, name="hidden", is_default=True)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {
        "mapping": [row.deployment_identity() for row in (ordinary, default, retired, embedding, hidden)],
    }
    assert tuple(InferenceModel.objects.usable(provider.owner, Role.MAPPING)) == (default, ordinary)
    assert tuple(InferenceModel.objects.usable(provider.owner, Role.SUMMARY)) == ()
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    assert tuple(InferenceModel.objects.usable(provider.owner, Role.MAPPING)) == (default, unapproved, ordinary)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"mapping": ["malformed"]}
    with pytest.raises(ValueError, match="policy is invalid"):
        next(InferenceModel.objects.usable(provider.owner, Role.MAPPING))


@pytest.mark.parametrize("base_url", ["", "https://models.example.invalid/ollama/v1"])
def test_ollama_decision_uses_native_sdk_and_explicit_deployment(monkeypatch, base_url):
    requests = []
    transport_options = []

    def handle(request):
        requests.append(request)
        return httpx2.Response(200, json={
            "model": "kev-test", "answers": {"kind": {
                "type": "choice", "choice": "invoice", "confidence": 0.8,
                "probabilities": {"invoice": 0.9, "other": 0.1},
            }}, "usage": {"input_tokens": 41, "output_tokens": 1},
        })

    client_class = httpx2.Client

    def client(**kwargs):
        transport_options.append(kwargs)
        return client_class(**kwargs, transport=httpx2.MockTransport(handle))

    monkeypatch.setattr(httpx2, "Client", client)
    monkeypatch.setenv("TYPESAFE_BASE_URL", "https://unapproved.invalid")
    monkeypatch.setenv("TYPESAFE_API_KEY", "environment-secret")
    backend = OllamaInferenceBackend(SimpleNamespace(credential=None, base_url=base_url, config={}))
    response = backend.decide(
        "ollama/kev-test", "Synthetic invoice", {
            "kind": DecisionChoice(criteria={"invoice": "An invoice", "other": "Other"}),
        }, timeout=17,
    )
    assert isinstance(response, SystemOneResponse)
    assert response.choices["kind"].choice == "invoice"
    assert response.usage.input_tokens == 41
    assert response.choices["kind"].probabilities == {"invoice": 0.9, "other": 0.1}
    assert len(requests) == 1
    assert str(requests[0].url) == f"{base_url or backend.default_base_url}/systemone"
    assert requests[0].headers["authorization"] == "Bearer not-required"
    assert json.loads(requests[0].content)["model"] == "kev-test"
    assert transport_options == [{"timeout": 17, "trust_env": False, "follow_redirects": False}]


def test_ollama_discovers_decision_without_reclassifying_it_as_chat():
    client = SimpleNamespace(with_options=lambda **kwargs: SimpleNamespace(post=lambda *args, **kwargs: {
        "capabilities": ["decision"], "parameters": "num_ctx 16384", "model_info": {"gemma.context_length": 262144},
    }))
    backend = OllamaInferenceBackend(SimpleNamespace())
    found = backend._model_discovery(client, "kev-test")
    assert found["model_use"] == InferenceModelUse.DECISION
    assert found["config"]["ollama_num_ctx"] == 16384
    assert InferenceModelUse.DECISION not in TEXT_INFERENCE_MODEL_USES | IMAGE_INFERENCE_MODEL_USES


def test_model_decision_rechecks_actor_role_and_capability_before_transport(db, settings, monkeypatch):
    provider = _provider("decision-ollama", backend_class="ollama")
    with system_context(reason="test.agents.decision.seed"):
        model = InferenceModel.objects.create(provider=provider, name="kev-test", model_use=InferenceModelUse.DECISION)
        stranger = get_user_model().objects.create_user(username="decision-no-read")
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"classification": [model.deployment_identity()]}
    calls = []
    response = SystemOneResponse.model_validate({
        "model": "kev-test", "answers": {}, "usage": {"input_tokens": 1, "output_tokens": 0},
    })
    monkeypatch.setattr(
        OllamaInferenceBackend, "decide", lambda *args, **kwargs: calls.append((args, kwargs)) or response,
    )
    questions = {"kind": DecisionChoice(criteria={"invoice": "An invoice", "other": "Other"})}
    with pytest.raises(PermissionDenied, match="cannot read"):
        model.decide("document", questions, actor=stranger, role="classification")
    with pytest.raises(PermissionDenied, match="not approved"):
        model.decide("document", questions, actor=provider.owner, role="mapping")
    assert not calls
    assert model.decide("document", questions, actor=provider.owner, role="classification") is response
    assert len(calls) == 1
    model.model_use = InferenceModelUse.CHAT
    with pytest.raises(ValueError, match="uses"):
        model.decide("document", questions, actor=provider.owner, role="classification")
    assert len(calls) == 1

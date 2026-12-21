"""OpenAI SDK implementation of the agents inference backend."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

from asgiref.sync import async_to_sync

from angee.agents.backends import InferenceModelSpec
from angee.agents.sdk_backends import SDKInferenceBackend

if TYPE_CHECKING:
    from pydantic_ai.embeddings import EmbeddingModel
    from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel
    from pydantic_ai.models.openai import OpenAIChatModel

DEFAULT_BROKER_NAME = "openai"
_MAX_TOKEN_FIELDS = frozenset({"max_tokens", "max_completion_tokens"})


class OpenAIInferenceBackend(SDKInferenceBackend):
    """Hosted OpenAI and explicit compatible deployments through the official SDK."""

    key = "openai"
    label = "OpenAI"
    icon = "openai"
    api_key_env: ClassVar[tuple[str, ...]] = ("OPENAI_API_KEY",)
    transient_error_paths: ClassVar[tuple[str, ...]] = ("openai.APIConnectionError",)
    defaults = {
        "vendor": "openai",
        "name": "OpenAI",
    }
    default_broker_name = DEFAULT_BROKER_NAME
    client_class_path = "openai.OpenAI"
    async_client_class_path = "openai.AsyncOpenAI"
    # Empty is the explicit allow-all sentinel; deny prefixes are still evaluated first.
    model_allow_prefixes: ClassVar[tuple[str, ...]] = ("gpt-", "chatgpt-", "o1", "o3", "o4", "text-embedding-")
    model_deny_prefixes: ClassVar[tuple[str, ...]] = (
        "babbage-",
        "codex-",
        "dall-e",
        "davinci-",
        "gpt-4o-mini-transcribe",
        "gpt-4o-transcribe",
        "gpt-image-",
        "omni-moderation",
        "tts-",
        "whisper-",
    )
    oauth_auth_kwarg = ""
    sdk_package_name = "openai"

    @property
    def _is_compatible_endpoint(self) -> bool:
        """Whether the configured deployment is a non-hosted OpenAI-compatible server."""

        try:
            parsed = urlsplit(self.endpoint)
        except ValueError:
            return False
        host = (parsed.hostname or "").rstrip(".").casefold()
        return (
            parsed.scheme in {"http", "https"}
            and bool(host)
            and host != "openai.com"
            and not host.endswith(".openai.com")
        )

    @property
    def requires_credential(self) -> bool:
        """Hosted OpenAI needs a key; compatible deployments may be unauthenticated."""

        return not self._is_compatible_endpoint

    def list_models(self) -> Sequence[InferenceModelSpec]:
        """List OpenAI models and their broker-prefixed aliases."""

        specs: list[InferenceModelSpec] = []
        with self.client() as client:
            for model_id, listed in self._listed_models(client):
                if not self._is_catalogue_model(model_id):
                    continue
                config = {"provider_model": model_id, "source": self.key, **listed}
                discovery = self._model_discovery(client, model_id)
                config.update(discovery.get("config", {}))
                specs.extend(
                    self._model_specs(
                        handle=model_id,
                        display_name=model_id,
                        model_use=str(discovery.get("model_use", "")),
                        context_window=int(discovery.get("context_window", 0) or 0),
                        capabilities=discovery.get("capabilities"),
                        config=config,
                    )
                )
        return specs

    def _listed_models(self, client: Any) -> Iterator[tuple[str, dict[str, Any]]]:
        """Yield each listed model id with the catalogue config its listing reports."""

        for model in client.models.list():
            model_id = str(model.id or "").strip()
            if not model_id:
                continue
            # OpenAI-compatible catalogues can omit ownership metadata in SDK-constructed models.
            owned_by = str(getattr(model, "owned_by", "") or "").strip()
            yield model_id, ({"owned_by": owned_by} if owned_by else {})

    def _model_discovery(self, client: Any, model_id: str) -> dict[str, Any]:
        """Return optional native discovery facts for one listed physical model."""

        del client
        if model_id.startswith("text-embedding-"):
            if self._is_compatible_endpoint:
                return {"model_use": "embedding", "context_window": 0}
            # Discovery records native metadata once; embedding requests never
            # open a second SDK binding just to ask for the input budget.
            async def budget() -> int | None:
                async with self.embedding_model(model_id) as model:
                    return await model.max_input_tokens()

            return {"model_use": "embedding", "context_window": async_to_sync(budget)() or 0}
        return {"model_use": "chat"}

    def embedding_model(
        self,
        handle: str,
        *,
        credential: Any | None = None,
    ) -> AbstractAsyncContextManager[EmbeddingModel]:
        """Bind embeddings through the same owned credential and SDK client as chat."""

        return self._bind_model(handle, self._build_embedding_model, credential=credential)

    def _build_embedding_model(self, handle: str, client: Any) -> OpenAIEmbeddingModel:
        """Use the native embedding protocol without assuming hosted limits on a gateway."""

        from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel
        from pydantic_ai.providers.openai import OpenAIProvider
        from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

        provider = (
            OpenAICompatibleProvider("openai-compatible", openai_client=client)
            if self._is_compatible_endpoint
            else OpenAIProvider(openai_client=client)
        )
        return OpenAIEmbeddingModel(handle, provider=provider)

    def _build_model(self, handle: str, client: Any) -> OpenAIChatModel:
        """Use native protocol conversion, including the configured token-limit field."""

        # The SDK adapter loads with the model it binds, not with the catalogue.
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.profiles.openai import OpenAIModelProfile
        from pydantic_ai.providers.openai import OpenAIProvider

        return OpenAIChatModel(
            handle,
            provider=OpenAIProvider(openai_client=client),
            profile=OpenAIModelProfile(
                openai_chat_supports_max_completion_tokens=self._max_tokens_param() == "max_completion_tokens"
            ),
        )

    def _is_catalogue_model(self, model_id: str) -> bool:
        """Return whether a compatible model id should enter the inference catalogue.

        Deny prefixes win. Compatible endpoints default to all remaining ids;
        hosted OpenAI keeps its chat and embedding prefixes. Explicit config overrides either.
        """

        denied = self._config_string_list("model_deny_prefixes", default=self.model_deny_prefixes)
        if any(model_id.startswith(prefix) for prefix in denied):
            return False
        allowed = self._config_string_list(
            "model_allow_prefixes", default=() if self._is_compatible_endpoint else self.model_allow_prefixes,
        )
        return not allowed or any(model_id.startswith(prefix) for prefix in allowed)

    def _max_tokens_param(self) -> str:
        """Return the OpenAI token-limit parameter owned by this backend."""

        value = str(self._config_value("max_tokens_param", default="max_tokens") or "max_tokens")
        if value not in _MAX_TOKEN_FIELDS:
            allowed = ", ".join(sorted(_MAX_TOKEN_FIELDS))
            raise ValueError(f"{self.label} max_tokens_param must be one of: {allowed}.")
        return value

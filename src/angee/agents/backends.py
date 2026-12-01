"""Inference backend protocol and the bundled built-in backend.

An inference provider row selects one backend via ``backend_class``. Vendor backend
addons (openai, anthropic, …) wrap official SDK clients and list models live; the
built-in manual backend has no client and leaves the catalogue hand-curated.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from math import isfinite
from typing import TYPE_CHECKING, Any, ClassVar, cast

from asgiref.sync import async_to_sync
from django.utils.module_loading import import_string
from httpx import NetworkError, Timeout, TimeoutException
from pydantic_ai.direct import model_request
from pydantic_ai.embeddings import EmbeddingModel, EmbeddingResult, EmbedInputType
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelHTTPError,
    ModelRateLimitError,
    ModelServerError,
    ModelUnavailableError,
    UnexpectedModelBehavior,
)
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.settings import ModelSettings

from angee.base.implementations import ImplBase
from angee.integrate.errors import IntegrationError, is_transient_status
from angee.integrate.impl import OAuthConnectIntent

if TYPE_CHECKING:
    from typesafe_sdk import Content, Question, SystemOneResponse


@dataclass(frozen=True, slots=True)
class InferenceModelSpec:
    """One model a backend advertises, in the shape ``InferenceModel`` rows carry.

    Empty/zero optional fields let the upsert preserve richer hand-entered or seeded
    metadata instead of overwriting it on a live refresh.
    """

    handle: str
    display_name: str = ""
    description: str = ""
    model_use: str = "chat"
    context_window: int = 0
    max_output_tokens: int = 0
    capabilities: dict[str, Any] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)

    def upsert_defaults(self) -> dict[str, Any]:
        """Return the ``InferenceModel`` upsert defaults this spec contributes.

        Empty/zero optional fields are omitted so a live refresh preserves richer
        hand-entered or seeded metadata instead of overwriting it.
        """

        defaults: dict[str, Any] = {"display_name": self.display_name or self.handle}
        if self.model_use:
            defaults["model_use"] = self.model_use
        if self.description:
            defaults["description"] = self.description
        if self.context_window:
            defaults["context_window"] = self.context_window
        if self.max_output_tokens:
            defaults["max_output_tokens"] = self.max_output_tokens
        if self.capabilities:
            defaults["capabilities"] = self.capabilities
        if self.config:
            defaults["config"] = self.config
        return defaults


class TransientInferenceError(Exception):
    """A provider-classified inference failure that a bounded retry may outlive."""


class InferenceBackend(OAuthConnectIntent, ImplBase):
    """The strategy one inference provider resolves to.

    Subclasses read the API credential, endpoint, and config directly from the
    provider row that selected them.
    """
    registry_setting = "ANGEE_INFERENCE_BACKEND_CLASSES"

    category = "inference"
    label = "Inference"
    icon = "sparkles"
    # Vendor-neutral: a base backend pins no OAuth client (``OAuthConnectIntent``);
    # provider connect is available only when a vendor backend addon sets one.
    # The vendor SDK's own API-key env var name(s) — a provider-native fact an agent
    # runtime composes into the container env (see ``angee.agents.runtimes``). An
    # empty tuple means the backend declares no static-key runtime env.
    api_key_env: ClassVar[tuple[str, ...]] = ()
    default_base_url: ClassVar[str] = ""
    transient_error_paths: ClassVar[tuple[str, ...]] = ()
    """Dotted vendor SDK transport failures in addition to the shared network types.

    Paths, like ``client_class_path``, so cataloguing a backend loads no vendor
    SDK; they resolve when a failure is classified, after the SDK has run.
    """
    defaults = {
        "name": "Manual",
        "status": "draft",
    }

    def __init__(self, provider: Any) -> None:
        """Bind this backend to its provider row."""

        self.provider = provider

    @property
    def requires_credential(self) -> bool:
        """Whether this deployment requires auth, shared by SDK and runtime admission."""

        return True

    @property
    def endpoint(self) -> str:
        """Return the canonical configured endpoint; blank delegates to the SDK."""

        return str(self.provider.base_url or self.default_base_url).strip().rstrip("/")

    TRANSIENT_MODEL_ERRORS: ClassVar[tuple[type[ModelAPIError], ...]] = (
        ModelConnectionError,
        ModelRateLimitError,
        ModelServerError,
        ModelUnavailableError,
    )
    """pydantic-ai's typed provider failures a retry can outlive: connection loss and
    timeouts, rate limits, overload and server errors. Quota exhaustion and rejected
    requests are not among them."""

    def is_transient_error(self, error: BaseException) -> bool:
        """Classify native provider failures; vendor adapters extend transport types."""

        if isinstance(error, (TransientInferenceError, *self.TRANSIENT_MODEL_ERRORS)):
            return True
        if isinstance(error, ModelHTTPError):
            return is_transient_status(error.status_code)
        cause = error.__cause__ if isinstance(error, ModelAPIError) else error
        return isinstance(
            cause, (TimeoutError, ConnectionError, TimeoutException, NetworkError, *self.transient_error_types())
        )

    def request_error_types(self) -> tuple[type[BaseException], ...]:
        """Expose the typed API and transport failures callers may classify."""
        return (
            TransientInferenceError, ModelAPIError, UnexpectedModelBehavior, TimeoutError, ConnectionError,
            TimeoutException, NetworkError,
            *self.transient_error_types(),
        )

    def transient_error_types(self) -> tuple[type[BaseException], ...]:
        """Resolve the vendor transport failures this backend declares by path."""

        return tuple(import_string(path) for path in self.transient_error_paths)

    def list_models(self) -> Sequence[InferenceModelSpec]:
        """Return the provider's advertised models for catalogue upsert."""

        raise NotImplementedError("InferenceBackend subclasses must implement list_models().")

    def test_connection(self) -> str:
        """Read the live catalogue without persisting models or requesting inference.

        Listing owns the backend's transport and credential policy. An empty
        catalogue still proves connectivity; failures retain the integration
        action's operator-safe diagnostic projection.
        """

        self.list_models()
        return "Inference provider is reachable."

    def model(self, handle: str, *, credential: Any | None = None) -> AbstractAsyncContextManager[Model]:
        """Bind a native model for one invocation, closing owned clients on exit.

        Resolve credentials synchronously before entering the returned context;
        Django credential refresh must not run inside the model's async loop.
        """

        raise NotImplementedError(f"{self.label} does not support in-process inference.")

    def request_settings(self, model_settings: ModelSettings | None) -> ModelSettings | None:
        """Reject transport overrides and return safe direct-request settings.

        Vendor backends may admit named transport extensions by removing and
        validating them before composing this owner.
        """

        result = dict(model_settings or {})
        forbidden = {"extra_body", "extra_headers", "extra_query"} & result.keys()
        if forbidden:
            names = ", ".join(sorted(forbidden))
            raise ValueError(f"Inference request settings cannot override provider transport: {names}.")
        unknown = result.keys() - (ModelSettings.__required_keys__ | ModelSettings.__optional_keys__)
        if unknown:
            raise ValueError(f"Unknown inference request settings: {', '.join(sorted(unknown))}.")
        self.validate_timeout(result.get("timeout"))
        return cast(ModelSettings, result)

    def embedding_model(
        self,
        handle: str,
        *,
        credential: Any | None = None,
    ) -> AbstractAsyncContextManager[EmbeddingModel]:
        """Bind a native embedding adapter with the same credential lifetime as chat.

        Backends without an embeddings API, including Anthropic, refuse before
        resolving credentials or opening a client.
        """

        raise NotImplementedError(f"{self.label} does not support embedding inference.")

    @staticmethod
    def validate_timeout(timeout: Any) -> None:
        """Reject invalid timeout configuration before it reaches network transport."""

        values = timeout.as_dict().values() if isinstance(timeout, Timeout) else (timeout,)
        if any(
            value is not None and (not isinstance(value, int | float) or not isfinite(value) or value <= 0)
            for value in values
        ):
            raise ValueError("Inference timeout must be positive and finite, or None.")

    def embedding_task_prefixes(self, handle: str) -> dict[EmbedInputType, str]:
        """Declare the wire text prefixes this embedding deployment applies by task."""

        return {}

    def embed(
        self, handle: str, texts: Sequence[str], *, input_type: EmbedInputType, credential: Any | None = None,
    ) -> EmbeddingResult:
        """Make one native embedding request with the same client lifetime as chat."""

        binding = self.embedding_model(handle, credential=credential)

        async def request() -> EmbeddingResult:
            async with binding as model:
                return await model.embed(texts, input_type=input_type)

        return async_to_sync(request)()

    def decide(
        self,
        handle: str,
        state: Content,
        questions: Mapping[str, Question],
        *,
        timeout: float | None = None,
        credential: Any | None = None,
    ) -> SystemOneResponse:
        """Answer typed questions through a backend's native decision protocol."""

        raise NotImplementedError(f"{self.label} does not support decision inference.")

    def chat(
        self,
        handle: str,
        messages: Sequence[ModelMessage],
        *,
        model_settings: ModelSettings | None = None,
        model_request_parameters: ModelRequestParameters | None = None,
        credential: Any | None = None,
    ) -> ModelResponse:
        """Make one native request; tools are declared but never executed here."""

        request_settings = self.request_settings(model_settings)
        binding = self.model(handle, credential=credential)

        async def request() -> ModelResponse:
            async with binding as model:
                return await model_request(
                    model,
                    messages,
                    model_settings=request_settings,
                    model_request_parameters=model_request_parameters,
                )

        return async_to_sync(request)()


class ManualInferenceBackend(InferenceBackend):
    """Built-in backend with no client — its catalogue is curated by hand.

    The default registry entry: a provider on this backend lists no models to sync,
    so its :class:`InferenceModel` rows are entered through the console. A vendor
    backend addon supplies the live-listing alternative.
    """

    key = "manual"
    label = "Manual inference"

    def test_connection(self) -> str:
        """Refuse a connectivity claim because this backend has no transport."""

        raise IntegrationError("Manual inference has no connection to test.")

    def list_models(self) -> Sequence[InferenceModelSpec]:
        """Return no models; the catalogue is maintained by hand on this backend."""

        return ()

"""Shared helpers for official SDK-backed inference providers."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, ClassVar

from django.utils.module_loading import import_string
from pydantic import BaseModel
from pydantic_ai.embeddings import EmbeddingModel
from pydantic_ai.models import Model

from angee.agents.backends import InferenceBackend, InferenceModelSpec
from angee.integrate.credentials import CredentialKind


class SDKInferenceBackend(InferenceBackend):
    """Base for inference backends that wrap a vendor's official Python SDK."""

    client_class: ClassVar[Any | None] = None
    client_class_path: ClassVar[str] = ""
    async_client_class: ClassVar[Any | None] = None
    """The async SDK client factory; unset, ``async_client_class_path`` is imported."""
    async_client_class_path: ClassVar[str] = ""
    default_broker_name: ClassVar[str] = ""
    default_model_limit: ClassVar[int] = 1000
    oauth_auth_kwarg: ClassVar[str] = "auth_token"
    sdk_package_name: ClassVar[str] = "provider SDK"

    def client(self) -> Any:
        """Return a vendor SDK client bound to this provider's credential."""

        client_class = self.client_class or self._load_client_class()
        return client_class(**self._client_kwargs())

    def _async_client_class(self) -> Any:
        if self.async_client_class is not None:
            return self.async_client_class
        if not self.async_client_class_path:
            raise RuntimeError(f"{self.label} inference does not declare an async SDK client.")
        try:
            return import_string(self.async_client_class_path)
        except ImportError as error:
            raise RuntimeError(
                f"Install the `{self.sdk_package_name}` package to use the {self.label} async client."
            ) from error

    def model(self, handle: str, *, credential: Any | None = None) -> AbstractAsyncContextManager[Model]:
        """Resolve credential policy now; own SDK lifetime in the calling async loop."""

        return self._bind_model(handle, self._build_model, credential=credential)

    def _bind_model[ModelT: (Model, EmbeddingModel)](
        self,
        handle: str,
        build: Callable[[str, Any], ModelT],
        *,
        credential: Any | None = None,
    ) -> AbstractAsyncContextManager[ModelT]:
        """Own one SDK client for either native chat or embedding adapters."""

        client_class = self._async_client_class()
        kwargs = self._async_client_kwargs(credential=credential)
        handle = self.native_model_handle(handle)

        @asynccontextmanager
        async def binding() -> AsyncIterator[ModelT]:
            async with client_class(**kwargs) as client:
                yield build(handle, client)

        return binding()

    def _build_model(self, handle: str, client: Any) -> Model:
        """Bind the vendor's native model adapter to the already-owned SDK client."""

        raise NotImplementedError(f"{self.label} does not declare a native model adapter.")

    def _async_client_kwargs(self, *, credential: Any | None = None) -> dict[str, Any]:
        """Return async SDK client constructor kwargs; defaults to the sync set.

        The override seam for vendor facts that differ between the sync and
        async clients — e.g. an async ``http_client`` whose transport reshapes
        requests a credential kind requires.
        """

        return self._client_kwargs(credential=credential)

    def _client_kwargs(self, *, credential: Any | None = None) -> dict[str, Any]:
        """Return common SDK client constructor kwargs."""

        try:
            timeout = float(self._config_value("timeout_seconds", default=0))
        except TypeError, ValueError:
            raise ValueError("Inference provider timeout_seconds must be numeric.") from None
        if timeout:
            self.validate_timeout(timeout)
        kwargs: dict[str, Any] = self._credential_auth(credential=credential)
        if self.endpoint:
            kwargs["base_url"] = self.endpoint
        if timeout:
            kwargs["timeout"] = timeout
        return kwargs

    def _credential_auth(self, *, credential: Any | None = None) -> dict[str, str]:
        """Return credential auth, or the SDK placeholder key for a no-auth backend."""

        if credential is None:
            credential = self.provider.credential
        if credential is None:
            if not self.requires_credential:
                return {"api_key": "not-required"}
            raise ValueError(f"{self.label} inference requires an attached credential.")
        credential.ensure_fresh()
        secret = str(credential.secret_value() or "")
        if not secret:
            raise ValueError(f"{self.label} inference credential has no secret.")
        key = "api_key"
        if credential.kind == CredentialKind.OAUTH:
            key = self.oauth_auth_kwarg
            if not key:
                raise ValueError(f"{self.label} inference does not support OAuth credentials.")
        return {key: secret}

    def _model_limit(self) -> int:
        """Return the configured model-list page size."""

        return self._config_int("model_limit", default=self.default_model_limit)

    def _broker_name(self) -> str:
        """Return the broker prefix to materialize beside native model ids."""

        value = self._config_value("broker_name", default=self.default_broker_name)
        return str(value or "").strip().strip("/")

    def native_model_handle(self, handle: str) -> str:
        """Strip this provider's broker prefix before calling the vendor SDK."""

        handle = handle.strip()
        broker_name = self._broker_name()
        prefix = f"{broker_name}/" if broker_name else ""
        return handle.removeprefix(prefix) if prefix else handle

    _provider_model = native_model_handle  # Historical vendor callers use this spelling.

    def _model_specs(
        self,
        *,
        handle: str,
        display_name: str = "",
        description: str = "",
        model_use: str = "chat",
        context_window: int = 0,
        max_output_tokens: int = 0,
        capabilities: Mapping[str, Any] | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> list[InferenceModelSpec]:
        """Return native and broker-prefixed model specs for one SDK model."""

        name = display_name or handle
        base_config = dict(config or {})
        base = InferenceModelSpec(
            handle=handle,
            display_name=name,
            description=description,
            model_use=model_use,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            capabilities=dict(capabilities or {}),
            config=base_config,
        )
        broker_name = self._broker_name()
        if not broker_name:
            return [base]
        return [
            base,
            InferenceModelSpec(
                handle=f"{broker_name}/{handle}",
                display_name=f"{name} ({broker_name})",
                description=description,
                model_use=model_use,
                context_window=context_window,
                max_output_tokens=max_output_tokens,
                capabilities=dict(capabilities or {}),
                config={**base_config, "broker_name": broker_name},
            ),
        ]

    def _config_value(self, key: str, *, default: Any = None) -> Any:
        """Return one provider config value."""

        config = self.provider.config
        if isinstance(config, Mapping) and key in config:
            return config[key]
        return default

    def _config_int(self, key: str, *, default: int) -> int:
        """Return one integer config value with a defensive fallback."""

        try:
            return int(self._config_value(key, default=default))
        except TypeError, ValueError:
            return default

    def _config_string_list(self, key: str, *, default: Sequence[str]) -> tuple[str, ...]:
        """Return one config value as a tuple of non-empty strings."""

        value = self._config_value(key)
        if value is None:
            return tuple(default)
        if isinstance(value, str):
            raw_items: Sequence[Any] = value.split(",")
        elif isinstance(value, Sequence) and not isinstance(value, str | bytes):
            raw_items = value
        else:
            return tuple(default)
        return tuple(str(item).strip() for item in raw_items if str(item).strip())

    def _load_client_class(self) -> Any:
        """Import the concrete SDK client class."""

        install_hint = f"Install the `{self.sdk_package_name}` package to use the {self.label} inference backend."
        if not self.client_class_path:
            raise RuntimeError(install_hint)
        try:
            return import_string(self.client_class_path)
        except ImportError as error:
            raise RuntimeError(install_hint) from error

    @classmethod
    def _json_object(cls, value: Any) -> dict[str, Any]:
        """Return a JSON-safe object from SDK models or mappings."""

        dumped = cls._sdk_json(value)
        return dict(dumped) if isinstance(dumped, Mapping) else {}

    @classmethod
    def _sdk_json(cls, value: Any) -> Any:
        """Return SDK-owned JSON data without walking arbitrary Python objects."""

        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")
        return value

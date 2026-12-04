"""Agent runtimes — the programs an agent is rendered into (claude-code, opencode).

An :class:`Agent` selects one of these by ``runtime_class`` (an ``ImplClassField``
keyed against ``ANGEE_AGENT_RUNTIME_CLASSES``). The runtime owns the facts that
differ between agent programs and that the inference *provider* does not know:

* which operator service template renders it (``service_template_name``),
* how it consumes an inference credential as container env (:meth:`auth_env`) —
  the same Anthropic OAuth token feeds ``claude-code``'s ``CLAUDE_CODE_OAUTH_TOKEN``
  but ``opencode`` reads only ``ANTHROPIC_API_KEY``, so the env block is a
  ``(runtime × provider × credential-kind)`` fact, not a provider-only one,
* which credential kinds it can actually use (:attr:`supported_credential_kinds`),
  so the provision flow refuses an unworkable pairing up front instead of
  rendering a service that silently falls back,
* the secret *payload* synced to the operator (:meth:`auth_secret_value`) — most
  runtimes sync the raw token, but OpenCode's OAuth path syncs a base64 ``auth.json``,
* the model handle in its own convention (:meth:`model_handle`),
* whether it runs turns in process (:meth:`session_runner`) and calls an agent
  once for one JSON object (:meth:`call_runner`).

The inference backend stays the owner of vendor-native primitives (the credential
value and the vendor SDK's own ``api_key_env``); a runtime composes those.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.module_loading import import_string
from rebac import MissingActorError, current_actor, system_context

from angee.agents.protocol import ACP_PATH
from angee.agents.runners import SessionRunner
from angee.base.implementations import ImplBase
from angee.iam.permissions import is_authenticated, is_platform_admin
from angee.integrate.credentials import CredentialKind
from angee.operator.daemon import OperatorDaemon

if TYPE_CHECKING:
    from angee.agents.backends import InferenceBackend
    from angee.agents.models import InferenceModel
    from angee.integrate.models import Credential

# Anthropic requires this beta opt-in header to accept an OAuth (Personal Plans)
# token. Shared by the claude-code runtime's container env and the Anthropic SDK
# backend's own client (which imports it from here — the vendor addon depends on
# agents, not the reverse).
ANTHROPIC_OAUTH_BETA_HEADER = "oauth-2025-04-20"

# Anthropic's edge accepts an OAuth (Personal Plans) token only from requests
# shaped like the Claude Code client; anything else is refused with an opaque
# 429 rate_limit_error. These are the headers the CLI itself sends (the SDK
# adds anthropic-version). Used by SDK clients bound to an OAuth credential —
# static API keys must never carry them.
ANTHROPIC_OAUTH_CLIENT_HEADERS = {
    "anthropic-beta": f"{ANTHROPIC_OAUTH_BETA_HEADER},claude-code-20250219",
    "user-agent": "claude-cli/1.0.130 (external, cli)",
    "x-app": "cli",
}

# The same edge also requires the request's system prompt to open with the
# Claude Code identity line — headers alone are still refused (verified
# empirically 2026-07-20: headers-only → the same opaque 429). Prepended for
# OAuth-credentialed requests only.
ANTHROPIC_OAUTH_SYSTEM_PREAMBLE = "You are Claude Code, Anthropic's official CLI for Claude."


def operator_secret_ref(secret_name: str) -> str:
    """Return the operator placeholder that resolves to a stored secret in the container.

    The single home of the ``${secret.<name>}`` operator-secret contract that both
    the inference auth env and the per-MCP-server bearer env reference; the operator
    substitutes the value at compose-render, so it never transits the browser.
    """

    return f"${{secret.{secret_name}}}"


@dataclass(frozen=True, slots=True)
class CallOutcome:
    """Runtime-neutral result of one agent call: the model's object, or why there is none."""

    output: dict[str, Any] | None = None
    """The model's JSON object, checked only for being an object; the caller validates its schema."""
    error: str = ""
    """Public reason composed by the runtime when ``output`` is ``None``; never raw provider text."""


class CallRunner:
    """Ask an agent's own model once for one JSON object, without a session, history or tools.

    The caller checks access and readiness and runs this as the agent's principal.
    """

    def run_call(self, agent: Any, prompt: str, *, output_schema: dict[str, Any], deadline: float) -> CallOutcome:
        """Make one request before the absolute monotonic deadline and return its outcome."""

        raise NotImplementedError


class AgentRuntime(ImplBase):
    """Base agent runtime: the generic, API-key-only program (e.g. opencode).

    Reads the provider's own ``api_key_env`` and renders the catalogue model handle
    verbatim. Subclasses override for runtime-specific auth shapes (claude-code's
    OAuth env) or handle conventions.
    """

    registry_setting = "ANGEE_AGENT_RUNTIME_CLASSES"

    category = "agent_runtime"
    icon = "robot"
    # The operator service template this runtime renders; "" means the runtime
    # renders no service (a workspace-only agent).
    service_template_name: ClassVar[str] = ""
    service_template_kind: ClassVar[str] = "service"
    session_runner_class: ClassVar[str] = ""
    call_runner_class: ClassVar[str] = ""
    """Dotted path of this runtime's :class:`CallRunner`; empty when it cannot call an agent once."""
    inference_approval_role: ClassVar[str | None] = None
    native_read_tools_only: ClassVar[bool] = False
    # Credential kinds this runtime can consume for inference. The generic runtime
    # accepts only a static API key; OAuth support is runtime-specific. Typed as a bare
    # ClassVar because (without django-stubs) mypy reads a TextChoices member as its
    # (value, label) tuple — the set holds CredentialKind members, matched by equality.
    supported_credential_kinds: ClassVar = frozenset({CredentialKind.STATIC_TOKEN})

    @property
    def renders_service(self) -> bool:
        """Whether this runtime renders an operator service (vs workspace-only)."""

        return bool(self.service_template_name)

    @property
    def runs_in_process(self) -> bool:
        """Whether this runtime executes turns inside the Angee worker."""

        return bool(self.session_runner_class)

    @property
    def chat_transport(self) -> str:
        """The endpoint transport selected by this runtime."""

        return "cookie" if self.runs_in_process else "operator"

    @property
    def chat_protocol_version(self) -> int:
        return 2 if self.runs_in_process else 1

    @property
    def chat_requires_admin(self) -> bool:
        return self.chat_transport == "operator"

    def allows_chat_for(self, user: Any) -> bool:
        """Apply runtime admission separately from the agent's call permission and readiness."""

        return bool(
            is_authenticated(user) and user.is_active
            and (not self.chat_requires_admin or is_platform_admin(user))
        )

    def chat_endpoint(self, agent: Any, request: Any) -> dict[str, Any]:
        """Resolve browser transport and startup facts for an authorized caller."""

        if self.chat_transport == "cookie":
            blocker = agent.chat_runtime_blocker()
            if blocker:
                raise ValidationError(blocker)
            url = request.build_absolute_uri(f"{ACP_PATH}{agent.sqid}/")
            session_id = apps.get_model("agents", "AgentSession").objects.current_id_for_agent(agent)
            endpoint = {
                "url": url.replace("https://", "wss://", 1).replace("http://", "ws://", 1),
                "token": "",
                "expires_at": "",
                "mcp_servers": {},
                "session_bootstrap": {"session_id": session_id},
            }
        else:
            actor = current_actor()
            if actor is None:
                raise MissingActorError("Authentication required.")
            with system_context(reason="agents.runtime.chat_endpoint"):
                service = agent.service
                mcp_servers = agent.mcp_config().get("mcpServers", {})
            if not service:
                raise ValidationError("Agent is not running — provision it first.")
            daemon = OperatorDaemon.from_settings()
            routed = daemon.service_endpoint(service)
            if not routed.get("routed"):
                raise ValidationError("Agent service is not reachable over a routed endpoint.")
            ttl = str(settings.ANGEE_AGENT_CHAT_TOKEN_TTL)
            token = daemon.mint_route_token(str(actor.object), service, ttl=ttl)
            endpoint = {
                "url": str(routed.get("url", "")),
                "token": str(token.get("token", "")),
                "expires_at": str(token.get("expires_at", "")),
                "mcp_servers": mcp_servers,
            }
        return {
            **endpoint,
            "protocol_version": self.chat_protocol_version,
            "model_handle": agent.readable_model_handle(current_actor()),
        }

    def session_runner(self) -> SessionRunner:
        """Return this runtime's in-process session runner."""

        if not self.session_runner_class:
            raise NotImplementedError(f"{type(self).__name__} does not define session_runner_class.")
        return self._runner("session_runner_class", SessionRunner)

    def call_runner(self) -> CallRunner:
        """Return this runtime's one-shot call runner; a runtime without one refuses readably."""

        if not self.call_runner_class:
            raise NotImplementedError(f"The {self.display_label()} agent runtime cannot call an agent once.")
        return self._runner("call_runner_class", CallRunner)

    def _runner[R](self, attribute: str, base: type[R]) -> R:
        """Import the runner class this runtime names in ``attribute`` and require ``base``."""

        resolved = import_string(getattr(self, attribute))
        if not isinstance(resolved, type) or not issubclass(resolved, base):
            raise TypeError(f"{type(self).__name__}.{attribute} must resolve to a {base.__name__} subclass.")
        return resolved()

    def supports_credential(self, credential: Any) -> bool:
        """Whether this runtime can authenticate inference with ``credential``.

        Takes the whole credential (not just its kind) so a runtime can refuse a
        credential whose *shape* it can't use — e.g. an OAuth token with no refresh
        token — up front, not only an unsupported kind.
        """

        return credential.kind in self.supported_credential_kinds

    def model_handle(self, model: InferenceModel) -> str:
        """Return the selected model handle in this runtime's convention.

        The generic runtime renders the catalogue handle verbatim (e.g. opencode's
        ``anthropic/claude-…`` provider-qualified handle).
        """

        return model.name

    def auth_env(self, *, backend: InferenceBackend, credential: Any, secret_name: str) -> dict[str, str]:
        """Return the container env block this runtime uses to authenticate inference.

        Secret-bearing vars carry the operator ``${secret.<name>}`` placeholder; the
        value is synced server-side. An unsupported credential kind fails here, at the
        runtime owner, before a service is rendered.
        """

        if not self.supports_credential(credential):
            raise ValueError(f"The {self.display_label()} runtime cannot use a {credential.kind} credential.")
        return self._api_key_env(backend, secret_name)

    def auth_secret_value(self, credential: Any) -> str:
        """Return the secret payload synced to the operator store for ``credential``.

        The value stored under the agent's inference secret name and that
        :meth:`auth_env`'s ``${secret.<name>}`` placeholder resolves to in the container.
        The generic runtime syncs the raw credential secret (API key or bearer token); a
        runtime needing a richer shape (OpenCode's OAuth ``auth.json``) overrides this.
        """

        return str(credential.secret_value() or "")

    @staticmethod
    def _api_key_env(backend: InferenceBackend, secret_name: str) -> dict[str, str]:
        """Return ``{vendor_api_key_env: placeholder}`` from the provider's own env names."""

        names = backend.api_key_env
        if not names:
            raise ValueError(f"{backend.label} inference does not declare an API-key env var.")
        placeholder = operator_secret_ref(secret_name)
        return {name: placeholder for name in names}


class NoRuntime(AgentRuntime):
    """Null-object runtime for a workspace-only agent — renders no service."""

    key = "none"
    label = "None"
    service_template_name = ""


class OpenCodeRuntime(AgentRuntime):
    """OpenCode (ACP over a WebSocket): an API key, or Anthropic Personal-Plans OAuth.

    A static key renders the provider's own key env (``ANTHROPIC_API_KEY`` etc.). OpenCode
    has *no env path* for an OAuth token — it reads OAuth only from its native ``auth.json``
    store and needs a community Anthropic auth plugin (bundled in the opencode service image)
    to refresh and bear the token. We sync that store as a base64 blob in
    :attr:`oauth_env`; the image entrypoint decodes it into ``OPENCODE_AUTH_CONTENT``.
    base64 keeps the JSON (quotes, braces) opaque to YAML and the operator's secret
    substitution. The model handle is the catalogue's provider-qualified id (e.g.
    ``anthropic/claude-opus-4-8``).

    WARNING: using a Claude Pro/Max (Personal Plans) OAuth token in OpenCode is against
    Anthropic's terms and risks account suspension — OpenCode removed built-in support in
    1.3.0. Prefer a static API-key credential. OAuth stays disabled until the operator
    sets ``ANGEE_OPENCODE_OAUTH_ENABLED`` *and* builds the opencode image with the auth plugin
    (see ``OPENCODE_ANTHROPIC_AUTH_PLUGIN`` in the service Dockerfile); enabling it without
    the plugin would silently drop Anthropic from the model list.
    """

    key = "opencode"
    label = "OpenCode"
    icon = "opencode"
    service_template_name = "opencode"
    # OpenCode OAuth via the community Anthropic plugin is Anthropic-only; this is the
    # provider id key under which the token is stored in OpenCode's auth.json.
    oauth_provider_id: ClassVar[str] = "anthropic"
    # Container env carrying the base64 auth.json; the image entrypoint decodes it into
    # OPENCODE_AUTH_CONTENT before launching opencode.
    oauth_env: ClassVar[str] = "ANGEE_OPENCODE_AUTH_B64"
    # OAuth needs a community Anthropic plugin in the opencode image. Allowing OAuth without
    # it would silently drop Anthropic from the model list (the original bug), so OAuth is
    # gated on an operator opt-in that pairs with building the image with the plugin.

    def supports_credential(self, credential: Any) -> bool:
        """Allow OAuth only when opted in (plugin bundled) and the token can be refreshed.

        OpenCode's plugin renews the access token from the stored refresh token, so an OAuth
        credential carrying no refresh token would authenticate only until the short-lived
        access token expires — refuse it up front rather than provision an agent that dies
        silently. Static keys defer to the base (which OpenCode always supports).
        """

        if credential.kind == CredentialKind.OAUTH:
            if not settings.ANGEE_OPENCODE_OAUTH_ENABLED:
                return False
            return bool(credential.reveal().get("refresh_token"))
        return super().supports_credential(credential)

    def auth_env(self, *, backend: InferenceBackend, credential: Any, secret_name: str) -> dict[str, str]:
        """Render the OAuth auth.json env (base64), or the provider's static key env."""

        if credential.kind == CredentialKind.OAUTH:
            if not self.supports_credential(credential):
                raise ValueError(f"The {self.display_label()} runtime cannot use a {credential.kind} credential.")
            return {self.oauth_env: operator_secret_ref(secret_name)}
        return super().auth_env(backend=backend, credential=credential, secret_name=secret_name)

    def auth_secret_value(self, credential: Any) -> str:
        """Sync OpenCode's base64 ``auth.json`` for OAuth, else the raw key (static)."""

        if credential.kind == CredentialKind.OAUTH:
            return self._oauth_auth_content(credential)
        return super().auth_secret_value(credential)

    def _oauth_auth_content(self, credential: Credential) -> str:
        """Return base64 of OpenCode's ``auth.json`` for an Anthropic OAuth credential.

        The plugin refreshes the access token from the stored refresh token, so the
        refresh token (not just a short-lived access token) is what makes this durable.
        """

        material = credential.reveal()
        expires = credential.expires_at
        entry = {
            "type": "oauth",
            "refresh": str(material.get("refresh_token") or ""),
            "access": str(material.get("access_token") or ""),
            "expires": int(expires.timestamp() * 1000) if expires is not None else 0,
        }
        payload = json.dumps({self.oauth_provider_id: entry}, separators=(",", ":"))
        return base64.b64encode(payload.encode()).decode()


class ClaudeCodeRuntime(AgentRuntime):
    """Claude Code: Anthropic-native, accepts both a static key and an OAuth token.

    An OAuth credential renders Claude Code's token env plus the Anthropic beta
    header; a static key renders the vendor ``ANTHROPIC_API_KEY``. The handle is the
    provider's native model name (Claude Code talks to Anthropic directly).
    """

    key = "claude_code"
    label = "Claude Code"
    icon = "anthropic"
    service_template_name = "claude-code"
    supported_credential_kinds = frozenset({CredentialKind.STATIC_TOKEN, CredentialKind.OAUTH})

    def model_handle(self, model: InferenceModel) -> str:
        """Return the provider's native model name, falling back to the catalogue handle."""

        return model.provider_model_name

    def auth_env(self, *, backend: InferenceBackend, credential: Any, secret_name: str) -> dict[str, str]:
        """Render Claude Code's OAuth token env (plus beta header), or the static key env."""

        if credential.kind == CredentialKind.OAUTH:
            placeholder = operator_secret_ref(secret_name)
            return {
                "ANTHROPIC_AUTH_TOKEN": placeholder,
                "CLAUDE_CODE_OAUTH_TOKEN": placeholder,
                "ANTHROPIC_CUSTOM_HEADERS": f"anthropic-beta: {ANTHROPIC_OAUTH_BETA_HEADER}",
            }
        return super().auth_env(backend=backend, credential=credential, secret_name=secret_name)

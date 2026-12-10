"""Send one HTTP request through the pinned client and return its parsed answer."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any, Literal
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit
from xml.parsers import expat

from django.apps import apps
from django.core.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator
from pydantic.json_schema import JsonDict
from rebac import to_object_ref

from angee.base.models.identity import instance_from_public_id
from angee.base.validators import validate
from angee.integrate.http import HttpClient, HttpRefusal
from angee.integrate.net import parse_http_url
from angee.workflows.formatting import render_format_text, render_format_value
from angee.workflows.schemas import InputName, embed_schema, named_input_schema, unique_input_names
from angee.workflows.steps import Retryable, RetryPolicy, Settlement, Step, StepMode
from angee.workflows.triggers import TriggerGrantTarget
from angee.workflows_integrate.xml_reader import DtdRefused, parse_xml_without_dtd, xml_to_json

DEFAULT_MAX_BYTES = 1_000_000
"""The default answer size cap."""
MAX_BYTES = 2_000_000
"""The largest answer a request may read: its parsed body must fit a step's kept output."""

IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})
BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
_ORIGIN = re.compile(r"^[^/?#]*(?://[^/?#]*)?")
"""A URL's scheme and authority: everything before its path, query or fragment."""
REFUSED_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "host",
    # Well-known API-key headers: a key belongs on the connection's credential, where it is stored encrypted.
    "x-api-key", "api-key", "apikey", "x-auth-token", "x-access-token", "x-goog-api-key",
    "ocp-apim-subscription-key",
})
_TEMPLATE: JsonDict = {"widget": "textarea", "widgetOptions": {"template": {"inputs": "inputs"}}}
_LINE: JsonDict = {"widget": "textarea", "widgetOptions": {"template": {"inputs": "inputs", "singleLine": True}}}
_WITH_BODY: JsonDict = {"showWhen": {"field": "method", "in": ["POST", "PUT", "PATCH"]}}


class NameValue(BaseModel):
    """One query or header row; the value may hold placeholders."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=256)
    value: str = Field(default="", max_length=8192)


def _rows(label: str) -> Any:
    """Name and value rows a person adds and removes: the FormSpec ``list`` widget, one name/value object per row."""
    return Field(default=[], max_length=50, json_schema_extra={"widget": "list"}, title=label)


class HttpInput(BaseModel):
    """``context`` passes through to the output unchanged; named inputs are read as ``input[name]``."""

    model_config = ConfigDict(extra="allow")
    context: JsonValue = Field(default=None, title="Context passed through")


class HttpRequestConfig(BaseModel):
    """What to send, where, and how to read the answer."""

    model_config = ConfigDict(extra="forbid")
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    connection: str | None = Field(
        default=None, json_schema_extra={"relation": {"resource": "integrate.HttpApiConnection"}},
    )
    """An HTTP API connection: its base URL, allowed hosts and credential. None sends to a public https URL."""
    url: str = Field(min_length=1, max_length=4096, json_schema_extra=_LINE)
    """A path joined to the connection's base URL, or a full https URL."""
    inputs: list[InputName] = Field(default=[], json_schema_extra={"widget": "tagInput"})
    """Named inputs beside ``context``, each bound on its own; values read them as ``input[name]``."""
    query: list[NameValue] = _rows("Query")
    headers: list[NameValue] = _rows("Headers")
    body_type: Literal["none", "json", "form", "raw"] = Field(default="none", json_schema_extra=_WITH_BODY)
    body: str = Field(default="", max_length=65536, json_schema_extra={**_TEMPLATE, **_WITH_BODY})
    """JSON text for ``json`` and ``form`` (an object); its string values render. ``raw`` renders as text."""
    response_format: Literal["auto", "json", "xml", "text"] = "auto"
    output: dict[str, Any] | None = Field(default=None, json_schema_extra={"widget": "jsonSchemaFields"})
    """The JSON schema of the answer body; it fails the step when the body does not match."""
    timeout: int = Field(default=30, ge=1, le=120)
    """Seconds to wait for the answer."""
    max_bytes: int = Field(default=DEFAULT_MAX_BYTES, ge=1, le=MAX_BYTES)
    """The largest answer read; a bigger answer fails the step."""

    @field_validator("inputs")
    @classmethod
    def unique_inputs(cls, names: list[str]) -> list[str]:
        """Refuse repeated or reserved input names at publication."""
        if "context" in names:
            raise ValueError("Input names cannot be context.")
        return unique_input_names(names)

    @field_validator("headers")
    @classmethod
    def no_secret_headers(cls, rows: list[NameValue]) -> list[NameValue]:
        """Keep credentials on the connection, where they are stored encrypted."""
        if any(row.name.strip().lower() in REFUSED_HEADERS for row in rows):
            raise ValueError("Set auth and API keys on the connection, not as a header.")
        return rows

    @model_validator(mode="after")
    def literal_host_without_connection(self) -> HttpRequestConfig:
        """A URL with no connection names its https host literally; placeholders go in its path or query."""
        if self.connection is None:
            origin = _ORIGIN.match(self.url)
            if origin is None or any(mark in origin.group(0) for mark in "{}"):
                raise ValueError("Without a connection, the URL's scheme and host cannot hold placeholders.")
            try:
                parse_http_url(self.url, secure=True)
            except ValidationError as error:
                raise ValueError(f"Without a connection, {error.messages[0]}") from None
        return self

    @field_validator("output")
    @classmethod
    def checked_schema(cls, schema: dict[str, Any] | None) -> dict[str, Any] | None:
        """Require a schema the step's output schema can embed."""
        if schema is not None:
            try:
                embed_schema(schema, {})
            except ValidationError as error:
                raise ValueError("; ".join(error.messages)) from None
        return schema

    @model_validator(mode="after")
    def body_only_when_sent(self) -> HttpRequestConfig:
        """Only POST, PUT and PATCH carry a body; JSON and form bodies must be JSON text."""
        if self.method not in BODY_METHODS:
            if self.body_type != "none" or self.body.strip():
                raise ValueError(f"A {self.method} request cannot have a body.")
            return self
        if self.body_type in ("json", "form"):
            try:
                parsed = json.loads(self.body or "null")
            except ValueError:
                raise ValueError("The body must be JSON text.") from None
            if self.body_type == "form" and not isinstance(parsed, dict):
                raise ValueError("A form body must be a JSON object.")
        return self


def _render(value: Any, values: dict[str, Any]) -> Any:
    """Render every string in parsed JSON; a lone placeholder keeps its JSON type."""
    if isinstance(value, str):
        return render_format_value(value, values=values, label="body")
    if isinstance(value, list):
        return [_render(item, values) for item in value]
    if isinstance(value, dict):
        return {key: _render(item, values) for key, item in value.items()}
    return value


def _format(response: Any, configured: str) -> str:
    if configured != "auto":
        return configured
    kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind.endswith("json"):
        return "json"
    if kind.endswith("xml") or kind in ("text/xml", "application/xml"):
        return "xml"
    return "text"


class HttpRequest(Step[HttpInput, None, HttpRequestConfig]):
    """Send one request and return ``{"body": <parsed answer>, "context": <input context>}``.

    The pinned client refuses private addresses and follows no redirect. Auth comes
    only from the connection's credential. Each value a placeholder puts in the URL
    is percent-encoded, so it cannot add a path segment, a query or a fragment. GET
    and HEAD may run twice; any other method that may have been sent needs the
    duplicate acknowledgement before it runs again, and one that provably was not
    sent retries. A trigger-started run reads the connection through the viewer
    grant its trigger delegated when it was enabled.
    """

    key = "http_request"
    icon = "link"
    label = "HTTP request"
    summary = "Send an HTTP request to an API or a public URL and read the answer."
    mode = StepMode.IO
    timeout = timedelta(seconds=150)
    retry = RetryPolicy(max_attempts=3, backoff=timedelta(seconds=2))

    @classmethod
    def effect_idempotent_for(cls, config: Any) -> bool:
        """GET and HEAD read; any other method may change the far side."""
        return config is not None and config.method in IDEMPOTENT_METHODS

    @classmethod
    def row_label(cls, input: Any, *, subject_model: Any) -> str:
        """Name one request by what its context calls it (a source's ``name`` or ``title``), else ``""``."""
        del subject_model
        context = input.get("context") if isinstance(input, dict) else None
        for key in ("name", "title", "label"):
            named = context.get(key) if isinstance(context, dict) else None
            if isinstance(named, str) and named.strip():
                return named.strip()[:200]
        return ""

    @classmethod
    def input_schema(cls, *, config: Any = None) -> dict[str, Any]:
        """Expose ``context`` and the configured named inputs."""
        base = {**super().input_schema(), "additionalProperties": False}
        return named_input_schema(base, config.inputs) if config is not None and config.inputs else base

    @classmethod
    def output_schema(cls, *, config: Any = None, outcomes: set[str] | None = None) -> dict[str, Any]:
        """Give ``body`` the configured answer schema, so publication checks later bindings against it."""
        if config is None:
            return {}
        definitions: dict[str, Any] = {}
        body = embed_schema(config.output, definitions) if config.output is not None else {}
        schema = {
            "type": "object", "properties": {"body": body, "context": {}},
            "required": ["body"], "additionalProperties": False,
        }
        return {**schema, "$defs": definitions} if definitions else schema

    @classmethod
    def grant_targets(cls, config: Any) -> tuple[TriggerGrantTarget, ...]:
        """The principal views the configured connection; lending it needs write on it and on its credential."""
        if config.connection is None:
            return ()
        model = apps.get_model("integrate", "HttpApiConnection")
        connection = instance_from_public_id(model, config.connection, queryset=model.system_queryset())
        if connection is None:
            raise ValidationError("The configured connection does not exist.")
        parent = apps.get_model("integrate", "Integration").system_queryset().get(pk=connection.pk)
        if connection.credential_id is None:
            return (TriggerGrantTarget(to_object_ref(parent), "viewer", grant_permission="write"),)
        return (TriggerGrantTarget(
            to_object_ref(parent), "viewer", grant_permission="delegate", grant_resource=to_object_ref(connection),
        ),)

    def run(self, ctx: Any) -> Settlement:
        config = ctx.config
        values = {"input": ctx.input.model_dump(mode="json")}
        target = render_format_text(config.url, values=values, label="URL", escape=_url_value).strip()
        auth: dict[str, str] = {}
        auth_query: list[tuple[str, str]] = []
        if config.connection is not None:
            model = apps.get_model("integrate", "HttpApiConnection")
            connection = ctx.load(model, config.connection, permission="read")
            ctx.run.version.require_publisher_access(self.grant_targets(config))
            url = connection.request_url(target)
            auth, auth_query = connection.auth()
        else:
            url = target
            parse_http_url(url, secure=True)
        parts = urlsplit(url)
        if any(unquote(segment) in (".", "..") for segment in parts.path.split("/")):
            raise ValidationError("A request path cannot hold . or .. segments.")
        host = parts.hostname or ""
        pairs = [(row.name, render_format_text(row.value, values=values, label="query")) for row in config.query]
        if {name for name, _value in pairs} & {name for name, _value in auth_query}:
            raise ValidationError("Set the API key on the connection, not as a query parameter.")
        if pairs or auth_query:
            query = urlencode([*pairs, *auth_query])
            url = urlunsplit(parts._replace(query=f"{parts.query}&{query}" if parts.query else query))
        headers = {
            row.name.strip(): render_format_text(row.value, values=values, label="header") for row in config.headers
        }
        if {name.lower() for name in headers} & {name.lower() for name in auth}:
            raise ValidationError("Set auth on the connection, not as a header.")
        content, kind = self.body(config, values)
        if kind:
            headers.setdefault("Content-Type", kind)
        idempotent = config.method in IDEMPOTENT_METHODS

        def refused(refusal: HttpRefusal) -> Exception:
            if refusal.cause == "oversized":
                return ValidationError(f"The answer from {host} is over {_size(config.max_bytes)}.")
            message = refusal.public_message(host)
            if refusal.cause == "not_sent":
                # No request byte left: even a write may be sent again.
                ctx.retract_effect()
                return Retryable(message, reader_reason=message)
            if idempotent and refusal.transient:
                return Retryable(message, reader_reason=message)
            return ValidationError(message)

        ctx.heartbeat()
        seconds = min(float(config.timeout), ctx.io_seconds())
        if seconds <= 0:
            raise Retryable("No time is left in this attempt to wait for an answer.",
                            reader_reason="The request was not sent; it will be retried.")
        ctx.begin_effect()
        try:
            response = HttpClient().request(
                config.method, url, headers={**headers, **auth}, body=content,
                max_bytes=config.max_bytes, timeout=config.timeout, deadline=seconds, error=refused,
            )
        finally:
            ctx.renew()
        if response.has_redirect_location:
            location = urlsplit(response.headers.get("location", "")).hostname or host
            raise ValidationError(f"{host} answered with a redirect to {location}; redirects are not followed.")
        if not response.is_success:
            raise refused(HttpRefusal.of(response))
        body = self.parse(response, config)
        if config.output is not None:
            try:
                validate(config.output, body)
            except ValidationError:
                raise ValidationError("The response does not match the output schema.") from None
        ctx.note(f"{config.method} {host}: HTTP {response.status_code}.")
        return ctx.done({"body": body, "context": ctx.input.context})

    @staticmethod
    def body(config: HttpRequestConfig, values: dict[str, Any]) -> tuple[bytes | None, str]:
        """Return the rendered body and its default content type."""
        if config.body_type == "none":
            return None, ""
        if config.body_type == "raw":
            return render_format_text(config.body, values=values, label="body").encode(), ""
        rendered = _render(json.loads(config.body or "null"), values)
        if config.body_type == "form":
            return urlencode({key: "" if item is None else str(item) for key, item in rendered.items()}).encode(), (
                "application/x-www-form-urlencoded"
            )
        return json.dumps(rendered).encode(), "application/json"

    @staticmethod
    def parse(response: Any, config: HttpRequestConfig) -> Any:
        """Read the answer as JSON, XML (no DTD) or text."""
        content = response.content
        kind = _format(response, config.response_format)
        if config.method == "HEAD" or not content:
            return None if kind != "text" else ""
        if kind == "json":
            try:
                return json.loads(content)
            except ValueError:
                raise ValidationError("The response is not valid JSON.") from None
        if kind == "xml":
            try:
                return xml_to_json(parse_xml_without_dtd(content))
            except DtdRefused:
                raise ValidationError("The response declares a DTD, which is not read.") from None
            except expat.ExpatError:
                raise ValidationError("The response is not valid XML.") from None
        return response.text


def _url_value(text: str) -> str:
    """Percent-encode one value a placeholder puts in a URL, slashes included."""
    return quote(text, safe="")


def _size(limit: int) -> str:
    return f"{limit / 1_000_000:g} MB" if limit >= 1_000_000 else f"{limit} bytes"

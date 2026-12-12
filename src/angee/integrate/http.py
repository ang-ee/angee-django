"""Shared SSRF-pinned outbound HTTP for integration backends.

The single owner of "make one outbound HTTP request." The transport is httpx2 over
a custom httpcore2 network backend (:class:`_PinnedBackend`) that resolves the host
once and dials a validated IP — closing the resolve-then-connect (DNS-rebind) gap
— while httpcore2's ``start_tls(server_hostname=…)`` keeps TLS verification on the
original hostname. The address judgement is owned by ``net.is_unsafe_address``;
this module only pins and dials.

One outbound-network policy lives here and everything composes it: integration
backends reach it as ``self.http`` (:class:`HttpClientMixin`), and the OAuth client
hands the same ``HttpClient.transport_factory`` transport to Authlib, whose OAuth2
client is an ``httpx2.Client`` — a transport from another HTTP stack cannot serve
it. TLS trusts
the system store through the stdlib context (``ssl.create_default_context``) per
docs/backend/guidelines.md, not httpx2's own default context.

By default only public addresses are dialled. ``allow_private=True`` is the
operator-configured-connection policy — a self-hosted host on a private network:
it permits RFC-1918 / loopback so those connections work, but still rejects the
SSRF escapes that have no legitimate target either way — cloud metadata (the
well-known IPs, link-local ``169.254/16``, and the RFC 6598 shared range that
front metadata services), multicast, and unspecified. Redirects are not followed
unless requested through native ``follow_redirects`` or the bounded,
method-preserving ``same_origin_redirects`` policy; each hop re-enters the pinned
backend.

A vendor's typed JSON request is :meth:`HttpClient.request_model`. Whatever
brings it no usable answer is one :class:`HttpRefusal`, classified once, which
the vendor turns into its own ``IntegrationError`` (:meth:`HttpRefusal.as_error`).
"""

from __future__ import annotations

import logging
import ssl
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar, Literal, overload

import httpcore2
import httpx2
from django.core.exceptions import ValidationError
from django.utils import timezone

from angee.base.serialization import decode_json

from .errors import (
    IntegrationError,
    RequestNotBuiltError,
    RequestNotSentError,
    is_transient_failure,
    is_transient_status,
)
from .net import (
    AddressNotAllowedError,
    canonical_address,
    is_unsafe_address,
    parse_http_url,
    resolved_addresses,
)

if TYPE_CHECKING:
    from pydantic import BaseModel

HTTP_TIMEOUT_SECONDS = 10
"""Default timeout (seconds) for one outbound request."""

JSON_MAX_BYTES = 8 * 1024 * 1024
"""The largest JSON answer :meth:`HttpClient.request_model` reads unless its caller sets another cap."""

_DOWNLOAD_CHUNK_BYTES = 64 * 1024
"""Maximum chunk read while enforcing a capped streamed download."""

class _RequestOriginOnly(logging.Filter):
    """Log only the origin of each request URL httpx2 reports.

    httpx2 logs every request's full URL at INFO. A URL's path and query can be a
    credential (a private calendar feed, a signed download), so the log keeps the
    scheme, host and port, and drops the rest.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                f"{arg.scheme}://{arg.netloc.decode('ascii', 'replace')}/…" if isinstance(arg, httpx2.URL) else arg
                for arg in record.args
            )
        return True


logging.getLogger("httpx2").addFilter(_RequestOriginOnly())

_SSL_CONTEXT = ssl.create_default_context()
"""One shared system-trust-store TLS context reused by every pinned transport, so the
CA bundle is parsed once rather than on every outbound request."""

RETRY_AFTER_LIMIT = timedelta(days=1)
"""The longest ``Retry-After`` delay honoured; a longer hint is treated as absent."""

_CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})
"""The headers HTTP defines to carry a credential or a cookie (RFC 9110 §11.6.2, §11.7.2; RFC 6265): a refusal
never keeps them."""


def retry_after(response: httpx2.Response | DownloadResult, *, now: datetime | None = None) -> timedelta | None:
    """Return the ``Retry-After`` of ``response`` as a positive delay, or ``None`` (RFC 9110 §10.2.3).

    The header is delay-seconds or an HTTP-date, which is measured from ``now`` (the
    current time when omitted). An absent, malformed, past or zero value, or one
    past :data:`RETRY_AFTER_LIMIT`, is ``None``, so the caller keeps its own
    backoff. :meth:`HttpRefusal.of` reads it for every refused answer.
    """

    value = response.headers.get("Retry-After", "").strip()
    if value.isdecimal():
        seconds = int(value)
        return timedelta(seconds=seconds) if 0 < seconds <= RETRY_AFTER_LIMIT.total_seconds() else None
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if moment.tzinfo is None:
        return None
    delay = moment - (now or timezone.now())
    return delay if timedelta(0) < delay <= RETRY_AFTER_LIMIT else None


class RedirectOriginError(ValidationError):
    """A redirect would send the request to a different origin."""


class ResponseTooLargeError(ValidationError):
    """The decoded response body exceeds the caller's byte limit."""


def same_origin(first: str | httpx2.URL, second: str | httpx2.URL) -> bool:
    """Compare normalized URL origins, including effective ports and excluding credentials."""

    left, right = httpx2.URL(first), httpx2.URL(second)
    return (left.scheme, left.host, left.port) == (right.scheme, right.host, right.port)


@dataclass(frozen=True, slots=True)
class OutboundBudget:
    """Hard bounds for one redirecting, decoded outbound download."""

    requests: int = 5
    redirects: int = 4
    bytes: int = 512 * 1024
    deadline_seconds: float = 10.0

    def __post_init__(self) -> None:
        if self.requests < 1 or self.redirects < 0 or self.bytes < 1 or self.deadline_seconds <= 0:
            raise ValueError("Outbound budget values must be positive (redirects may be zero).")


@dataclass(frozen=True, slots=True)
class DownloadResult:
    """A bounded download's final validated response facts: a success, or a status the caller listed.

    headers are the final response's, read case-insensitively (validators,
    ``Retry-After``); a listed non-success status carries an empty ``content``.
    """

    content: bytes
    final_url: str
    content_type: str
    status_code: int
    headers: httpx2.Headers = field(default_factory=httpx2.Headers)


@dataclass(frozen=True, slots=True)
class HttpRefusal:
    """Why one request brought no usable answer: the facts a caller composes its error from, never their text.

    A refused answer has its non-success ``status``, its ``Retry-After``, its
    parsed JSON ``body`` and its ``headers`` (:meth:`of`); the status decides,
    so a body over the cap, one httpx2 cannot decode, or one ``decode_json``
    refuses as malformed is simply absent. Any other refusal keeps the
    ``failure`` that stopped the request, which the caller's factory sees
    before the owner chains it.

    ``headers`` are a copy of the answer's, httpx2's case-insensitive type, for
    a vendor's own signal (a rate limit's remaining requests and reset): read
    them, never show them. They exclude the credential and cookie headers
    (:data:`_CREDENTIAL_HEADERS`), and neither the refusal's ``repr`` nor any
    message the owner composes includes a header value.
    """

    status: int | None = None
    retry_after: timedelta | None = None
    body: Any = None
    failure: Exception | None = None
    headers: Mapping[str, str] = field(default_factory=httpx2.Headers, repr=False)

    def __post_init__(self) -> None:
        if (self.status is None) == (self.failure is None):
            raise ValueError("A refusal has a status or a failure, never both or neither.")

    @classmethod
    def of(cls, answer: httpx2.Response | DownloadResult, body: bytes | None = None) -> HttpRefusal:
        """Return the refusal a non-success ``answer`` states; ``body`` is its content when read apart (a stream)."""

        content = answer.content if body is None else body
        try:
            parsed = decode_json(content) if content else None
        except ValueError:
            parsed = None
        headers = httpx2.Headers(
            [(name, value) for name, value in answer.headers.multi_items() if name.lower() not in _CREDENTIAL_HEADERS]
        )
        return cls(status=answer.status_code, retry_after=retry_after(answer), body=parsed, headers=headers)

    @property
    def cause(self) -> Literal["status", "not_sent", "unreachable", "oversized", "unreadable"]:
        """What stopped the request: a ``"status"``, or a failure. ``"not_sent"`` left no request bytes, so
        even a write may be sent again: a connection that could not be made (:class:`RequestNotSentError`, or
        httpx2's own connect failure from a transport other than the pinned one), or a request the HTTP library
        would not build (:class:`RequestNotBuiltError`); ``"unreachable"``, any other transport failure (a read
        timeout, a dropped connection), brought no answer and may have taken effect; ``"oversized"`` is a success
        answer over the byte cap; ``"unreadable"`` is a success answer whose body httpx2 cannot decode or does not
        validate.
        """

        if self.status is not None:
            return "status"
        if isinstance(self.failure, (RequestNotSentError, httpx2.ConnectError, httpx2.ConnectTimeout)):
            return "not_sent"
        if isinstance(self.failure, ResponseTooLargeError):
            return "oversized"
        if isinstance(self.failure, (ValueError, httpx2.DecodingError)):
            return "unreadable"
        return "unreachable"

    @property
    def transient(self) -> bool:
        """Whether a later attempt can outlive this refusal: ``is_transient_status``, else ``is_transient_failure``.

        A transport failure can be outlived. An oversized or unreadable answer
        cannot: the same request brings the same answer. Nor can a request not
        built: the same request fails the same way.
        """

        if self.status is not None:
            return is_transient_status(self.status)
        return self.failure is not None and is_transient_failure(self.failure)

    def public_message(self, service: str) -> str:
        """Return an operator message naming ``service`` that states only this refusal's facts."""

        if isinstance(self.failure, RequestNotBuiltError):
            return f"The request to {service} could not be sent as configured."
        cause = self.cause
        if cause == "not_sent":
            return f"{service} could not be reached."
        if cause == "unreachable":
            return f"{service} did not answer."
        if cause == "oversized":
            return f"{service} returned an oversized response."
        if cause == "unreadable":
            return f"{service} returned an unreadable response."
        if self.status == 429:
            return f"{service} is rate limiting requests (HTTP 429)."
        if self.transient:
            return f"{service} is temporarily unavailable (HTTP {self.status})."
        return f"{service} refused the request (HTTP {self.status})."

    def as_error[E: IntegrationError](
        self, error: type[E], service: str, *, public_message: str | None = None, transient: bool | None = None,
        retry_after: timedelta | None = None,
    ) -> E:
        """Return ``error`` for ``service`` built from these facts, or from the vendor's statement of its own case.

        Each keyword is used when given, the refusal's fact otherwise: ``public_message`` words the case;
        ``transient`` says whether a later attempt can outlive it (a rate limit the vendor answers with a refusing
        status); ``retry_after`` is the vendor's own wait (one its body or headers name), which implies transience
        unless ``transient`` says otherwise, as on ``IntegrationError``. The refusal keeps stating only the answer.
        """

        return error(
            public_message or self.public_message(service),
            transient=(self.transient if retry_after is None else None) if transient is None else transient,
            retry_after=self.retry_after if retry_after is None else retry_after,
        )


@dataclass(slots=True)
class OutboundBudgetState:
    """Mutable accounting shared by every download in one outbound operation."""

    budget: OutboundBudget
    started: float = field(default_factory=time.monotonic)
    requests: int = 0
    redirects: int = 0
    bytes: int = 0

    def remaining_seconds(self) -> float:
        return self.budget.deadline_seconds - (time.monotonic() - self.started)


class _PinnedBackend(httpcore2.SyncBackend):
    """httpcore2 backend that resolves once, rejects SSRF-unsafe addresses, and dials
    a validated IP — so a DNS rebind between check and connect cannot move the
    request. ``net.is_unsafe_address`` owns the judgement; this only pins and dials.
    """

    def __init__(self, *, allow_private: bool) -> None:
        """Bind the address policy for every connection this backend dials."""

        super().__init__()
        self._allow_private = allow_private

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore2.NetworkStream:
        """Resolve ``host``, reject unsafe addresses, and dial a validated IP.

        ``host`` is the origin hostname; httpcore2 later calls
        ``start_tls(server_hostname=host)``, so dialing a validated IP here leaves
        SNI and certificate verification on the real hostname.
        """

        last_error: Exception | None = None
        for address in self._validated_addresses(host, port, timeout=timeout):
            try:
                return super().connect_tcp(
                    str(address),
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore2.ConnectError, httpcore2.ConnectTimeout, OSError) as exc:
                last_error = exc
        raise RequestNotSentError() from last_error

    def _validated_addresses(self, host: str, port: int, *, timeout: float | None) -> tuple[Any, ...]:
        """Return every resolved address for ``host``, or raise if any is unsafe."""

        addresses = tuple(canonical_address(address) for address in resolved_addresses(host, port, timeout=timeout))
        for address in addresses:
            if is_unsafe_address(address, allow_private=self._allow_private):
                raise AddressNotAllowedError()
        return addresses


class PinnedTransport(httpx2.HTTPTransport):
    """An httpx2 transport whose connections are SSRF-pinned and whose TLS trusts the
    system store. The shared pinned-httpx2 primitive: :class:`HttpClient` issues
    requests over it, and the OAuth client hands it to Authlib's ``OAuth2Client``.
    """

    def __init__(self, *, allow_private: bool = False) -> None:
        """Build a pinned transport; ``allow_private`` permits self-hosted RFC-1918 hosts."""

        super().__init__(verify=_SSL_CONTEXT, retries=0)
        # httpx2.HTTPTransport builds the connection pool but exposes no public seam to
        # inject a network backend, so swap httpcore2's private ``_network_backend``
        # before any request. Fail loudly if a future httpx2/httpcore2 renames it: a
        # silent fallback to the default backend would disable SSRF pinning (fail-open).
        pool = self._pool
        # httpx2/httpcore2 private transport injection fails closed if the pool API changes.
        if not hasattr(pool, "_network_backend"):
            raise RuntimeError(
                "httpx2/httpcore2 changed: ConnectionPool exposes no '_network_backend'; SSRF "
                "pinning would be disabled — re-verify PinnedTransport against the new version."
            )
        pool._network_backend = _PinnedBackend(allow_private=allow_private)

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        """Classify native connect/handshake failures, and a request h11 will not build, as provably not sent.

        h11 refuses a header value before writing anything; that refusal is
        :class:`RequestNotBuiltError`, raised apart from h11's error, whose text
        quotes the value. A connect failure keeps its cause.
        """

        try:
            return super().handle_request(request)
        except (httpx2.ConnectError, httpx2.ConnectTimeout) as error:
            raise RequestNotSentError() from error
        except httpx2.LocalProtocolError:
            pass
        raise RequestNotBuiltError()


class HttpClient:
    """A reusable SSRF-pinned outbound HTTP client over httpx2.

    Stateless to the caller — one instance per backend is fine. Each call gates the
    URL, pins via :class:`PinnedTransport`, and dials the validated IP; a DNS rebind
    between check and connect cannot redirect it. A caller-supplied ``Host`` header
    cannot displace the URL's real host. Redirects are followed only when
    ``follow_redirects=True`` or a positive ``same_origin_redirects`` bound is
    supplied to ``request`` (each hop re-validates).
    """

    transport_factory: ClassVar[Callable[..., httpx2.BaseTransport]] = PinnedTransport
    """Build each outbound transport, this client's and the OAuth client's, with ``allow_private``.

    The one network seam: ``angee.integrate.testing.http.mock_transport`` scripts
    responses here. Overrides must be a transport class or a ``staticmethod`` so
    instance access does not bind the factory to this client.
    """

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
        follow_redirects: bool = False,
        timeout: int = HTTP_TIMEOUT_SECONDS,
    ) -> httpx2.Response:
        """GET ``url`` and return the response."""

        return self.request(
            "GET", url, headers=headers, allow_private=allow_private, follow_redirects=follow_redirects, timeout=timeout
        )

    def download_capped(
        self,
        url: str,
        *,
        cap: int,
        headers: dict[str, str] | None = None,
        follow_redirects: bool = False,
        allow_private: bool = False,
        timeout: int = HTTP_TIMEOUT_SECONDS,
    ) -> bytes | None:
        """Stream a pinned GET without reading more than ``cap`` bytes."""

        if cap <= 0:
            return None
        result = self.download_bounded(
            url,
            headers=headers,
            allow_private=allow_private,
            budget=OutboundBudget(
                requests=6 if follow_redirects else 1,
                redirects=5 if follow_redirects else 0,
                bytes=cap,
                deadline_seconds=float(timeout),
            ),
        )
        return result.content if result is not None else None

    def download_bounded(
        self,
        url: str,
        *,
        budget: OutboundBudget = OutboundBudget(),
        budget_state: OutboundBudgetState | None = None,
        max_bytes: int | None = None,
        max_redirects: int | None = None,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
        statuses: Collection[int] = (),
    ) -> DownloadResult | None:
        """Download decoded bytes within one explicit request/redirect/deadline budget.

        Redirects are followed manually so every location re-enters URL parsing,
        DNS validation and the pinned transport while request and hop counts remain
        visible. ``iter_bytes`` enforces the cap after content decoding.
        Identity encoding is requested; if ignored, httpx2 may allocate a decoded
        network chunk before the cap is checked. See :meth:`request` for the
        residual decoder-memory bound.

        A conditional request sends its validators in ``headers``
        (``If-None-Match``, ``If-Modified-Since``). A non-success final status in
        ``statuses`` (a conditional GET's 304, a 429 or 5xx the caller reports
        itself) returns as a result with its headers and no content; any other
        returns ``None``, as an exhausted budget does.
        """

        if max_bytes is not None and max_bytes < 1:
            raise ValueError("max_bytes must be positive when provided.")
        if max_redirects is not None and max_redirects < 0:
            raise ValueError("max_redirects may not be negative.")
        state = budget_state or OutboundBudgetState(budget)
        if state.budget != budget:
            raise ValueError("A shared outbound budget state must use the supplied budget.")
        response_redirects = 0
        redirect_limit = budget.redirects if max_redirects is None else max_redirects
        parse_http_url(url)
        with httpx2.Client(transport=self.transport_factory(allow_private=allow_private)) as client:
            request = client.build_request("GET", url, headers=_request_headers(headers, capped=True))
            while True:
                parse_http_url(str(request.url))
                remaining = state.remaining_seconds()
                if remaining <= 0 or state.requests >= budget.requests:
                    return None
                request.extensions["timeout"] = httpx2.Timeout(min(float(HTTP_TIMEOUT_SECONDS), remaining)).as_dict()
                state.requests += 1
                try:
                    response = client.send(request, stream=True, follow_redirects=False)
                    try:
                        # Only a 3xx naming a location redirects; a 304 is a conditional GET's answer.
                        if response.has_redirect_location:
                            if (
                                response.next_request is None or response_redirects >= redirect_limit
                                or state.redirects >= budget.redirects
                            ):
                                return None
                            response_redirects += 1
                            state.redirects += 1
                            # Native redirect construction owns auth, cookies and Host.
                            request = response.next_request
                            continue
                        if not response.is_success:
                            if response.status_code not in statuses:
                                return None
                            return DownloadResult(
                                content=b"",
                                final_url=str(response.url),
                                content_type=response.headers.get("content-type", ""),
                                status_code=response.status_code,
                                headers=response.headers,
                            )
                        remaining_bytes = budget.bytes - state.bytes
                        if remaining_bytes <= 0:
                            return None
                        response_limit = min(remaining_bytes, max_bytes) if max_bytes is not None else remaining_bytes
                        content = _read_capped(response, max_bytes=response_limit, state=state)
                        if content is None:
                            return None
                        return DownloadResult(
                            content=content,
                            final_url=str(response.url),
                            content_type=response.headers.get("content-type", ""),
                            status_code=response.status_code,
                            headers=response.headers,
                        )
                    finally:
                        response.close()
                except RequestNotSentError as error:
                    if response_redirects:
                        raise httpx2.TransportError("HTTP request failed after an earlier request was sent.") from error
                    raise

    def post(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        allow_private: bool = False,
        follow_redirects: bool = False,
        timeout: int = HTTP_TIMEOUT_SECONDS,
    ) -> httpx2.Response:
        """POST ``body`` to ``url`` and return the response."""

        return self.request(
            "POST",
            url,
            headers=headers,
            body=body,
            allow_private=allow_private,
            follow_redirects=follow_redirects,
            timeout=timeout,
        )

    @contextmanager
    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        allow_private: bool = False,
        timeout: int | httpx2.Timeout = HTTP_TIMEOUT_SECONDS,
    ) -> Iterator[httpx2.Response]:
        """Keep one pinned response open for its caller's context lifetime.

        Native httpx2 owns streaming and closure. The shared URL, transport and
        header policy applies; redirects remain disabled. Native ``httpx2.Timeout``
        allows a transport owner to select separate connection and read limits.
        """

        parse_http_url(url)
        with httpx2.Client(
            transport=self.transport_factory(allow_private=allow_private), timeout=timeout,
        ) as client:
            with client.stream(
                method, url, headers=_request_headers(headers, capped=False),
                content=body, follow_redirects=False,
            ) as response:
                yield response

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        json: Any = None,
        allow_private: bool = False,
        follow_redirects: bool = False,
        same_origin_redirects: int = 0,
        max_bytes: int | None = None,
        timeout: int = HTTP_TIMEOUT_SECONDS,
        deadline: float | None = None,
        error: Callable[[HttpRefusal], Exception] | None = None,
    ) -> httpx2.Response:
        """Send one pinned request to ``url`` and return the response.

        ``body`` is sent as is, ``json`` through httpx2's own JSON encoding.
        Raises ``ValidationError`` when the URL is rejected by the gate, the
        permanent ``AddressNotAllowedError`` (a ``ValidationError``) when a resolved
        address is refused by the SSRF policy, and the transient
        ``RequestNotSentError`` for connection/DNS/TLS failures before sending.
        Write/read failures retain their uncertain transport type.
        ``same_origin_redirects`` follows at most that many 301/302/307/308 hops,
        retaining the method, body and headers. A changed origin raises
        ``RedirectOriginError`` before sending credentials. It is exclusive with native ``follow_redirects``;
        a missing location or exhausted hop bound returns the redirect response.
        ``max_bytes`` caps each decoded response body, redirect hops included:
        reading stops at the cap, and a success over it raises
        ``ResponseTooLargeError``. A capped request asks for
        an unencoded answer (``Accept-Encoding: identity``). If a server still
        encodes its response, httpx2 may decode a whole network chunk before the
        cap is checked: the cap bounds accepted decoded content, not peak decoder
        memory.
        A non-success status is the answer even when its body is over the cap
        or httpx2 cannot decode it: the response, or a redirect hop that is
        still followed, keeps its status with an empty body.
        A header value the HTTP library cannot encode or will not send raises
        the permanent :class:`RequestNotBuiltError`.
        With ``error``, a transport failure and a success over the cap or
        whose body httpx2 cannot decode raise what ``error`` returns for their
        :class:`HttpRefusal` instead, chained to the failure the refusal keeps,
        or that failure itself, unchanged, when ``error`` returns it (a request
        not sent that its caller passes on); the response is returned whatever
        its status. A request not built
        chains nothing: the library's text for it quotes the header value, which
        can be a credential, so its refusal keeps only the owner's own failure.
        ``HttpRefusal.cause`` tells a request not sent from one that may already
        have taken effect.
        ``deadline`` bounds the whole request in seconds, a capped body's reading
        included: no operation waits longer than ``timeout`` or what is left, and a
        capped body still arriving when it passes raises httpx2's ``ReadTimeout``.
        """

        if same_origin_redirects < 0 or (same_origin_redirects and follow_redirects):
            raise ValueError("same_origin_redirects must be nonnegative and exclusive with follow_redirects.")
        if max_bytes is not None and max_bytes < 1:
            raise ValueError("max_bytes must be positive when provided.")

        response_seen = False
        budget = None if deadline is None else OutboundBudgetState(OutboundBudget(deadline_seconds=deadline))

        def read_response(response: httpx2.Response) -> None:
            """Read each answer within the cap before httpx2 buffers it or follows its redirect.

            Only a success is oversized or undecodable: any other status outranks such a body, which is read no
            further and left empty.
            """

            nonlocal response_seen
            response_seen = True
            try:
                content = response.read() if max_bytes is None else _read_capped(
                    response, max_bytes=max_bytes, state=budget,
                )
                if content is None and budget is not None and budget.remaining_seconds() <= 0:
                    raise httpx2.ReadTimeout("The answer took longer than its deadline.", request=response.request)
                if content is None:
                    raise ResponseTooLargeError("HTTP response exceeds the byte limit.")
            except (httpx2.DecodingError, ResponseTooLargeError):
                if response.is_success:
                    raise
                response.close()
                content = b""
            # httpx2's read() has no cap or public body-cache setter. Store
            # the decoded cache it owns, preserving the native response.
            response._content = content

        try:
            with httpx2.Client(
                transport=self.transport_factory(allow_private=allow_private),
                timeout=timeout if budget is None else min(float(timeout), budget.budget.deadline_seconds),
                event_hooks={"response": [read_response]},
            ) as client:
                for hop in range(same_origin_redirects + 1):
                    parse_http_url(url)  # scheme/host gate; the pinned backend judges the address
                    try:
                        response = client.request(
                            method, url,
                            headers=_request_headers(headers, capped=max_bytes is not None),
                            content=body, json=json, follow_redirects=follow_redirects,
                        )
                    except RequestNotSentError as not_sent:
                        if response_seen:
                            raise httpx2.TransportError(
                                "HTTP request failed after an earlier request was sent."
                            ) from not_sent
                        raise
                    if (
                        hop == same_origin_redirects
                        or response.status_code not in {301, 302, 307, 308}
                        or not response.headers.get("location")  # httpx2 builds next_request for an empty one too.
                        or response.next_request is None
                    ):
                        break
                    destination = response.next_request.url
                    if not same_origin(destination, response.url):
                        raise RedirectOriginError("Redirects must retain the request origin.")
                    url = str(destination)
        except (httpx2.TransportError, httpx2.DecodingError, RequestNotSentError, ResponseTooLargeError) as failure:
            if error is None or (refused := error(HttpRefusal(failure=failure))) is failure:
                raise
            raise refused from None if isinstance(failure, RequestNotBuiltError) else failure
        return response

    @overload
    def request_model[T: BaseModel](
        self, method: str, url: str, *, error: Callable[[HttpRefusal], Exception], model: type[T],
        json: Any = None, headers: Mapping[str, str] | None = None, allow_private: bool = False,
        max_bytes: int = JSON_MAX_BYTES, timeout: int = HTTP_TIMEOUT_SECONDS,
    ) -> T: ...

    @overload
    def request_model(
        self, method: str, url: str, *, error: Callable[[HttpRefusal], Exception], model: None = None,
        json: Any = None, headers: Mapping[str, str] | None = None, allow_private: bool = False,
        max_bytes: int = JSON_MAX_BYTES, timeout: int = HTTP_TIMEOUT_SECONDS,
    ) -> Any: ...

    def request_model[T: BaseModel](
        self, method: str, url: str, *, error: Callable[[HttpRefusal], Exception], model: type[T] | None = None,
        json: Any = None, headers: Mapping[str, str] | None = None, allow_private: bool = False,
        max_bytes: int = JSON_MAX_BYTES, timeout: int = HTTP_TIMEOUT_SECONDS,
    ) -> T | Any:
        """Send one JSON request and return its answer validated into ``model``, or its parsed JSON without one.

        ``json`` is the body; ``Accept: application/json`` is sent unless
        ``headers`` names another. Every :class:`HttpRefusal` (a transport failure,
        a non-success status whatever its body, a success over ``max_bytes``, one
        that cannot be decoded or does not validate, a 204 or any success with no
        JSON body included: send a request that may answer without one through
        :meth:`request`) raises what ``error`` returns for it: the caller's
        ``IntegrationError`` (:meth:`HttpRefusal.as_error`), or a domain signal it
        owns (a ``FileNotFoundError`` for a 404). The URL gate's and address
        policy's ``ValidationError`` propagate.
        """

        # Merged unencoded: ``request`` encodes the values, so one that cannot be is that request's refusal.
        sent = dict(headers or {})
        if not any(name.lower() == "accept" for name in sent):
            sent["Accept"] = "application/json"
        response = self.request(
            method, url, headers=sent, json=json, allow_private=allow_private, max_bytes=max_bytes, timeout=timeout,
            error=error,
        )
        if not response.is_success:
            raise error(HttpRefusal.of(response))
        try:
            return response.json() if model is None else model.model_validate_json(response.content)
        except ValueError as failure:  # a JSON decode error, or pydantic's ValidationError
            raise error(HttpRefusal(failure=failure)) from failure


def _read_capped(
    response: httpx2.Response,
    *,
    max_bytes: int,
    state: OutboundBudgetState | None = None,
) -> bytes | None:
    """Read decoded bytes within the cap and optional operation budget; refuse overflow."""

    has_body = (
        response.request.method != "HEAD"
        and response.status_code not in {204, 304}
        and not response.is_informational
    )
    declared_length = response.headers.get("content-length") if has_body else None
    if declared_length is not None:
        try:
            if int(declared_length) > max_bytes:
                return None
        except ValueError:
            pass
    chunks: list[bytes] = []
    response_bytes = 0
    for chunk in response.iter_bytes(chunk_size=min(_DOWNLOAD_CHUNK_BYTES, max_bytes + 1)):
        if state is not None:
            if state.remaining_seconds() <= 0:
                return None
            state.bytes += len(chunk)
        response_bytes += len(chunk)
        if response_bytes > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


class HttpClientMixin:
    """Gives an integration backend the shared SSRF-pinned client as ``self.http``.

    Compose it into a backend that makes outbound calls so it calls
    ``self.http.get(url, headers=…)`` rather than opening its own connection.
    HTTP stays opt-in this way — an implementation that does no I/O carries no client.
    """

    @cached_property
    def http(self) -> HttpClient:
        """Return this backend's shared outbound HTTP client."""

        return HttpClient()


def _request_headers(headers: Mapping[str, str] | None, *, capped: bool) -> httpx2.Headers:
    """Encode the caller's headers, keep the URL's Host and request identity encoding for capped response reads.

    The one place a header value is encoded: one that cannot be is :class:`RequestNotBuiltError`, raised apart
    from the encoder's error, which holds the value.
    """

    try:
        result = httpx2.Headers(headers)
    except UnicodeEncodeError:
        pass
    else:
        result.pop("Host", None)
        if capped:
            result["Accept-Encoding"] = "identity"
        return result
    raise RequestNotBuiltError()

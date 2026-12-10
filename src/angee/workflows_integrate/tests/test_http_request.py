"""HTTP request: placeholders, connection and host rules, secrets, parsing, limits and retry by method."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from django.apps import apps
from rebac import system_context

from angee.base.models.identity import public_id_of
from angee.integrate.credentials import CredentialKind
from angee.integrate.testing.http import mock_transport
from angee.integrate.xml import parse_untrusted_xml
from angee.workflows.states import RunStatus
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows_integrate.http_steps import HttpRequest, HttpRequestConfig
from angee.workflows_integrate.xml_reader import xml_to_json

StepRun = apps.get_model("workflows", "StepRun")
Credential = apps.get_model("integrate", "Credential")
HttpApiConnection = apps.get_model("integrate", "HttpApiConnection")
Vendor = apps.get_model("integrate", "Vendor")

pytestmark = pytest.mark.django_db(transaction=True)

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Blog</title>
<item><title>One</title><link>https://example.com/1</link></item>
<item><title>Two</title><link>https://example.com/2</link></item>
</channel></rss>"""


def request_node(config: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
    names = [name for name in inputs if name != "context"]
    return {
        "nodes": {"call": {
            "step": "http_request", "config": {"inputs": names, **config},
            "input": {name: {"from": "input", "path": [name]} for name in inputs},
        }},
        "results": [{"from": "call"}],
    }


def send(actor: Any, config: dict[str, Any], inputs: dict[str, Any], handler: Any, key: str = "test-http") -> Any:
    workflow = load_workflow(request_node(config, inputs), key=key, actor=actor, subject_model="")
    with mock_transport(handler) as requests:
        run = run_until(start_run(workflow, actor=actor, input=inputs))
    return StepRun.system_queryset().get(run=run, node_key="call"), run, requests


def answer(status: int = 200, content: bytes = b"{}", kind: str = "application/json", **headers: str) -> Any:
    return lambda request: httpx2.Response(status, content=content, headers={"content-type": kind, **headers})


def test_defaults() -> None:
    config = HttpRequestConfig(url="https://example.com")
    assert (config.method, config.connection, config.response_format) == ("GET", None, "auto")
    assert (config.timeout, config.max_bytes) == (30, 1_000_000)


def test_body_only_for_post_put_patch() -> None:
    with pytest.raises(ValueError, match="A GET request cannot have a body."):
        HttpRequestConfig(url="https://x", body_type="json", body="{}")
    assert HttpRequestConfig(url="https://x", method="POST", body_type="json", body='{"a": "{input[a]}"}')


@pytest.mark.parametrize("name", ["authorization", "X-API-Key", "x-goog-api-key"])
def test_auth_and_api_key_header_rows_are_refused(name: str) -> None:
    with pytest.raises(ValueError, match="Set auth and API keys on the connection, not as a header."):
        HttpRequestConfig(url="https://x", headers=[{"name": name, "value": "x"}])


@pytest.mark.parametrize("url", ["https://{input[host]}/x", "{input[url]}", "http://example.com/x"])
def test_without_a_connection_the_https_host_is_literal(url: str) -> None:
    with pytest.raises(ValueError, match="Without a connection"):
        HttpRequestConfig(url=url)
    assert HttpRequestConfig(url="https://example.com/{input[id]}?q={input[q]}")


def test_a_placeholder_is_encoded_and_cannot_add_a_segment_query_or_fragment(execution: Any) -> None:
    actor, _sent = execution
    row, run, requests = send(
        actor, {"url": "https://example.com/items/{input[id]}"}, {"id": "../admin?purge=1#"}, answer(),
    )
    assert run.status == RunStatus.SUCCEEDED, row.output
    assert str(requests[0].url) == "https://example.com/items/..%2Fadmin%3Fpurge%3D1%23"


def test_a_dot_segment_is_refused_before_sending(execution: Any) -> None:
    actor, _sent = execution
    row, run, requests = send(actor, {"url": "https://example.com/items/{input[id]}"}, {"id": ".."}, answer())
    assert run.status == RunStatus.FAILED and requests == []
    assert ". or .. segments" in row.output["error"]


def test_query_rows_go_before_the_fragment(execution: Any) -> None:
    actor, _sent = execution
    row, run, requests = send(
        actor, {"url": "https://example.com/x?a=1#top", "query": [{"name": "b", "value": "{input[b]}"}]},
        {"b": "two words"}, answer(),
    )
    assert run.status == RunStatus.SUCCEEDED, row.output
    assert str(requests[0].url) == "https://example.com/x?a=1&b=two+words#top"


def test_a_304_is_a_refusal_not_a_redirect(execution: Any) -> None:
    actor, _sent = execution
    row, run, _requests = send(actor, {"url": "https://example.com/x"}, {}, answer(304))
    assert run.status == RunStatus.FAILED
    assert "HTTP 304" in row.output["error"] and "redirect" not in row.output["error"]


def test_url_path_from_input_rss_body_and_context_echo(execution: Any) -> None:
    actor, _sent = execution
    source = {"name": "Blog", "items_path": "channel.item"}
    row, run, requests = send(
        actor, {"url": "https://example.com/{input[path]}", "query": [{"name": "q", "value": "{input[url]}"}]},
        {"path": "feed.xml", "url": "https://example.com/feed.xml", "context": source},
        answer(content=RSS, kind="application/rss+xml"),
    )
    assert run.status == RunStatus.SUCCEEDED
    assert str(requests[0].url) == "https://example.com/feed.xml?q=https%3A%2F%2Fexample.com%2Ffeed.xml"
    assert requests[0].extensions["allow_private"] is False
    assert row.output["context"] == source
    assert [item["title"] for item in row.output["body"]["channel"]["item"]] == ["One", "Two"]


def test_xml_to_json_keeps_attributes_text_and_local_names() -> None:
    root = parse_untrusted_xml(
        b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><link href="a"/><link href="b"/>'
        b'<title type="text">T</title></entry></feed>'
    )
    assert xml_to_json(root) == {
        "entry": {"link": [{"@href": "a"}, {"@href": "b"}], "title": {"@type": "text", "#text": "T"}},
    }


def test_a_dtd_fails_the_step(execution: Any) -> None:
    actor, _sent = execution
    evil = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "a">]><r>&a;</r>'
    row, run, _requests = send(actor, {"url": "https://example.com/x"}, {}, answer(content=evil, kind="text/xml"))
    assert run.status == RunStatus.FAILED
    assert "The response declares a DTD, which is not read." in row.output["error"]


def test_a_body_not_matching_the_output_schema_fails(execution: Any) -> None:
    actor, _sent = execution
    schema = {"type": "object", "properties": {"hits": {"type": "array"}}, "required": ["hits"]}
    row, run, _requests = send(actor, {"url": "https://example.com/x", "output": schema}, {}, answer())
    assert run.status == RunStatus.FAILED
    assert "The response does not match the output schema." in row.output["error"]


def test_too_large_fails_with_the_cap(execution: Any) -> None:
    actor, _sent = execution
    row, run, _requests = send(
        actor, {"url": "https://example.com/x", "max_bytes": 1_000_000}, {},
        answer(content=b'"' + b"a" * 1_500_000 + b'"'),
    )
    assert run.status == RunStatus.FAILED
    assert "over 1 MB" in row.output["error"]


def test_a_redirect_is_not_followed(execution: Any) -> None:
    actor, _sent = execution
    row, run, requests = send(
        actor, {"url": "https://example.com/x"}, {}, answer(302, location="https://elsewhere.example.net/"),
    )
    assert run.status == RunStatus.FAILED and len(requests) == 1
    assert "redirect to elsewhere.example.net" in row.output["error"]


def test_a_private_address_without_a_connection_is_never_sent(execution: Any) -> None:
    actor, _sent = execution
    document = request_node({"url": "https://127.0.0.1/x"}, {})
    workflow = load_workflow(document, key="test-private", actor=actor, subject_model="")
    run = run_until(start_run(workflow, actor=actor, input={}))
    assert run.status == RunStatus.FAILED


def connection(actor: Any, *, hosts: list[str] | None = None, **fields: Any) -> Any:
    with system_context(reason="test HTTP API connection"):
        Vendor.objects.get_or_create(slug="http_api", defaults={"display_name": "HTTP API"})
        credential = Credential.objects.create_local_credential(
            actor, kind=CredentialKind.STATIC_TOKEN, name="API key", material={"api_key": "tok"},
        )
        return HttpApiConnection.objects.create_capability(
            owner=actor, credential=credential, display_name="Example API",
            base_url="https://api.example.com/v1", allowed_hosts=hosts or [], **fields,
        )


def test_a_connection_joins_paths_and_adds_auth_last(execution: Any) -> None:
    actor, _sent = execution
    api = public_id_of(connection(actor))
    row, run, requests = send(
        actor, {"url": "/search", "connection": api, "headers": [{"name": "Accept", "value": "application/json"}]},
        {}, answer(content=json.dumps({"hits": []}).encode()),
    )
    assert run.status == RunStatus.SUCCEEDED, row.output
    assert str(requests[0].url) == "https://api.example.com/v1/search"
    assert requests[0].headers["authorization"] == "Bearer tok"
    assert requests[0].extensions["allow_private"] is False
    assert row.output["body"] == {"hits": []}


@pytest.mark.parametrize(("fields", "header", "query"), [
    ({"api_key_header": "X-API-Key"}, ("x-api-key", "tok"), ""),
    ({"api_key_query": "api_key"}, None, "api_key=tok"),
])
def test_a_connection_sends_its_key_where_it_names(
    execution: Any, fields: dict[str, str], header: Any, query: str,
) -> None:
    actor, _sent = execution
    api = public_id_of(connection(actor, **fields))
    row, run, requests = send(actor, {"url": "/search", "connection": api}, {}, answer(), key=f"test-key-{query}")
    assert run.status == RunStatus.SUCCEEDED, row.output
    assert "authorization" not in requests[0].headers
    assert requests[0].url.query.decode() == query
    if header:
        assert requests[0].headers[header[0]] == header[1]


def test_a_query_row_cannot_name_the_connection_key(execution: Any) -> None:
    actor, _sent = execution
    api = public_id_of(connection(actor, api_key_query="api_key"))
    row, run, requests = send(
        actor, {"url": "/x", "connection": api, "query": [{"name": "api_key", "value": "mine"}]}, {}, answer(),
    )
    assert run.status == RunStatus.FAILED and requests == []
    assert "API key on the connection" in row.output["error"]


def test_a_host_the_connection_does_not_allow_fails_before_sending(execution: Any) -> None:
    actor, _sent = execution
    api = public_id_of(connection(actor))
    row, run, requests = send(actor, {"url": "https://other.example.net/x", "connection": api}, {}, answer())
    assert run.status == RunStatus.FAILED and requests == []
    assert "other.example.net is not allowed" in row.output["error"]


def test_a_private_address_with_a_connection_is_never_sent(execution: Any) -> None:
    actor, _sent = execution
    with system_context(reason="test"):
        api = connection(actor)
        api.base_url = "https://127.0.0.1"
        api.save()
    workflow = load_workflow(
        request_node({"url": "/x", "connection": public_id_of(api)}, {}), key="test-private-conn", actor=actor,
        subject_model="",
    )
    run = run_until(start_run(workflow, actor=actor, input={}))
    assert run.status == RunStatus.FAILED


@pytest.mark.parametrize(("method", "acknowledge"), [("GET", False), ("POST", True)])
def test_retry_by_method(execution: Any, method: str, acknowledge: bool) -> None:
    actor, _sent = execution
    row, run, requests = send(
        actor, {"url": "https://example.com/x", "method": method}, {}, answer(503), key=f"test-retry-{method}",
    )
    assert run.policy_version.definition.effect_idempotent("call") is not acknowledge
    assert len(requests) == 1
    assert row.requires_duplicate_acknowledgement is acknowledge
    # GET waits for its automatic retry; POST fails and a manual retry asks to accept a possible duplicate.
    assert (run.status == RunStatus.FAILED) is acknowledge


def test_a_post_that_was_never_sent_retries_without_a_duplicate_acknowledgement(execution: Any) -> None:
    actor, _sent = execution

    def unreachable(request: Any) -> Any:
        raise httpx2.ConnectError("refused", request=request)

    row, run, _requests = send(actor, {"url": "https://example.com/x", "method": "POST"}, {}, unreachable)
    assert run.status != RunStatus.FAILED
    assert row.requires_duplicate_acknowledgement is False



def test_a_request_row_is_named_by_its_context_and_unnamed_otherwise() -> None:
    """A map's request rows read by the source they fetch; without a name the node's numbered label stays."""
    named = {"url": "https://x.test", "context": {"name": " Lobsters "}}
    assert HttpRequest.row_label(named, subject_model=None) == "Lobsters"
    assert HttpRequest.row_label({"context": {"title": "Feed"}}, subject_model=None) == "Feed"
    assert HttpRequest.row_label({"url": "https://x.test", "context": {"name": 3}}, subject_model=None) == ""
    assert HttpRequest.row_label(None, subject_model=None) == ""

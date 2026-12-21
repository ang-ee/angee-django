"""Where a catalogued Ollama model runs, from the documented ``/api/tags`` remote fields."""

from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from django.apps import apps
from openai import DefaultHttpxClient
from rebac import system_context

from angee.agents.testing.providers import make_provider
from angee.agents_integrate_ollama.backend import OllamaInferenceBackend

InferenceModel = apps.get_model("agents", "InferenceModel")

CLOUD_HOST = "https://ollama.com:443"
# ``ModelSummary`` rows shaped as a local server's ``GET /api/tags`` documents them:
# a model it runs itself, and a pulled cloud model it forwards to its upstream host.
LOCAL = {
    "name": "llama3.2:latest",
    "model": "llama3.2:latest",
    "modified_at": "2026-11-02T10:12:41.205532+01:00",
    "size": 2019393189,
    "digest": "0" * 64,
    "details": {"format": "gguf", "family": "llama", "families": ["llama"], "parameter_size": "3.2B"},
}
CLOUD = {
    "name": "gpt-oss:120b-cloud",
    "model": "gpt-oss:120b-cloud",
    "remote_model": "gpt-oss:120b",
    "remote_host": CLOUD_HOST,
    "modified_at": "2026-11-20T08:40:03.104112+01:00",
    "size": 384,
    "digest": "1" * 64,
    "details": {"format": "", "family": "", "families": None, "parameter_size": ""},
}
# The compatible listing also offers ``qwen3:8b``, which the tags read leaves out.
LISTED = ("llama3.2:latest", "gpt-oss:120b-cloud", "qwen3:8b")


def _serve(monkeypatch: Any, status: int, tags: Any) -> list[httpx2.Request]:
    """Answer every SDK client the backend opens from a fake Ollama whose tags read returns ``tags``."""

    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if request.url.path == "/api/tags":
            return httpx2.Response(status, json=tags)
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={
                "object": "list",
                "data": [{"id": name, "object": "model", "created": 0, "owned_by": "library"} for name in LISTED],
            })
        assert request.url.path == "/api/show"
        return httpx2.Response(200, json={"capabilities": ["completion"]})

    def client(**kwargs: Any) -> DefaultHttpxClient:
        return DefaultHttpxClient(**kwargs, transport=httpx2.MockTransport(handle))

    monkeypatch.setattr("openai.DefaultHttpxClient", client)
    return requests


def test_ollama_records_each_documented_placement_on_both_handles(monkeypatch: Any) -> None:
    requests = _serve(monkeypatch, 200, {"models": [LOCAL, CLOUD]})
    backend = OllamaInferenceBackend(SimpleNamespace(credential=None, base_url="", config={}))

    specs = backend.list_models()

    assert {spec.handle: spec.config["remote_host"] for spec in specs if "remote_host" in spec.config} == {
        "llama3.2:latest": "",
        "ollama/llama3.2:latest": "",
        "gpt-oss:120b-cloud": CLOUD_HOST,
        "ollama/gpt-oss:120b-cloud": CLOUD_HOST,
    }
    assert [spec.handle for spec in specs if "remote_host" not in spec.config] == ["qwen3:8b", "ollama/qwen3:8b"]
    assert [str(request.url) for request in requests[:2]] == [
        "http://localhost:11434/api/tags",
        "http://localhost:11434/v1/models",
    ]
    assert len(requests) == 2 + len(LISTED)


@pytest.mark.parametrize(
    ("status", "tags"),
    [
        (503, {"error": "unavailable"}),
        (200, {"models": None}),
        (200, {"models": [{**CLOUD, "remote_host": ""}]}),
        (200, {"models": [{**CLOUD, "remote_host": None}]}),
        (200, {"models": [{**LOCAL, "remote_model": 7}]}),
    ],
    ids=["read-failed", "no-models", "remote-without-host", "null-host", "malformed-remote-model"],
)
def test_ollama_leaves_placement_unknown_without_a_documented_answer(monkeypatch: Any, status: int, tags: Any) -> None:
    _serve(monkeypatch, status, tags)
    backend = OllamaInferenceBackend(SimpleNamespace(credential=None, base_url="", config={}))

    specs = backend.list_models()

    assert len(specs) == 2 * len(LISTED)
    assert not any("remote_host" in spec.config for spec in specs)


def test_refresh_exposes_where_each_model_runs_and_never_keeps_a_stale_answer(db: None, monkeypatch: Any) -> None:
    provider = make_provider("ollama-placement", backend_class="ollama", credential=None)

    def placement() -> dict[str, tuple[bool | None, str | None]]:
        with system_context(reason="test.ollama.placement"):
            rows = InferenceModel.objects.filter(provider=provider)
            return {row.name: (row.runs_locally, row.remote_host) for row in rows}

    _serve(monkeypatch, 200, {"models": [LOCAL, CLOUD]})
    assert provider.refresh_models() == 2 * len(LISTED)
    assert placement() == {
        "llama3.2:latest": (True, None),
        "ollama/llama3.2:latest": (True, None),
        "gpt-oss:120b-cloud": (False, CLOUD_HOST),
        "ollama/gpt-oss:120b-cloud": (False, CLOUD_HOST),
        "qwen3:8b": (None, None),
        "ollama/qwen3:8b": (None, None),
    }

    _serve(monkeypatch, 503, {"error": "unavailable"})
    assert provider.refresh_models() == 2 * len(LISTED)
    assert set(placement().values()) == {(None, None)}

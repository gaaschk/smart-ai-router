"""The reply's usage block says what the call is estimated to have cost."""

import dataclasses
import json
import warnings

import httpx
from fastapi.testclient import TestClient

from smart_ai_router.api.app import create_app
from smart_ai_router.facade import CapabilityRouter
from smart_ai_router.store.sqlite_store import SqliteStore
from tests.test_proxy_failover import _Stream, _chat, _spec

_USAGE = {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}
_REPLY = {
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }
    ],
    "usage": _USAGE,
}
_SSE = (
    b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
    b"data: " + json.dumps({"choices": [], "usage": _USAGE}).encode() + b"\n\n"
    b"data: [DONE]\n\n"
)


class _Split(_Stream):
    """The reply arrives in small pieces that cut lines in two."""

    async def aiter_raw(self):
        for i in range(0, len(self._body), 7):
            yield self._body[i : i + 7]


def _client(monkeypatch, **price) -> TestClient:
    monkeypatch.delenv("SMART_ROUTER_API_KEYS", raising=False)
    monkeypatch.delenv("SMART_ROUTER_MODEL_DENYLIST", raising=False)
    for name in ("MODEL", "FALLBACK", "REFINE_MODEL"):
        monkeypatch.setenv(f"SMART_ROUTER_CLASSIFIER_{name}", "")

    async def fake_post(self, url, **kw):
        body = json.loads(json.dumps(_REPLY))
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(
        httpx.AsyncClient, "stream", lambda self, m, url, **kw: _Split(200, _SSE)
    )
    store = SqliteStore(":memory:")
    store.upsert_model(
        dataclasses.replace(_spec("openrouter/dear-coder", cost=5), **price)
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return TestClient(create_app(CapabilityRouter(store=store)))


def _streamed_usage(text):
    lines = [x[6:] for x in text.splitlines() if x.startswith("data: {")]
    return [o["usage"] for o in map(json.loads, lines) if o.get("usage")]


def test_priced_model_reports_cost(monkeypatch):
    c = _client(monkeypatch, cost_input=2.0, cost_output=10.0)
    plain = _chat(c, stream=False).json()["usage"]
    streamed = _chat(c, stream=True).text
    assert plain["cost_usd"] > 0
    assert _streamed_usage(streamed) == [plain]
    assert '"content":"ok"' in streamed and streamed.rstrip().endswith("[DONE]")


def test_unknown_price_says_nothing(monkeypatch):
    c = _client(monkeypatch, cost_input=0.0, cost_output=0.0)
    assert _chat(c, stream=False).json()["usage"] == _USAGE
    assert _streamed_usage(_chat(c, stream=True).text) == [_USAGE]

"""Regression coverage for the narrowly scoped n8n quote credential."""
from email.message import Message
from types import SimpleNamespace

import pytest
import live_api

KEY = "x" * 64


def handler(path, values=(), *, method="GET", old_auth=False):
    headers = Message()
    for value in values:
        headers["X-N8N-Quote-Token"] = value
    responses, calls = [], []
    h = SimpleNamespace(
        path=path, command=method, headers=headers,
        _authorized=lambda: old_auth, _owner_authorized=lambda: old_auth,
        rate_limiter=SimpleNamespace(allow=lambda: True),
        service=SimpleNamespace(fetch=lambda *a, **kw: calls.append((a, kw)) or {"ok": True}),
        _send=lambda status, body: responses.append((status, body)),
    )
    h._n8n_quote_authorized = lambda path: live_api.LiveRequestHandler._n8n_quote_authorized(h, path)
    return h, responses, calls


@pytest.mark.parametrize("values,configured,expected", [
    ([KEY], KEY, 200),
    (["bad"], KEY, 401),
    ([""], KEY, 401),
    ([KEY, KEY], KEY, 401),
    ([KEY], "", 401),
    (["short"], "short", 401),
    ([], KEY, 401),
])
def test_quote_gate(monkeypatch, values, configured, expected):
    monkeypatch.setenv("N8N_QUOTE_READ_TOKEN", configured)
    monkeypatch.setattr(live_api, "market_live_window", lambda market: True)
    h, responses, calls = handler("/api/live?symbol=NVDA&market=US&options=1", values)
    live_api.LiveRequestHandler.do_GET(h)
    assert responses[0][0] == expected
    assert len(calls) == (expected == 200)
    if calls:
        assert calls[0][1]["include_options"] is False


@pytest.mark.parametrize("path", ["/health", "/api/capital-flow-daily", "/api/trading/status", "/api/trading/preview", "/api/push/config", "/api/large-buy-alerts", "/api/other"])
def test_dedicated_header_cannot_access_other_get_paths(monkeypatch, path):
    monkeypatch.setenv("N8N_QUOTE_READ_TOKEN", KEY)
    h, responses, calls = handler(path, [KEY], old_auth=True)
    live_api.LiveRequestHandler.do_GET(h)
    assert responses[0][0] == 403
    assert not calls


@pytest.mark.parametrize("path", ["/api/live", "/api/agent/stock-analysis", "/api/internal/market-data", "/api/trading/submit"])
def test_dedicated_header_cannot_post(monkeypatch, path):
    monkeypatch.setenv("N8N_QUOTE_READ_TOKEN", KEY)
    h, responses, calls = handler(path, [KEY], method="POST", old_auth=True)
    live_api.LiveRequestHandler.do_POST(h)
    assert responses[0][0] == 403
    assert not calls


def test_existing_quote_auth_unchanged(monkeypatch):
    monkeypatch.setattr(live_api, "market_live_window", lambda market: True)
    h, responses, calls = handler("/api/live?symbol=NVDA&market=US&options=1", old_auth=True)
    live_api.LiveRequestHandler.do_GET(h)
    assert responses[0][0] == 200
    assert calls[0][1]["include_options"] is True

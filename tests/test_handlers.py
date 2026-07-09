# tests/test_handlers.py
"""Handler tests against a mocked upstream provider."""

import json

import pytest
from aiohttp import web

from proxy import handlers, providers
from proxy.app import make_app


@pytest.fixture
async def upstream(aiohttp_server):
    """Fake OpenAI-compatible upstream."""
    calls = {"count": 0}

    async def chat(request):
        calls["count"] += 1
        payload = await request.json()
        if request.app["fail"]:
            return web.json_response({"error": {"message": "boom"}}, status=500)
        if payload.get("stream"):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            for word in ("hel", "lo"):
                chunk = {"id": "c1", "object": "chat.completion.chunk",
                         "choices": [{"index": 0, "delta": {"content": word}, "finish_reason": None}]}
                await resp.write(("data: %s\n\n" % json.dumps(chunk)).encode())
            await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
            return resp
        return web.json_response({
            "id": "c1", "object": "chat.completion", "model": payload["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2},
        })

    app = web.Application()
    app["fail"] = False
    app.router.add_post("/chat", chat)
    server = await aiohttp_server(app)
    server.app["calls"] = calls
    return server


@pytest.fixture
async def client(aiohttp_client, upstream, monkeypatch):
    url = "http://%s:%d/chat" % (upstream.host, upstream.port)
    # Route both openai and groq at the fake upstream; give them keys
    monkeypatch.setitem(providers._PROVIDER_URLS, "openai", url)
    monkeypatch.setitem(providers._PROVIDER_URLS, "groq", url)
    monkeypatch.setitem(providers._PROVIDER_KEYS, "openai", "k")
    monkeypatch.setitem(providers._PROVIDER_KEYS, "groq", "k")
    monkeypatch.setitem(providers._PROVIDER_KEYS, "xai", "")
    monkeypatch.setitem(providers._PROVIDER_KEYS, "anthropic", "")
    monkeypatch.setitem(providers._PROVIDER_KEYS, "venice", "")
    monkeypatch.setattr(handlers, "PROXY_TOKEN", "")  # auth off by default
    return await aiohttp_client(await make_app())


async def test_health(client):
    resp = await client.get("/health")
    assert resp.status == 200
    body = await resp.json()
    assert body["status"] == "ok"
    assert body["providers"]["ollama"] is True  # keyless provider always available


async def test_models_lists_available_providers(client):
    body = await (await client.get("/v1/models")).json()
    ids = [m["id"] for m in body["data"]]
    assert "gpt-5.6-sol" in ids
    assert "claude-opus" not in ids  # anthropic key unset


async def test_chat_completion_basic(client):
    resp = await client.post("/v1/chat/completions", json={
        "model": "gpt-5.6-luna",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert resp.status == 200
    assert resp.headers["X-Privacy-Mode"]
    body = await resp.json()
    assert body["choices"][0]["message"]["content"] == "hello"


async def test_chat_streaming(client):
    resp = await client.post("/v1/chat/completions", json={
        "model": "gpt-5.6-luna", "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert resp.status == 200
    assert resp.headers["Content-Type"].startswith("text/event-stream")
    text = (await resp.read()).decode()
    assert '"content": "hel"' in text
    assert "data: [DONE]" in text


async def test_failover_to_equivalent(client, upstream):
    # grok-4.5 → xai (no key) → fails over; equivalents include gpt-5.6-terra (openai)
    resp = await client.post("/v1/chat/completions", json={
        "model": "grok-4.5",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert resp.status == 200
    assert resp.headers["X-Failover-From"] == "grok-4.5"


async def test_explicit_provider_pins_no_failover(client, upstream):
    upstream.app["fail"] = True
    resp = await client.post("/v1/chat/completions", json={
        "model": "gpt-5.6-luna",
        "messages": [{"role": "user", "content": "hi"}],
    }, headers={"X-Provider": "openai"})
    assert resp.status == 502
    assert upstream.app["calls"]["count"] == 1  # single attempt, no cascade


async def test_validation_error(client):
    resp = await client.post("/v1/chat/completions", json={"messages": []})
    assert resp.status == 400


async def test_auth_required(client, monkeypatch):
    monkeypatch.setattr(handlers, "PROXY_TOKEN", "secret")
    resp = await client.post("/v1/chat/completions", json={
        "model": "gpt-5.6-luna", "messages": [{"role": "user", "content": "hi"}]})
    assert resp.status == 401
    resp = await client.post("/v1/chat/completions", json={
        "model": "gpt-5.6-luna", "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": "Bearer secret"})
    assert resp.status == 200
    # health stays open
    assert (await client.get("/health")).status == 200


async def test_config_hot_update(client):
    resp = await client.post("/config", json={"privacy_mode": "maximum"})
    assert resp.status == 200
    body = await (await client.get("/config")).json()
    assert body["privacy_mode"] == "maximum"
    assert body["disk_log"] is False
    # restore
    await client.post("/config", json={"privacy_mode": "private"})


async def test_ephemeral_header_skips_logging(client):
    from proxy.logging_ring import _log_ring
    _log_ring.clear()
    resp = await client.post("/v1/chat/completions", json={
        "model": "gpt-5.6-luna", "messages": [{"role": "user", "content": "hi"}]},
        headers={"X-Ephemeral": "true"})
    assert resp.status == 200
    assert len(_log_ring) == 0

# proxy/handlers.py
"""Route handlers, auth middleware, rate limiting, input validation."""

from __future__ import annotations

import collections
import hmac
import json
import logging
import time
from typing import Any, Optional

from aiohttp import web

from .config import (DISK_LOG, EPHEMERAL_MODE, LOG_LEVEL, PRIVACY_MODE,
                     PRIVACY_SCRUB, PREFER_VENICE, RING_TTL,
                     DEFAULT_TEMPERATURE, DEFAULT_TOP_P, PROXY_TOKEN,
                     RATE_LIMIT_RPM, _cfg, _default_disk_log,
                     _default_log_level, _default_ring_ttl, _default_scrub,
                     _is_max_privacy, _LOG_PATH, _MAX_PRIVACY_MODES,
                     _PRIVACY_GUARANTEES)
from .logging_ring import _log_entry, _log_ring
from .providers import (UpstreamError, _MODEL_ALIASES, _PROVIDER_KEYS,
                        _estimate_cost_usd, _forward, _forward_stream,
                        _resolve_provider, failover_candidates,
                        provider_available)
from .privacy import _clean_messages

logger = logging.getLogger(__name__)

# ── Rate limiting ─────────────────────────────────────────────────────────────

_rate_buckets: dict = {}


def _check_rate_limit(token: str) -> bool:
    """Return True if request is allowed, False if rate limited."""
    if RATE_LIMIT_RPM <= 0:
        return True
    now = time.monotonic()
    window = 60.0
    bucket = _rate_buckets.setdefault(token, collections.deque())
    while bucket and now - bucket[0] > window:
        bucket.popleft()
    if len(bucket) >= RATE_LIMIT_RPM:
        return False
    bucket.append(now)
    return True


# ── Input validation ──────────────────────────────────────────────────────────

def _validate_chat_payload(payload: Any) -> Optional[str]:
    """Return an error string if the payload is invalid, else None."""
    if not isinstance(payload, dict):
        return "payload must be a JSON object"
    messages = payload.get("messages")
    if not isinstance(messages, list) or len(messages) == 0:
        return "messages must be a non-empty array"
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            return "messages[%d] must be an object" % i
        if msg.get("role") not in ("system", "user", "assistant", "tool"):
            return "messages[%d].role must be system|user|assistant|tool" % i
        content = msg.get("content")
        if content is None:
            return "messages[%d].content is required" % i
        if not isinstance(content, (str, list)):
            return "messages[%d].content must be string or array" % i
    model = payload.get("model")
    if model is not None and not isinstance(model, str):
        return "model must be a string"
    temp = payload.get("temperature")
    if temp is not None and not isinstance(temp, (int, float)):
        return "temperature must be a number"
    if temp is not None and not (0.0 <= float(temp) <= 2.0):
        return "temperature must be between 0.0 and 2.0"
    max_tok = payload.get("max_tokens")
    if max_tok is not None and not isinstance(max_tok, int):
        return "max_tokens must be an integer"
    stream = payload.get("stream")
    if stream is not None and not isinstance(stream, bool):
        return "stream must be a boolean"
    return None


# ── Auth middleware ───────────────────────────────────────────────────────────

@web.middleware
async def _auth_middleware(request: web.Request, handler):
    if request.path in ("/health", "/v1/models", "/privacy"):
        return await handler(request)
    if PROXY_TOKEN:
        auth = request.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token, PROXY_TOKEN):
            return web.json_response(
                {"error": {"message": "Unauthorized", "type": "auth_error"}}, status=401)
        if not _check_rate_limit(token):
            return web.json_response(
                {"error": {"message": "Rate limit exceeded", "type": "rate_limit_error"}}, status=429)
    return await handler(request)


# ── Handlers ──────────────────────────────────────────────────────────────────

async def handle_health(request: web.Request) -> web.Response:
    providers_up = {p: provider_available(p) for p in _PROVIDER_KEYS}
    return web.json_response({
        "status":          "ok",
        "privacy_mode":    PRIVACY_MODE(),
        "log_level":       LOG_LEVEL(),
        "privacy_scrub":   PRIVACY_SCRUB(),
        "ephemeral_mode":  EPHEMERAL_MODE(),
        "disk_log":        DISK_LOG(),
        "ring_buffer_ttl": RING_TTL(),
        "prefer_venice":   PREFER_VENICE(),
        "providers":       providers_up,
    })


async def handle_privacy(request: web.Request) -> web.Response:
    """Report current privacy mode, guarantees, and what is/isn't stored."""
    mode = PRIVACY_MODE()
    guarantees = _PRIVACY_GUARANTEES.get(mode, {})
    return web.json_response({
        "privacy_mode": mode,
        "guarantees": guarantees,
        "current_settings": {
            "pii_scrub":        PRIVACY_SCRUB(),
            "disk_log":         DISK_LOG(),
            "ring_buffer_ttl":  RING_TTL(),
            "ephemeral_mode":   EPHEMERAL_MODE(),
            "log_level":        LOG_LEVEL(),
            "prefer_venice":    PREFER_VENICE(),
        },
        "available_modes": list(_PRIVACY_GUARANTEES.keys()),
        "philosophy": "You don't have to protect what you do not have.",
        "storage_policy": {
            "prompts_stored_on_disk":    DISK_LOG() and PRIVACY_MODE() == "anonymous",
            "responses_stored_on_disk":  DISK_LOG() and PRIVACY_MODE() == "anonymous",
            "metadata_in_ring_buffer":   LOG_LEVEL() != "none" and not EPHEMERAL_MODE(),
            "ring_buffer_ttl_seconds":   RING_TTL() if RING_TTL() > 0 else "unlimited",
            "ring_buffer_size_cap":      _log_ring.maxlen,
        },
    })


async def handle_config_get(request: web.Request) -> web.Response:
    return web.json_response({
        "privacy_mode":    _cfg["privacy_mode"],
        "log_level":       _cfg["log_level"],
        "privacy_scrub":   _cfg["privacy_scrub"],
        "ephemeral_mode":  _cfg["ephemeral_mode"],
        "disk_log":        _cfg["disk_log"],
        "ring_buffer_ttl": _cfg["ring_buffer_ttl"],
        "prefer_venice":   _cfg["prefer_venice"],
        "valid_privacy_modes": list(_PRIVACY_GUARANTEES.keys()),
        "valid_log_levels":    ["none", "minimal", "full"],
    })


async def handle_config_post(request: web.Request) -> web.Response:
    """Update runtime config — changes take effect immediately, no redeploy needed."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)

    updated = {}

    if "privacy_mode" in body:
        val = str(body["privacy_mode"]).lower()
        if val not in _PRIVACY_GUARANTEES:
            return web.json_response(
                {"error": "privacy_mode must be one of: %s" % ", ".join(_PRIVACY_GUARANTEES)}, status=400)
        _cfg["privacy_mode"] = val
        # Auto-adjust dependent settings when mode changes
        if "log_level" not in body:
            _cfg["log_level"] = _default_log_level(val)
        if "privacy_scrub" not in body:
            _cfg["privacy_scrub"] = _default_scrub(val)
        if "disk_log" not in body:
            _cfg["disk_log"] = _default_disk_log(val)
        if "ring_buffer_ttl" not in body:
            _cfg["ring_buffer_ttl"] = _default_ring_ttl(val)
        updated["privacy_mode"] = val

    if "log_level" in body:
        val = str(body["log_level"]).lower()
        if val not in ("none", "minimal", "full"):
            return web.json_response({"error": "log_level must be none|minimal|full"}, status=400)
        _cfg["log_level"] = val
        updated["log_level"] = val

    if "privacy_scrub" in body:
        _cfg["privacy_scrub"] = bool(body["privacy_scrub"])
        updated["privacy_scrub"] = _cfg["privacy_scrub"]

    if "ephemeral_mode" in body:
        _cfg["ephemeral_mode"] = bool(body["ephemeral_mode"])
        updated["ephemeral_mode"] = _cfg["ephemeral_mode"]

    if "disk_log" in body:
        # maximum/zero/tee/e2ee: silently ignore — disk_log is always False
        if not _is_max_privacy(_cfg["privacy_mode"]):
            _cfg["disk_log"] = bool(body["disk_log"])
            updated["disk_log"] = _cfg["disk_log"]

    if "ring_buffer_ttl" in body:
        val = int(body["ring_buffer_ttl"])
        _cfg["ring_buffer_ttl"] = max(0, val)
        updated["ring_buffer_ttl"] = _cfg["ring_buffer_ttl"]

    if "prefer_venice" in body:
        _cfg["prefer_venice"] = bool(body["prefer_venice"])
        updated["prefer_venice"] = _cfg["prefer_venice"]

    logger.info("[proxy] config updated: %s", updated)
    return web.json_response({"ok": True, "updated": updated, "current": dict(_cfg)})


async def handle_models(request: web.Request) -> web.Response:
    models = [
        {"id": alias, "object": "model", "owned_by": prov}
        for alias, (prov, _) in _MODEL_ALIASES.items()
        if provider_available(prov)
    ]
    return web.json_response({"object": "list", "data": models})


async def handle_chat_completions(request: web.Request) -> web.StreamResponse:
    t0 = time.monotonic()
    session = request.app["session"]

    # X-Ephemeral or X-Transient: true — skip all logging for this request
    ephemeral = (
        request.headers.get("X-Ephemeral", "").lower() == "true" or
        request.headers.get("X-Transient", "").lower() == "true"
    )

    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"error": {"message": "invalid JSON"}}, status=400)

    validation_err = _validate_chat_payload(payload)
    if validation_err:
        return web.json_response(
            {"error": {"message": validation_err, "type": "invalid_request_error"}}, status=400)

    model    = payload.get("model", "llama-3.1-8b-instant")
    explicit = request.headers.get("X-Provider", "")
    stream   = bool(payload.get("stream"))

    if DEFAULT_TEMPERATURE:
        payload.setdefault("temperature", float(DEFAULT_TEMPERATURE))
    if DEFAULT_TOP_P:
        payload.setdefault("top_p", float(DEFAULT_TOP_P))
    if request.headers.get("X-Temperature"):
        try:
            payload["temperature"] = float(request.headers["X-Temperature"])
        except ValueError:
            pass
    if request.headers.get("X-Top-P"):
        try:
            payload["top_p"] = float(request.headers["X-Top-P"])
        except ValueError:
            pass

    # PII scrub — forced on in maximum modes regardless of PRIVACY_SCRUB setting
    scrub = PRIVACY_SCRUB() or _is_max_privacy(PRIVACY_MODE())
    original_messages = payload.get("messages", [])
    payload["messages"] = _clean_messages(original_messages, scrub)

    # Build failover chain. An explicit X-Provider pins the request — no failover.
    candidates = [model] if explicit else failover_candidates(model)
    last_error: Optional[UpstreamError] = None
    for attempt_model in candidates:
        provider, upstream_model = _resolve_provider(attempt_model, explicit)
        if not provider_available(provider):
            last_error = UpstreamError(provider, "No API key configured for provider: %s" % provider, 503)
            continue
        failover_from = model if attempt_model != model else ""

        try:
            if stream:
                return await _respond_streaming(
                    request, session, provider, upstream_model, payload,
                    original_messages, t0, ephemeral, failover_from)
            return await _respond_non_streaming(
                session, provider, upstream_model, payload,
                original_messages, t0, ephemeral, failover_from)
        except UpstreamError as e:
            last_error = e
            logger.warning("[proxy] %s/%s failed (%d): %s — trying next equivalent",
                           provider, upstream_model, e.status, str(e)[:200])
            continue
        except Exception as e:  # network errors, timeouts
            last_error = UpstreamError(provider, str(e))
            logger.warning("[proxy] %s/%s failed: %s — trying next equivalent",
                           provider, upstream_model, str(e)[:200])
            continue

    # All candidates exhausted
    latency_ms = (time.monotonic() - t0) * 1000
    err_msg = str(last_error) if last_error else "no provider available"
    err_provider = last_error.provider if last_error else ""
    _log_entry(err_provider, model, original_messages, "",
               latency_ms, error=err_msg, ephemeral=ephemeral)
    status = last_error.status if last_error and last_error.status in (429, 503) else 502
    return web.json_response(
        {"error": {"message": err_msg, "provider": err_provider}}, status=status)


async def _respond_non_streaming(session, provider: str, upstream_model: str,
                                 payload: dict, original_messages: list,
                                 t0: float, ephemeral: bool,
                                 failover_from: str) -> web.Response:
    result = await _forward(provider, upstream_model, payload, session)
    response_text = result.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
    latency_ms = (time.monotonic() - t0) * 1000
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else None
    if usage and usage.get("prompt_tokens") is not None:
        input_tokens = usage.get("prompt_tokens", 0)
        output_tokens = usage.get("completion_tokens", 0)
    else:
        prompt_chars = sum(len(str(m.get("content", ""))) for m in original_messages)
        input_tokens = prompt_chars // 4
        output_tokens = len(response_text) // 4
    cost_usd = _estimate_cost_usd(provider, upstream_model, input_tokens, output_tokens)
    logger.info("[proxy] %s/%s → %d chars (%.0fms) $%.6f%s%s",
                provider, upstream_model, len(response_text), latency_ms, cost_usd,
                " [ephemeral]" if (ephemeral or EPHEMERAL_MODE()) else "",
                " [failover from %s]" % failover_from if failover_from else "")
    _log_entry(provider, upstream_model, original_messages, response_text,
               latency_ms, ephemeral=ephemeral, cost_usd=cost_usd, usage=usage,
               failover_from=failover_from)
    resp = web.json_response(result)
    resp.headers["X-Privacy-Mode"] = PRIVACY_MODE()
    if failover_from:
        resp.headers["X-Failover-From"] = failover_from
    return resp


async def _respond_streaming(request: web.Request, session, provider: str,
                             upstream_model: str, payload: dict,
                             original_messages: list, t0: float,
                             ephemeral: bool, failover_from: str) -> web.StreamResponse:
    """Stream SSE to the client. Raises UpstreamError only before headers are sent."""
    gen = _forward_stream(provider, upstream_model, payload, session)
    # Pull the first chunk before committing headers so we can still fail over.
    first_chunk = None
    async for chunk in gen:
        first_chunk = chunk
        break

    resp = web.StreamResponse(status=200, headers={
        "Content-Type":   "text/event-stream",
        "Cache-Control":  "no-cache",
        "X-Privacy-Mode": PRIVACY_MODE(),
        **({"X-Failover-From": failover_from} if failover_from else {}),
    })
    await resp.prepare(request)

    chars = 0
    try:
        if first_chunk is not None:
            await resp.write(first_chunk)
            chars += _count_stream_chars(first_chunk)
        async for chunk in gen:
            await resp.write(chunk)
            chars += _count_stream_chars(chunk)
    except Exception as e:
        logger.warning("[proxy] stream from %s/%s aborted: %s", provider, upstream_model, e)
    finally:
        latency_ms = (time.monotonic() - t0) * 1000
        prompt_chars = sum(len(str(m.get("content", ""))) for m in original_messages)
        cost_usd = _estimate_cost_usd(provider, upstream_model, prompt_chars // 4, chars // 4)
        logger.info("[proxy] %s/%s → ~%d chars streamed (%.0fms)%s",
                    provider, upstream_model, chars, latency_ms,
                    " [failover from %s]" % failover_from if failover_from else "")
        _log_entry(provider, upstream_model, original_messages, "x" * chars,
                   latency_ms, ephemeral=ephemeral, cost_usd=cost_usd,
                   failover_from=failover_from)
    await resp.write_eof()
    return resp


def _count_stream_chars(chunk: bytes) -> int:
    """Rough count of content characters inside SSE chunk(s) for logging."""
    total = 0
    for line in chunk.split(b"\n"):
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if not data or data == b"[DONE]":
            continue
        try:
            obj = json.loads(data)
            delta = obj.get("choices", [{}])[0].get("delta", {})
            total += len(delta.get("content") or "")
        except Exception:
            pass
    return total


async def handle_logs(request: web.Request) -> web.Response:
    """Return recent proxy log entries — respects current privacy mode."""
    n = min(int(request.query.get("n", "100")), 500)
    entries = list(_log_ring)[-n:]

    # Fall back to disk if ring is empty and disk log is enabled
    if not entries and DISK_LOG() and _LOG_PATH.exists():
        try:
            lines = _LOG_PATH.read_text(encoding="utf-8").splitlines()
            for line in lines[-n:]:
                try:
                    entries.append(json.loads(line))
                except Exception:
                    pass
        except Exception as e:
            return web.json_response({"error": str(e)}, status=500)

    mode = PRIVACY_MODE()
    sensitivity = "none" if mode in _MAX_PRIVACY_MODES else ("low" if mode == "private" else "medium")
    return web.json_response({
        "entries":       entries,
        "total_in_ring": len(_log_ring),
        "privacy_mode":  mode,
        "data_sensitivity": sensitivity,
        "note": "Entries contain metadata only — no prompt/response content." if mode != "anonymous" else "Entries may contain message previews.",
    })

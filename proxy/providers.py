# proxy/providers.py
"""Provider routing, model catalog, pricing, failover, upstream forwarding."""

from __future__ import annotations

import json
import os
from typing import AsyncIterator, Optional

import aiohttp

from .config import PREFER_VENICE, _is_max_privacy_or_private
from .privacy import _build_forward_headers

_PROVIDER_URLS = {
    "xai":       "https://api.x.ai/v1/chat/completions",
    "groq":      "https://api.groq.com/openai/v1/chat/completions",
    "anthropic": "https://api.anthropic.com/v1/messages",
    "openai":    "https://api.openai.com/v1/chat/completions",
    "venice":    "https://api.venice.ai/api/v1/chat/completions",
    "ollama":    os.getenv("OLLAMA_URL", "http://localhost:11434/v1/chat/completions"),
}

_PROVIDER_KEYS = {
    "xai":       os.getenv("XAI_API_KEY", ""),
    "groq":      os.getenv("GROQ_API_KEY", ""),
    "anthropic": os.getenv("ANTHROPIC_API_KEY", ""),
    "openai":    os.getenv("OPENAI_API_KEY", ""),
    "venice":    os.getenv("VENICE_API_KEY", ""),
    "ollama":    "",  # keyless
}

# Providers that don't require an API key
_KEYLESS_PROVIDERS = {"ollama"}


def provider_available(provider: str) -> bool:
    if provider in _KEYLESS_PROVIDERS:
        return provider in _PROVIDER_URLS
    return bool(_PROVIDER_KEYS.get(provider))


# Venice models — matched by exact name; must NOT overlap with Groq llama names
_VENICE_MODELS: frozenset = frozenset({
    "gemma-4-uncensored",
    "mistral-31-24b",
    "mistral-small-3-2-24b-instruct",
    "qwen-2-5-vl",
    "nous-hermes-3-nitro",
    "venice-uncensored",
    "lfm-40b",
    "llama-3-3-70b",   # Venice's own llama build (different from Groq's)
    "deepseek-v3.2",
    "deepseek-v4-flash",
    "deepseek-v4-pro",
})

# Venice equivalents — used when PREFER_VENICE=true in private/maximum modes
# Maps Groq/xAI model names to nearest Venice equivalent
_VENICE_PREFER_MAP: dict = {
    "llama-3.3-70b-versatile": "llama-3-3-70b",
    "llama-3.3-70b":           "llama-3-3-70b",
}

# alias → (provider, upstream_model)
_MODEL_ALIASES = {
    # xAI — current grok-4.x generation (legacy grok-3/4.1 names remapped for back-compat)
    "grok-4.5":                 ("xai",       "grok-4.5"),
    "grok-4.3":                 ("xai",       "grok-4.3"),
    "grok-4-1-fast":            ("xai",       "grok-4.3"),
    "grok-3-fast":              ("xai",       "grok-4.3"),
    "grok-3":                   ("xai",       "grok-4.3"),
    # Groq (mixtral-8x7b and gemma2-9b-it decommissioned upstream — remapped)
    "llama-3.3-70b":            ("groq",      "llama-3.3-70b-versatile"),
    "llama-3.1-8b":             ("groq",      "llama-3.1-8b-instant"),
    "llama-3.1-8b-instant":     ("groq",      "llama-3.1-8b-instant"),
    "llama-3.3-70b-versatile":  ("groq",      "llama-3.3-70b-versatile"),
    "gemma2-9b-it":             ("groq",      "llama-3.1-8b-instant"),
    "mixtral-8x7b":             ("groq",      "llama-3.3-70b-versatile"),
    "qwen3-32b":                ("groq",      "qwen/qwen3-32b"),
    "openai/gpt-oss-120b":      ("groq",      "openai/gpt-oss-120b"),
    "openai/gpt-oss-20b":       ("groq",      "openai/gpt-oss-20b"),
    # Anthropic — friendly aliases track the current generation
    "claude-opus":              ("anthropic", "claude-opus-4-8"),
    "claude-sonnet":            ("anthropic", "claude-sonnet-5"),
    "claude-haiku":             ("anthropic", "claude-haiku-4-5"),
    "claude-opus-4-8":          ("anthropic", "claude-opus-4-8"),
    "claude-sonnet-5":          ("anthropic", "claude-sonnet-5"),
    "claude-haiku-4-5":         ("anthropic", "claude-haiku-4-5"),
    "claude-opus-4-5":          ("anthropic", "claude-opus-4-5"),
    "claude-sonnet-4-5":        ("anthropic", "claude-sonnet-4-5"),
    "claude-3-haiku-20240307":  ("anthropic", "claude-haiku-4-5"),  # retired upstream
    # OpenAI — gpt-5.6 family; gpt-4o kept as passthrough
    "gpt-5.6":                  ("openai",    "gpt-5.6-sol"),
    "gpt-5.6-sol":              ("openai",    "gpt-5.6-sol"),
    "gpt-5.6-terra":            ("openai",    "gpt-5.6-terra"),
    "gpt-5.6-luna":             ("openai",    "gpt-5.6-luna"),
    "gpt-4o":                   ("openai",    "gpt-4o"),
    "gpt-4o-mini":              ("openai",    "gpt-4o-mini"),
    # Venice aliases
    "gemma-4-uncensored":                ("venice", "gemma-4-uncensored"),
    "mistral-31-24b":                    ("venice", "mistral-31-24b"),
    "mistral-small-3-2-24b-instruct":    ("venice", "mistral-small-3-2-24b-instruct"),
    "venice-uncensored":                 ("venice", "venice-uncensored"),
    "nous-hermes-3-nitro":               ("venice", "nous-hermes-3-nitro"),
    "lfm-40b":                           ("venice", "lfm-40b"),
    "llama-3-3-70b":                     ("venice", "llama-3-3-70b"),
    "deepseek-v3.2":                     ("venice", "deepseek-v3.2"),
    "deepseek-v4-flash":                 ("venice", "deepseek-v4-flash"),
    "deepseek-v4-pro":                   ("venice", "deepseek-v4-pro"),
}

# Failover cascade when primary provider is unavailable (aliases, resolved per attempt)
_MODEL_EQUIVALENTS: dict = {
    "grok-4.5":                  ["claude-sonnet", "gpt-5.6-terra", "llama-3.3-70b"],
    "grok-4.3":                  ["llama-3.3-70b", "gpt-5.6-luna"],
    "grok-4-1-fast":             ["llama-3.3-70b", "claude-opus", "gpt-5.6-sol"],
    "grok-3-fast":               ["llama-3.3-70b", "gemma-4-uncensored"],
    "llama-3.3-70b":             ["llama-3-3-70b", "gpt-5.6-luna", "claude-haiku", "grok-4.3"],
    "llama-3.1-8b-instant":      ["gpt-5.6-luna", "claude-haiku"],
    "claude-opus":               ["gpt-5.6-sol", "grok-4.5", "llama-3.3-70b"],
    "claude-sonnet":             ["gpt-5.6-terra", "grok-4.5", "llama-3.3-70b"],
    "claude-haiku":              ["gpt-5.6-luna", "llama-3.1-8b-instant"],
    "gpt-5.6-sol":               ["claude-opus", "grok-4.5"],
    "gpt-5.6-terra":             ["claude-sonnet", "llama-3.3-70b"],
    "gpt-5.6-luna":              ["claude-haiku", "llama-3.1-8b-instant"],
    "gpt-4o":                    ["claude-sonnet", "llama-3.3-70b"],
    "gpt-4o-mini":               ["claude-haiku", "llama-3.1-8b-instant"],
    "gemma-4-uncensored":        ["llama-3.3-70b", "gpt-5.6-luna"],
    "nous-hermes-3-nitro":       ["llama-3.3-70b", "gpt-5.6-luna"],
    "deepseek-v4-pro":           ["llama-3.3-70b", "gpt-5.6-terra"],
}

# Provider pricing (USD per 1M tokens) — verified against provider docs 2026-07;
# used for cost estimation only
_PROVIDER_COSTS: dict = {
    "xai": {
        "grok-4.5": {"input": 2.0, "output": 6.0},
        "grok-4.3": {"input": 1.25, "output": 2.5},
    },
    "groq": {
        "llama-3.3-70b-versatile": {"input": 0.59, "output": 0.79},
        "llama-3.1-8b-instant": {"input": 0.05, "output": 0.08},
        "qwen/qwen3-32b": {"input": 0.29, "output": 0.59},
        "openai/gpt-oss-120b": {"input": 0.15, "output": 0.6},
        "openai/gpt-oss-20b": {"input": 0.075, "output": 0.3},
    },
    "anthropic": {
        "claude-opus-4-8": {"input": 5.0, "output": 25.0},
        "claude-sonnet-5": {"input": 3.0, "output": 15.0},
        "claude-haiku-4-5": {"input": 1.0, "output": 5.0},
        "claude-opus-4-5": {"input": 5.0, "output": 25.0},
        "claude-sonnet-4-5": {"input": 3.0, "output": 15.0},
    },
    "openai": {
        "gpt-5.6-sol": {"input": 5.0, "output": 30.0},
        "gpt-5.6-terra": {"input": 2.5, "output": 15.0},
        "gpt-5.6-luna": {"input": 1.0, "output": 6.0},
        "gpt-4o": {"input": 5.0, "output": 15.0},
        "gpt-4o-mini": {"input": 0.15, "output": 0.6},
    },
    "venice": {
        "gemma-4-uncensored": {"input": 0.1, "output": 0.1},
        "mistral-31-24b": {"input": 0.08, "output": 0.08},
        "nous-hermes-3-nitro": {"input": 0.1, "output": 0.1},
        "llama-3-3-70b": {"input": 0.05, "output": 0.1},
        "venice-uncensored": {"input": 0.1, "output": 0.1},
        "deepseek-v3.2": {"input": 0.33, "output": 0.48},
        "deepseek-v4-flash": {"input": 0.14, "output": 0.28},
        "deepseek-v4-pro": {"input": 1.65, "output": 3.3},
    },
    "ollama": {},  # local — free
}


def _resolve_provider(model: str, explicit_provider: str = "") -> tuple:
    """Return (provider, upstream_model) for a given model name."""
    if explicit_provider:
        return explicit_provider.lower(), model

    # Explicit alias table wins first
    if model in _MODEL_ALIASES:
        provider, upstream = _MODEL_ALIASES[model]
        # Venice preference: if private/maximum and PREFER_VENICE and Venice has this model
        if PREFER_VENICE() and _is_max_privacy_or_private() and provider != "venice":
            venice_alt = _VENICE_PREFER_MAP.get(upstream) or _VENICE_PREFER_MAP.get(model)
            if venice_alt and _PROVIDER_KEYS.get("venice"):
                return "venice", venice_alt
        return provider, upstream

    # Venice exact-name set
    if model in _VENICE_MODELS:
        return "venice", model

    # Prefix routing
    if model.startswith("grok-"):
        return "xai", model
    if model.startswith(("llama-", "gemma", "mixtral", "qwen-", "deepseek-")):
        if PREFER_VENICE() and _is_max_privacy_or_private():
            venice_alt = _VENICE_PREFER_MAP.get(model)
            if venice_alt and _PROVIDER_KEYS.get("venice"):
                return "venice", venice_alt
        return "groq", model
    if model.startswith("claude-"):
        return "anthropic", model
    if model.startswith("gpt-"):
        return "openai", model
    return "groq", model


def failover_candidates(model: str) -> list:
    """Ordered list of model aliases to try: the requested one, then equivalents."""
    return [model] + [m for m in _MODEL_EQUIVALENTS.get(model, []) if m != model]


# ── Anthropic format conversion ───────────────────────────────────────────────

def _to_anthropic(payload: dict) -> dict:
    messages = payload.get("messages", [])
    system_parts = []
    user_messages = []
    for m in messages:
        if m["role"] == "system":
            content = m.get("content", "")
            if isinstance(content, list):
                content = "\n".join(
                    p.get("text", "") for p in content if p.get("type") == "text")
            system_parts.append(content)
        else:
            user_messages.append({"role": m["role"], "content": m.get("content", "")})
    body: dict = {
        "model":      payload["model"],
        "max_tokens": payload.get("max_tokens", 1024),
        "messages":   user_messages,
    }
    if system_parts:
        body["system"] = "\n\n".join(p for p in system_parts if p)
    if "temperature" in payload:
        body["temperature"] = payload["temperature"]
    if "top_p" in payload:
        body["top_p"] = payload["top_p"]
    if payload.get("stream"):
        body["stream"] = True
    return body


def _from_anthropic(result: dict) -> dict:
    content = result.get("content") or []
    text = ""
    for block in content:
        if block.get("type") == "text":
            text = block.get("text", "")
            break
    usage = result.get("usage", {})
    return {
        "id":      result.get("id", ""),
        "object":  "chat.completion",
        "model":   result.get("model", ""),
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop", "index": 0}],
        "usage":   {"prompt_tokens": usage.get("input_tokens", 0), "completion_tokens": usage.get("output_tokens", 0)},
    }


# ── Cost estimation ──────────────────────────────────────────────────────────

def _estimate_cost_usd(provider: str, model: str, input_tokens: int, output_tokens: int) -> float:
    try:
        costs = _PROVIDER_COSTS.get(provider, {}).get(model, {"input": 0.0, "output": 0.0})
        return round(
            (input_tokens / 1_000_000) * costs.get("input", 0.0) +
            (output_tokens / 1_000_000) * costs.get("output", 0.0),
            6
        )
    except Exception:
        return 0.0


# ── Upstream forwarding ──────────────────────────────────────────────────────

class UpstreamError(Exception):
    def __init__(self, provider: str, message: str, status: int = 502):
        super().__init__(message)
        self.provider = provider
        self.status = status


async def _forward(provider: str, upstream_model: str, payload: dict,
                   session: aiohttp.ClientSession) -> dict:
    """Non-streaming forward. Raises UpstreamError on provider failure."""
    headers = _build_forward_headers(provider, _PROVIDER_KEYS.get(provider, ""))
    url     = _PROVIDER_URLS[provider]
    timeout = aiohttp.ClientTimeout(total=90)

    if provider == "anthropic":
        body = _to_anthropic({**payload, "model": upstream_model, "stream": False})
        body.pop("stream", None)
        async with session.post(url, json=body, headers=headers, timeout=timeout) as resp:
            result = await resp.json(content_type=None)
            if "content" not in result:
                raise UpstreamError(provider, "Anthropic error: %s" % result.get("error", result),
                                    resp.status if resp.status >= 400 else 502)
            return _from_anthropic(result)

    body = {**payload, "model": upstream_model}
    body.pop("stream", None)
    async with session.post(url, json=body, headers=headers, timeout=timeout) as resp:
        result = await resp.json(content_type=None)
        if "choices" not in result:
            raise UpstreamError(provider, "%s error: %s" % (provider, result.get("error", result)),
                                resp.status if resp.status >= 400 else 502)
        return result


async def _forward_stream(provider: str, upstream_model: str, payload: dict,
                          session: aiohttp.ClientSession) -> AsyncIterator[bytes]:
    """Streaming forward — yields SSE bytes in OpenAI chunk format.

    Raises UpstreamError before the first yield if the upstream rejects the
    request, so callers can still fail over.
    """
    headers = _build_forward_headers(provider, _PROVIDER_KEYS.get(provider, ""))
    url     = _PROVIDER_URLS[provider]
    timeout = aiohttp.ClientTimeout(total=300, sock_read=120)

    if provider == "anthropic":
        body = _to_anthropic({**payload, "model": upstream_model, "stream": True})
        async with session.post(url, json=body, headers=headers, timeout=timeout) as resp:
            if resp.status >= 400:
                err = await resp.text()
                raise UpstreamError(provider, "Anthropic error: %s" % err[:500], resp.status)
            async for chunk in _anthropic_sse_to_openai(resp, upstream_model):
                yield chunk
        return

    body = {**payload, "model": upstream_model, "stream": True}
    async with session.post(url, json=body, headers=headers, timeout=timeout) as resp:
        if resp.status >= 400:
            err = await resp.text()
            raise UpstreamError(provider, "%s error: %s" % (provider, err[:500]), resp.status)
        # OpenAI-compatible upstream: pass SSE bytes through verbatim
        async for chunk, _ in resp.content.iter_chunks():
            yield chunk


async def _anthropic_sse_to_openai(resp: aiohttp.ClientResponse,
                                   model: str) -> AsyncIterator[bytes]:
    """Translate Anthropic SSE events into OpenAI chat.completion.chunk frames."""
    msg_id = ""
    async for raw_line in resp.content:
        line = raw_line.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        try:
            event = json.loads(data)
        except ValueError:
            continue
        etype = event.get("type", "")
        delta_text: Optional[str] = None
        finish: Optional[str] = None
        if etype == "message_start":
            msg_id = event.get("message", {}).get("id", "")
            continue
        elif etype == "content_block_delta":
            d = event.get("delta", {})
            if d.get("type") == "text_delta":
                delta_text = d.get("text", "")
        elif etype == "message_delta":
            if event.get("delta", {}).get("stop_reason"):
                finish = "stop"
        elif etype == "message_stop":
            yield b"data: [DONE]\n\n"
            return
        else:
            continue
        chunk = {
            "id": msg_id,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{
                "index": 0,
                "delta": ({"content": delta_text} if delta_text is not None else {}),
                "finish_reason": finish,
            }],
        }
        yield ("data: %s\n\n" % json.dumps(chunk, ensure_ascii=False)).encode("utf-8")
    yield b"data: [DONE]\n\n"

# proxy/privacy.py
"""Privacy transforms: header stripping, synthetic fingerprints, PII scrubbing."""

from __future__ import annotations

import random
import re

# All headers we strip before forwarding — fingerprinting, tracing, routing, browser telemetry
_STRIP_HEADERS = {
    # Identity / routing
    "user-agent", "x-forwarded-for", "x-real-ip", "x-forwarded-proto",
    "x-forwarded-host", "x-forwarded-port", "x-forwarded-scheme",
    "cf-connecting-ip", "cf-ray", "cf-ipcountry", "cf-visitor",
    # Distributed tracing (OpenTelemetry, B3, AWS, GCP, Datadog)
    "x-request-id", "x-correlation-id", "x-amzn-trace-id",
    "x-b3-traceid", "x-b3-spanid", "x-b3-parentspanid", "x-b3-sampled",
    "traceparent", "tracestate",
    "x-datadog-trace-id", "x-datadog-parent-id", "x-datadog-sampling-priority",
    # Browser telemetry / fingerprinting
    "accept-language", "accept-encoding", "accept-charset",
    "dnt", "sec-gpc",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "sec-ch-ua-arch",
    "sec-ch-ua-full-version", "sec-ch-ua-full-version-list",
    "sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site", "sec-fetch-user",
    # Referrer / origin / cache hints
    "referer", "origin", "via", "x-cache", "x-cache-hits",
    # Our own auth — never leak to upstream
    "x-proxy-token", "authorization",
    # Misc routing
    "x-real-scheme", "x-envoy-external-address", "x-cluster-client-ip",
}

# PII patterns for optional scrubbing.
# Email must run before @handle, or the handle pattern eats the email's domain.
_PII_PATTERNS = [
    (re.compile(r'\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Z|a-z]{2,}\b'), "[email]"),
    (re.compile(r'\b\d{7,15}\b'), "[ID]"),
    (re.compile(r'@[\w_]{3,32}\b'), "@[user]"),
    (re.compile(r'\b(?:\d{4}[- ]?){3}\d{4}\b'), "[card]"),  # credit card-like
    (re.compile(r'\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b'), "[phone]"),  # US phone
]

# Expanded synthetic UA pool — browser-like, diverse, randomized per request
_UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (X11; Linux x86_64; rv:126.0) Gecko/20100101 Firefox/126.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:124.0) Gecko/20100101 Firefox/124.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:124.0) Gecko/20100101 Firefox/124.0",
    "Mozilla/5.0 (Windows NT 11.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
]

# Accept-Language pool — randomized to prevent fingerprinting via language preference
_ACCEPT_LANG_POOL = [
    "en-US,en;q=0.9",
    "en-GB,en;q=0.9",
    "en-US,en;q=0.8,es;q=0.5",
    "en-US,en;q=0.9,fr;q=0.7",
    "en-AU,en;q=0.9",
    "en-CA,en;q=0.9,fr-CA;q=0.6",
    "en-US,en;q=0.9,de;q=0.6",
    "en-US,en;q=0.8",
]


def _scrub_pii(text: str) -> str:
    for pattern, replacement in _PII_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _clean_messages(messages: list, scrub: bool) -> list:
    if not scrub:
        return messages
    cleaned = []
    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, str):
            content = _scrub_pii(content)
        elif isinstance(content, list):
            content = [
                {**part, "text": _scrub_pii(part["text"])} if part.get("type") == "text" else part
                for part in content
            ]
        cleaned.append({**msg, "content": content})
    return cleaned


def _build_forward_headers(provider: str, key: str) -> dict:
    """Build minimal clean headers for upstream — synthetic UA + Accept-Language, no fingerprinting."""
    ua   = random.choice(_UA_POOL)
    lang = random.choice(_ACCEPT_LANG_POOL)
    if provider == "anthropic":
        return {
            "x-api-key":           key,
            "anthropic-version":   "2023-06-01",
            "content-type":        "application/json",
            "user-agent":          ua,
            "accept-language":     lang,
        }
    headers = {
        "Content-Type":    "application/json",
        "User-Agent":      ua,
        "Accept-Language": lang,
    }
    if key:  # ollama runs keyless
        headers["Authorization"] = "Bearer %s" % key
    return headers

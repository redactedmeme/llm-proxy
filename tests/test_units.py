# tests/test_units.py
"""Unit tests: routing, PII scrub, validation, Anthropic conversion, config defaults."""

from proxy.config import (_default_disk_log, _default_log_level,
                          _default_ring_ttl, _default_scrub, _is_max_privacy)
from proxy.handlers import _validate_chat_payload
from proxy.privacy import _clean_messages, _scrub_pii
from proxy.providers import (_from_anthropic, _resolve_provider,
                             _to_anthropic, failover_candidates)


# ── Routing ───────────────────────────────────────────────────────────────────

def test_alias_routing():
    assert _resolve_provider("claude-opus") == ("anthropic", "claude-opus-4-8")
    assert _resolve_provider("claude-sonnet") == ("anthropic", "claude-sonnet-5")
    assert _resolve_provider("claude-haiku") == ("anthropic", "claude-haiku-4-5")
    assert _resolve_provider("gpt-5.6") == ("openai", "gpt-5.6-sol")
    assert _resolve_provider("grok-4.5") == ("xai", "grok-4.5")
    assert _resolve_provider("llama-3.3-70b") == ("groq", "llama-3.3-70b-versatile")


def test_decommissioned_groq_models_remapped():
    assert _resolve_provider("mixtral-8x7b") == ("groq", "llama-3.3-70b-versatile")
    assert _resolve_provider("gemma2-9b-it") == ("groq", "llama-3.1-8b-instant")


def test_legacy_grok_aliases_remapped():
    assert _resolve_provider("grok-3") == ("xai", "grok-4.3")
    assert _resolve_provider("grok-4-1-fast") == ("xai", "grok-4.3")


def test_prefix_routing_passthrough():
    assert _resolve_provider("grok-99-experimental") == ("xai", "grok-99-experimental")
    assert _resolve_provider("claude-future-6") == ("anthropic", "claude-future-6")
    assert _resolve_provider("gpt-99") == ("openai", "gpt-99")
    assert _resolve_provider("llama-9-900b") == ("groq", "llama-9-900b")
    assert _resolve_provider("unknown-model") == ("groq", "unknown-model")


def test_explicit_provider_header_wins():
    assert _resolve_provider("anything", "ollama") == ("ollama", "anything")
    assert _resolve_provider("claude-opus", "OpenAI") == ("openai", "claude-opus")


def test_venice_exact_names():
    assert _resolve_provider("venice-uncensored") == ("venice", "venice-uncensored")
    assert _resolve_provider("llama-3-3-70b") == ("venice", "llama-3-3-70b")
    assert _resolve_provider("deepseek-v4-pro") == ("venice", "deepseek-v4-pro")


def test_failover_candidates():
    chain = failover_candidates("claude-opus")
    assert chain[0] == "claude-opus"
    assert "gpt-5.6-sol" in chain
    # Unknown models have no equivalents — chain is just the model itself
    assert failover_candidates("some-random-model") == ["some-random-model"]


# ── PII scrub ─────────────────────────────────────────────────────────────────

def test_scrub_email_and_phone():
    out = _scrub_pii("mail bob@example.com or call 555-123-4567")
    assert "bob@example.com" not in out
    assert "[email]" in out
    assert "[phone]" in out


def test_scrub_ids_and_handles():
    out = _scrub_pii("user @someone_123 has id 123456789")
    assert "[ID]" in out
    assert "@[user]" in out


def test_clean_messages_respects_flag():
    msgs = [{"role": "user", "content": "email me at a@b.co"}]
    assert _clean_messages(msgs, False) == msgs
    assert "[email]" in _clean_messages(msgs, True)[0]["content"]


def test_clean_messages_content_parts():
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": "a@b.co"},
        {"type": "image_url", "image_url": {"url": "http://x"}},
    ]}]
    cleaned = _clean_messages(msgs, True)
    assert cleaned[0]["content"][0]["text"] == "[email]"
    assert cleaned[0]["content"][1]["type"] == "image_url"


# ── Validation ────────────────────────────────────────────────────────────────

def test_validate_ok():
    assert _validate_chat_payload({"messages": [{"role": "user", "content": "hi"}]}) is None


def test_validate_rejects_bad_payloads():
    assert _validate_chat_payload([]) is not None
    assert _validate_chat_payload({"messages": []}) is not None
    assert _validate_chat_payload({"messages": [{"role": "robot", "content": "x"}]}) is not None
    assert _validate_chat_payload({"messages": [{"role": "user"}]}) is not None
    assert _validate_chat_payload(
        {"messages": [{"role": "user", "content": "x"}], "temperature": 9}) is not None
    assert _validate_chat_payload(
        {"messages": [{"role": "user", "content": "x"}], "stream": "yes"}) is not None


# ── Anthropic conversion ─────────────────────────────────────────────────────

def test_to_anthropic_concatenates_system_messages():
    body = _to_anthropic({
        "model": "claude-opus-4-8",
        "messages": [
            {"role": "system", "content": "one"},
            {"role": "system", "content": "two"},
            {"role": "user", "content": "hi"},
        ],
    })
    assert body["system"] == "one\n\ntwo"
    assert body["messages"] == [{"role": "user", "content": "hi"}]


def test_from_anthropic_roundtrip():
    out = _from_anthropic({
        "id": "msg_1", "model": "claude-opus-4-8",
        "content": [{"type": "text", "text": "hello"}],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    })
    assert out["choices"][0]["message"]["content"] == "hello"
    assert out["usage"] == {"prompt_tokens": 10, "completion_tokens": 5}


def test_from_anthropic_empty_content_does_not_crash():
    out = _from_anthropic({"id": "msg_2", "content": []})
    assert out["choices"][0]["message"]["content"] == ""


# ── Config defaults ───────────────────────────────────────────────────────────

def test_mode_defaults():
    assert _is_max_privacy("maximum") and _is_max_privacy("zero")
    assert not _is_max_privacy("private")
    assert _default_log_level("private") == "minimal"
    assert _default_log_level("anonymous") == "full"
    assert _default_disk_log("maximum") is False
    assert _default_disk_log("anonymous") is True
    assert _default_scrub("private") is True
    assert _default_scrub("anonymous") is False
    assert _default_ring_ttl("maximum") == 300
    assert _default_ring_ttl("private") == 3600
    assert _default_ring_ttl("anonymous") == 0

# proxy/config.py
"""Runtime configuration: env parsing, privacy-mode defaults, hot-updatable _cfg."""

from __future__ import annotations

import os
from pathlib import Path

PROXY_TOKEN         = os.getenv("PROXY_TOKEN", "")
DEFAULT_TEMPERATURE = os.getenv("DEFAULT_TEMPERATURE", "")
DEFAULT_TOP_P       = os.getenv("DEFAULT_TOP_P", "")
RATE_LIMIT_RPM      = int(os.getenv("RATE_LIMIT_RPM", "60"))
PORT                = int(os.getenv("PORT", "7080"))
REDIS_URL           = os.getenv("REDIS_URL", "")   # empty = heartbeat disabled
HEARTBEAT_PREFIX    = "swarm:heartbeat:"
HEARTBEAT_TTL       = 600   # 10 min — proxy announces every 3 min so key stays fresh

# Modes that always enforce maximum privacy (no disk, forced scrub)
_MAX_PRIVACY_MODES = {"maximum", "zero", "tee", "e2ee"}


def _is_max_privacy(mode: str) -> bool:
    return mode in _MAX_PRIVACY_MODES


def _default_log_level(privacy_mode: str) -> str:
    env = os.getenv("LOG_LEVEL", "").lower()
    if not env and os.getenv("LOG_CONTENT", "").lower() == "false":
        env = "minimal"
    if env in ("none", "minimal", "full"):
        return env
    if _is_max_privacy(privacy_mode) or privacy_mode == "private":
        return "minimal"
    return "full"  # anonymous


def _default_disk_log(privacy_mode: str) -> bool:
    env = os.getenv("DISK_LOG", "").lower()
    if env == "true":
        return True
    if env == "false":
        return False
    # maximum/zero/tee/e2ee: never write to disk
    if _is_max_privacy(privacy_mode):
        return False
    # private: opt-in — default off
    if privacy_mode == "private":
        return False
    # anonymous: on by default (backward compat)
    return True


def _default_scrub(privacy_mode: str) -> bool:
    env = os.getenv("PRIVACY_SCRUB", "").lower()
    if env == "true":
        return True
    if env == "false":
        return False
    # Scrub on by default for all modes except anonymous
    return privacy_mode != "anonymous"


def _default_ring_ttl(privacy_mode: str) -> int:
    env = os.getenv("RING_BUFFER_TTL", "")
    if env.isdigit():
        return int(env)
    if _is_max_privacy(privacy_mode):
        return 300   # 5 minutes
    if privacy_mode == "private":
        return 3600  # 1 hour
    return 0         # unlimited for anonymous


_raw_mode = os.getenv("PRIVACY_MODE", "private").lower()

_cfg: dict = {
    "privacy_mode":   _raw_mode,
    "privacy_scrub":  _default_scrub(_raw_mode),
    "ephemeral_mode": os.getenv("EPHEMERAL_MODE", "false").lower() == "true",
    "disk_log":       _default_disk_log(_raw_mode),
    "ring_buffer_ttl": _default_ring_ttl(_raw_mode),
    "prefer_venice":  os.getenv("PREFER_VENICE", "false").lower() == "true",
    "log_level":      "",   # filled below
}
_cfg["log_level"] = _default_log_level(_cfg["privacy_mode"])

# Shorthands used internally
def PRIVACY_MODE()   -> str:  return _cfg["privacy_mode"]
def PRIVACY_SCRUB()  -> bool: return _cfg["privacy_scrub"]
def EPHEMERAL_MODE() -> bool: return _cfg["ephemeral_mode"]
def DISK_LOG()       -> bool: return _cfg["disk_log"]
def LOG_LEVEL()      -> str:  return _cfg["log_level"]
def RING_TTL()       -> int:  return _cfg["ring_buffer_ttl"]
def PREFER_VENICE()  -> bool: return _cfg["prefer_venice"]


def _is_max_privacy_or_private() -> bool:
    return PRIVACY_MODE() in {"private", "maximum", "zero", "tee", "e2ee"}


_DATA_DIR = Path("/data") if Path("/data").exists() else Path(__file__).parent.parent / "data"
_LOG_PATH = _DATA_DIR / "proxy_log.jsonl"
_LOG_MAX  = 5000   # entries before rotation

# ── Privacy guarantees descriptor ─────────────────────────────────────────────

_PRIVACY_GUARANTEES: dict = {
    "anonymous": {
        "description": "Header stripping + synthetic User-Agent. Full logging possible.",
        "stores_prompts": True,
        "stores_responses": True,
        "disk_log_default": True,
        "pii_scrub_default": False,
        "ring_buffer_ttl_default": "unlimited",
        "upstream_provider_sees": "synthetic UA, no client IP, no trace headers",
        "threat_model": "Defends against upstream provider fingerprinting. Logs on disk.",
    },
    "private": {
        "description": "Header stripping + synthetic UA + metadata-only logging + PII scrub on. No disk logging by default.",
        "stores_prompts": False,
        "stores_responses": False,
        "disk_log_default": False,
        "pii_scrub_default": True,
        "ring_buffer_ttl_default": "3600s",
        "upstream_provider_sees": "synthetic UA, no client IP, no trace headers, PII-scrubbed content",
        "threat_model": "Defends against upstream provider fingerprinting and local log exfiltration. Metadata only in ring buffer.",
    },
    "maximum": {
        "description": "No disk logging ever. Memory ring buffer with 5-min TTL. PII scrub forced on.",
        "stores_prompts": False,
        "stores_responses": False,
        "disk_log_default": False,
        "pii_scrub_default": True,
        "ring_buffer_ttl_default": "300s",
        "upstream_provider_sees": "synthetic UA, no client IP, no trace headers, PII-scrubbed content",
        "threat_model": "Maximum ephemeral-by-default. No persistent storage of any request data. Ring buffer auto-purges after 5 minutes.",
    },
    "zero": {
        "description": "Alias for maximum — zero storage philosophy.",
        "stores_prompts": False,
        "stores_responses": False,
        "disk_log_default": False,
        "pii_scrub_default": True,
        "ring_buffer_ttl_default": "300s",
        "upstream_provider_sees": "synthetic UA, no client IP, no trace headers, PII-scrubbed content",
        "threat_model": "Identical to maximum. Zero storage. Ring buffer auto-purges after 5 minutes.",
    },
    "tee": {
        "description": "[Future] Route to Trusted Execution Environment providers. Currently behaves like maximum.",
        "stores_prompts": False,
        "stores_responses": False,
        "disk_log_default": False,
        "pii_scrub_default": True,
        "ring_buffer_ttl_default": "300s",
        "upstream_provider_sees": "synthetic UA only; TEE attestation in future",
        "threat_model": "Future: hardware-attested confidential compute. Current: equivalent to maximum.",
        "note": "TEE routing not yet implemented — behaves identically to maximum mode.",
    },
    "e2ee": {
        "description": "[Future] End-to-end encrypted client sessions. Currently behaves like maximum.",
        "stores_prompts": False,
        "stores_responses": False,
        "disk_log_default": False,
        "pii_scrub_default": True,
        "ring_buffer_ttl_default": "300s",
        "upstream_provider_sees": "encrypted payload; provider cannot read content",
        "threat_model": "Future: client-side encryption so even proxy operator cannot read prompts. Current: equivalent to maximum.",
        "note": "E2EE not yet implemented — behaves identically to maximum mode.",
    },
}

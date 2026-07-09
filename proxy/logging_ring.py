# proxy/logging_ring.py
"""In-memory ring buffer + optional disk log, with TTL purge."""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import time
from typing import Any

from .config import (DISK_LOG, EPHEMERAL_MODE, LOG_LEVEL, PRIVACY_MODE,
                     RING_TTL, _is_max_privacy, _LOG_MAX, _LOG_PATH, _DATA_DIR)

logger = logging.getLogger(__name__)

# In-memory ring buffer (last 500 entries) — avoids disk reads on /logs
# Entries are dicts; ts_unix field used for TTL purge
_log_ring: collections.deque = collections.deque(maxlen=500)

# Disk-write counter — rotation is checked every N writes instead of per write
_disk_writes = 0
_ROTATE_CHECK_EVERY = 50


def _log_entry(provider: str, model: str, messages: list, response_text: str,
               latency_ms: float, error: str = "", ephemeral: bool = False,
               cost_usd: float = 0.0, usage: Any = None,
               failover_from: str = "") -> None:
    """Append a log entry — respects LOG_LEVEL, EPHEMERAL_MODE, disk_log, and X-Ephemeral/X-Transient."""
    global _disk_writes
    if LOG_LEVEL() == "none" or ephemeral or EPHEMERAL_MODE():
        return
    # maximum/zero/tee/e2ee: never log content or write to disk; metadata only
    force_minimal = _is_max_privacy(PRIVACY_MODE())

    try:
        now_unix = time.time()
        entry: dict = {
            "ts":         time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_unix)),
            "ts_unix":    now_unix,  # used for TTL purge
            "provider":   provider,
            "model":      model,
            "latency_ms": round(latency_ms),
            "turns":      len(messages),
            "privacy_mode": PRIVACY_MODE(),
        }
        # Prefer real usage from upstream; fall back to chars//4 estimate
        if isinstance(usage, dict) and usage.get("prompt_tokens") is not None:
            entry["prompt_tokens_est"]     = usage.get("prompt_tokens", 0)
            entry["completion_tokens_est"] = usage.get("completion_tokens", 0)
            entry["tokens_source"]         = "upstream"
        else:
            prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
            entry["prompt_tokens_est"]     = prompt_chars // 4
            entry["completion_tokens_est"] = len(response_text) // 4
            entry["tokens_source"]         = "estimate"
        entry["cost_usd"] = cost_usd
        if failover_from:
            entry["failover_from"] = failover_from

        # Content previews only in full mode and only for anonymous (never in private/maximum)
        if LOG_LEVEL() == "full" and not force_minimal and PRIVACY_MODE() == "anonymous":
            entry["messages_preview"] = [
                {"role": m.get("role", "?"), "content": str(m.get("content", ""))[:200]}
                for m in messages[-3:]
            ]
            entry["response_preview"] = response_text[:300]
        if error:
            entry["error"] = error[:200]

        _log_ring.append(entry)

        # Disk write only if DISK_LOG is enabled and not a max-privacy mode
        if DISK_LOG() and not force_minimal:
            _DATA_DIR.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            with open(_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line)
            _disk_writes += 1
            if _disk_writes % _ROTATE_CHECK_EVERY == 0:
                _rotate_if_needed()

    except Exception as e:
        logger.debug("[proxy] log write failed: %s", e)


def _rotate_if_needed() -> None:
    try:
        lines = _LOG_PATH.read_text(encoding="utf-8").splitlines()
        if len(lines) > _LOG_MAX:
            _LOG_PATH.write_text("\n".join(lines[-_LOG_MAX:]) + "\n", encoding="utf-8")
    except Exception:
        pass


async def _ring_purge_loop() -> None:
    """Periodically remove ring entries past TTL and prune stale rate buckets."""
    from .handlers import _rate_buckets  # late import to avoid cycle
    while True:
        await asyncio.sleep(60)  # check every minute
        ttl = RING_TTL()
        if ttl > 0:
            cutoff = time.time() - ttl
            # Deque doesn't support efficient random access — pop from left (oldest) end
            while _log_ring and _log_ring[0].get("ts_unix", 0) < cutoff:
                _log_ring.popleft()
        # Drop rate buckets with no activity in the last window
        now = time.monotonic()
        stale = [k for k, b in _rate_buckets.items() if not b or now - b[-1] > 120]
        for k in stale:
            _rate_buckets.pop(k, None)

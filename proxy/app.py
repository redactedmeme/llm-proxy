# proxy/app.py
"""Application factory: routes, shared session, background tasks."""

from __future__ import annotations

import asyncio
import json
import logging
import time

import aiohttp
from aiohttp import web

from .config import (HEARTBEAT_PREFIX, HEARTBEAT_TTL, REDIS_URL, RING_TTL)
from .handlers import (_auth_middleware, handle_chat_completions,
                       handle_config_get, handle_config_post, handle_health,
                       handle_logs, handle_models, handle_privacy)
from .logging_ring import _ring_purge_loop

logger = logging.getLogger(__name__)


# ── Redis heartbeat (optional — enabled only when REDIS_URL is set) ──────────

async def _redis_write_hb() -> None:
    """Write proxy heartbeat to Redis every 3 min so webchat shows it online."""
    try:
        import redis.asyncio as aioredis
        r = aioredis.from_url(REDIS_URL, decode_responses=True)
        payload = json.dumps({
            "agent":   "llm-proxy",
            "ts":      time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "unix":    time.time(),
            "service": "llm-proxy",
            "role":    "infra",
        })
        await r.set("%sllm-proxy" % HEARTBEAT_PREFIX, payload, ex=HEARTBEAT_TTL)
        await r.aclose()
        logger.debug("[heartbeat] wrote proxy liveness to redis")
    except Exception as e:
        logger.warning("[heartbeat] redis write failed: %s", e)


async def _heartbeat_loop() -> None:
    while True:
        await _redis_write_hb()
        await asyncio.sleep(180)


# ── App factory ───────────────────────────────────────────────────────────────

async def make_app() -> web.Application:
    app = web.Application(middlewares=[_auth_middleware])
    app.router.add_get("/health",               handle_health)
    app.router.add_get("/privacy",              handle_privacy)
    app.router.add_get("/v1/models",            handle_models)
    app.router.add_post("/v1/chat/completions", handle_chat_completions)
    app.router.add_get("/logs",                 handle_logs)
    app.router.add_get("/config",               handle_config_get)
    app.router.add_post("/config",              handle_config_post)

    async def _on_startup(app: web.Application) -> None:
        # Shared upstream session — connection reuse across requests
        app["session"] = aiohttp.ClientSession()
        app["_tasks"] = [asyncio.create_task(_ring_purge_loop())]
        if REDIS_URL:
            app["_tasks"].append(asyncio.create_task(_heartbeat_loop()))
            logger.info("[heartbeat] started redis liveness pulse")
        else:
            logger.info("[heartbeat] REDIS_URL not set — heartbeat disabled")
        if RING_TTL() > 0:
            logger.info("[ring] TTL purge loop started (TTL=%ds)", RING_TTL())

    async def _on_cleanup(app: web.Application) -> None:
        for task in app.get("_tasks", []):
            task.cancel()
        session = app.get("session")
        if session:
            await session.close()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app

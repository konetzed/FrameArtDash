"""Pieces shared by the web UI routes and the ``/api/v1`` routes."""

from __future__ import annotations

import asyncio

from aiohttp import web

from frameartdash.auth import Auth
from frameartdash.backgrounds import Backgrounds
from frameartdash.config import SettingsStore
from frameartdash.keys import KeyStore
from frameartdash.service import Service

SERVICE = web.AppKey("service", Service)
STORE = web.AppKey("store", SettingsStore)
AUTH = web.AppKey("auth", Auth)
KEYS = web.AppKey("keys", KeyStore)
BACKGROUNDS = web.AppKey("backgrounds", Backgrounds)
WEBSTATE = web.AppKey("webstate", dict)
LOOP = web.AppKey("loop", asyncio.Task)

# Keeps references to fire-and-forget tasks so they are not garbage collected.
_background: set[asyncio.Task] = set()


# RequestKey is newer than the oldest aiohttp this runs on.
API_KEY = getattr(web, "RequestKey", web.AppKey)("api_key", dict)


def spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def read_part(part, limit: int) -> bytes:
    """One multipart part, refused as soon as it passes ``limit`` bytes. aiohttp's own size limit does
    not apply to a part read directly, so a reader that skips this can be made to fill the memory."""
    data = bytearray()
    while chunk := await part.read_chunk():
        data += chunk
        if len(data) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(data))
    return bytes(data)


def json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def no_store(response: web.Response) -> web.Response:
    response.headers["Cache-Control"] = "no-store"
    return response

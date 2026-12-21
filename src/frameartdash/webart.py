"""The art browser's routes. Only the signed-in web page uses them: none has a key scope, so an API key
is refused, and each change must come from the app's own origin like every other change."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from aiohttp import web

from frameartdash.art.browser import ArtBrowser, Keeper
from frameartdash.art.net import FetchError
from frameartdash.backgrounds import rotation_period
from frameartdash.webcommon import BACKGROUNDS, SERVICE, json_error

log = logging.getLogger(__name__)

ART = web.AppKey("art", ArtBrowser)


class PaintingKeeper(Keeper):
    """Lets the art browser change the paintings the way the paintings API does: the one on the screen
    stays until its time is up, and the one chosen as the background is never moved to the trash."""

    def __init__(self, service, store, library) -> None:
        self.service, self.store, self.library = service, store, library

    def current(self) -> str | None:
        settings = self.service.settings
        if settings.style != "image" or not (image := settings.current_bg_image()):
            return None
        return Path(image).name

    def keep(self, shown: str | None) -> None:
        settings = self.service.settings
        period = rotation_period(settings.bg_rotate, settings.interval_min)
        if period and shown and self.library.path(shown):
            self.library.set_anchor(shown, period, datetime.now().astimezone())

    def selected(self) -> str:
        return self.store.effective().get("BG_IMAGE", "")


def _art(request: web.Request) -> ArtBrowser:
    return request.app[ART]


async def _body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text='{"error": "invalid JSON"}', content_type="application/json") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text='{"error": "expected a JSON object"}', content_type="application/json")
    return body


def _failed(error: FetchError) -> web.Response:
    return json_error(str(error))


async def sources(request: web.Request) -> web.Response:
    return web.json_response({**_art(request).describe(), "folders": request.app[BACKGROUNDS].folders()})


async def check_source(request: web.Request) -> web.Response:
    try:
        return web.json_response(await _art(request).check_custom((await _body(request)).get("url")))
    except FetchError as e:
        return _failed(e)


async def add_source(request: web.Request) -> web.Response:
    body = await _body(request)
    try:
        made = await _art(request).add_custom(
            body.get("name"), body.get("url"), body.get("hosts"), body.get("unknown_ok")
        )
    except FetchError as e:
        return _failed(e)
    log.info("Art source added: %s", made["name"])
    return web.json_response(made, status=201)


async def update_source(request: web.Request) -> web.Response:
    ident, body, art = request.match_info["id"], await _body(request), _art(request)
    try:
        if "enabled" in body:
            art.set_enabled(ident, body["enabled"] is True)
        if "unknown_ok" in body:
            art.set_unknown_ok(ident, body["unknown_ok"] is True)
    except FetchError as e:
        return _failed(e)
    return web.json_response({"status": "saved"})


async def delete_source(request: web.Request) -> web.Response:
    try:
        _art(request).remove_custom(request.match_info["id"])
    except FetchError as e:
        return _failed(e)
    log.info("Art source removed")
    return web.json_response({"status": "deleted"})


async def allow_host(request: web.Request) -> web.Response:
    try:
        host = _art(request).allow_host(request.match_info["id"], (await _body(request)).get("host"))
    except FetchError as e:
        return _failed(e)
    log.info("Art source may now use %s", host)
    return web.json_response({"host": host})


async def search(request: web.Request) -> web.Response:
    q = request.query
    ids = [s for s in q.get("sources", "").split(",") if s][:30]
    number = q.get("page", "")
    page = int(number) if number.isascii() and number.isdecimal() and len(number) < 6 else 1
    paintings = q.get("paintings") == "1"
    return web.json_response(
        await _art(request).search(q.get("q", ""), q.get("subject", ""), ids, page, paintings)
    )


async def thumb(request: web.Request) -> web.Response:
    try:
        data = await _art(request).thumb(
            request.query.get("s", ""), request.query.get("u", ""), request.query.get("w", "")
        )
    except FetchError:
        raise web.HTTPNotFound() from None
    return web.Response(
        body=data,
        content_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )


async def add_work(request: web.Request) -> web.Response:
    body = await _body(request)
    folder = body.get("folder") if isinstance(body.get("folder"), str) else ""
    fit = request.app[SERVICE].settings.bg_fit
    try:
        made = await _art(request).add(str(body.get("source", "")), body.get("id"), folder, fit)
    except FetchError as e:
        return _failed(e)
    if not made["existing"]:
        log.info("Painting added from an art source: %s", made["name"])
    return web.json_response(made, status=200 if made["existing"] else 201)


async def set_daily(request: web.Request) -> web.Response:
    body = await _body(request)
    allowed = {"enabled", "folder", "query", "subject", "sources", "keep", "paintings"}
    return web.json_response(_art(request).set_daily({k: v for k, v in body.items() if k in allowed}))


async def run_daily(request: web.Request) -> web.Response:
    try:
        found = await _art(request).daily_once(force=True)
    except FetchError as e:
        return _failed(e)
    return web.json_response({"added": found})


def add_routes(router: web.UrlDispatcher) -> None:
    router.add_get("/api/art/sources", sources)
    router.add_post("/api/art/sources/check", check_source)
    router.add_post("/api/art/sources", add_source)
    router.add_put("/api/art/sources/{id}", update_source)
    router.add_delete("/api/art/sources/{id}", delete_source)
    router.add_post("/api/art/sources/{id}/hosts", allow_host)
    router.add_get("/api/art/search", search)
    router.add_get("/api/art/thumb", thumb)
    router.add_post("/api/art/add", add_work)
    router.add_put("/api/art/daily", set_daily)
    router.add_post("/api/art/daily/run", run_daily)

"""The versioned API for agents and apps.

Every route here names the key scopes that may call it; the web session may call all of them.
Nothing under ``/api/v1`` can read or change connection settings, secrets or keys.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import datetime
from pathlib import Path

from aiohttp import web
from PIL import Image

from frameartdash import __version__, compose
from frameartdash.backgrounds import (
    CENTER,
    FITS,
    ROTATION_UNITS,
    TRASH_DAYS,
    BackgroundError,
    next_change,
    open_picture,
    rotation_period,
)
from frameartdash.cards.store import LayoutError, normalize
from frameartdash.config import ConfigError
from frameartdash.webcommon import API_KEY, BACKGROUNDS, SERVICE, STORE, json_error, no_store, spawn

log = logging.getLogger(__name__)

MAX_UPLOAD = 30 * 1024 * 1024
STATUS_FIELDS = (
    "version",
    "configured",
    "busy",
    "layout",
    "interval_min",
    "last_result",
    "last_success",
    "next_run",
    "current_id",
    "last_upload",
    "preview",
    "dry_run",
    "cards_until",
)


def scoped(handler, *scopes: str):
    """Let API keys with one of ``scopes`` call ``handler`` (see the auth middleware)."""

    async def wrapper(request: web.Request) -> web.StreamResponse:
        return await handler(request)

    wrapper.fad_scopes = frozenset(scopes)
    return wrapper


async def _body(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text='{"error": "invalid JSON"}', content_type="application/json") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text='{"error": "expected a JSON object"}', content_type="application/json")
    return body


async def info(request: web.Request) -> web.Response:
    key = request.get(API_KEY)
    return web.json_response(
        {"version": __version__, "key": key and {"name": key["name"], "scope": key["scope"]}}
    )


# -- paintings ---------------------------------------------------------------------------


def _current(request: web.Request, snapshot: tuple[list[str], dict] | None = None) -> str | None:
    settings = request.app[SERVICE].settings
    if settings.style != "image" or not (image := settings.current_bg_image(snapshot=snapshot)):
        return None
    return Path(image).name


def _keep_current(request: web.Request, shown: str | None) -> None:
    """After the set of paintings changed, keep ``shown`` up until the next change."""
    settings = request.app[SERVICE].settings
    period = rotation_period(settings.bg_rotate, settings.interval_min)
    if period and shown and request.app[BACKGROUNDS].path(shown):
        request.app[BACKGROUNDS].set_anchor(shown, period, datetime.now().astimezone())


def _painting(name: str, current: str | None, library, meta: dict, details: dict) -> dict:
    base = f"/api/v1/art/{name}"
    facts = details[name]
    return {
        "id": name,
        **library.info(name, meta),
        "current": name == current,
        "width": facts["width"],
        "height": facts["height"],
        "bytes": facts["bytes"],
        "added": facts["added"],
        "image": f"{base}/image",
        "thumb": f"{base}/thumb?v={facts['version']}",
    }


def _one(request: web.Request, name: str) -> dict:
    library = request.app[BACKGROUNDS]
    names, meta = snapshot = library.snapshot()
    return _painting(name, _current(request, snapshot), library, meta, library.details([name], meta))


def _rotation(request: web.Request, snapshot: tuple[list[str], dict] | None = None) -> dict:
    settings = request.app[SERVICE].settings
    value = settings.bg_rotate
    period = rotation_period(value, settings.interval_min)
    if period is None:
        return {"enabled": False, "every": None, "unit": None, "next_change": None, "next": None}
    unit = next(u for u in ("d", "h", "m") if period % ROTATION_UNITS[u] == 0)
    change = next_change(period, datetime.now().astimezone())
    return {
        "enabled": settings.style == "image",
        "every": period // ROTATION_UNITS[unit],
        "unit": unit,
        "next_change": change.isoformat(timespec="seconds"),
        "next": request.app[BACKGROUNDS].pick(period, change, *(snapshot or ())),
    }


def _folders(request: web.Request, snapshot: tuple[list[str], dict] | None = None) -> dict:
    library = request.app[BACKGROUNDS]
    names, meta = snapshot or library.snapshot()
    return {
        "folders": [{"name": f, "count": len(library.in_folder(f, names, meta))} for f in meta["folders"]],
        "folder": meta["shown"],
    }


async def list_art(request: web.Request) -> web.Response:
    def listing() -> dict:
        library = request.app[BACKGROUNDS]
        names, meta = snapshot = library.snapshot()
        current = _current(request, snapshot)
        details = library.details(names, meta)
        return {
            **_folders(request, snapshot),
            "paintings": [_painting(n, current, library, meta, details) for n in names],
            "current": current,
            "rotation": _rotation(request, snapshot),
            "default_fit": request.app[SERVICE].settings.bg_fit,
            "screen": list(request.app[SERVICE].settings.output_size),
            "trash": library.trash(meta=meta),
            "trash_days": TRASH_DAYS,
        }

    return web.json_response(await asyncio.to_thread(listing))


def _known(request: web.Request) -> str:
    name = request.match_info["id"]
    if request.app[BACKGROUNDS].path(name) is None:
        raise web.HTTPNotFound(text='{"error": "no such painting"}', content_type="application/json")
    return name


async def get_art(request: web.Request) -> web.Response:
    return web.json_response(_one(request, _known(request)))


async def art_file(request: web.Request) -> web.StreamResponse:
    library = request.app[BACKGROUNDS]
    name = request.match_info["id"]
    thumb = request.match_info["kind"] == "thumb"
    path = library.path(name, thumb=thumb)
    if path is None:
        return json_error("no such painting", 404)
    cache = "no-cache"
    if thumb and request.query.get("v") == str(library.thumb_version(name)):
        cache = "private, max-age=31536000, immutable"  # this address is only ever this picture
    return web.FileResponse(path, headers={"Cache-Control": cache})


async def _read_part(part, limit: int) -> bytes:
    data = bytearray()
    while chunk := await part.read_chunk():
        data += chunk
        if len(data) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(data))
    return bytes(data)


async def _read_form(request: web.Request, text: dict[str, str]) -> tuple[str, bytes | None]:
    """The ``file`` part of a multipart request; other named parts fill ``text``."""
    reader = await request.multipart()
    filename, data = "", None
    while part := await reader.next():
        if part.name == "file":
            filename, data = part.filename or "painting", await _read_part(part, MAX_UPLOAD)
        elif part.name in text:
            text[part.name] = (await _read_part(part, 1000)).decode("utf-8", "replace")
    return filename, data


async def check_art(request: web.Request) -> web.Response:
    """Would this file be accepted, and is it here already? Saves nothing."""
    if not request.content_type.startswith("multipart/"):
        return json_error("send multipart/form-data with a 'file' field")
    _, data = await _read_form(request, {})
    if data is None:
        return json_error("expected a 'file' field")

    def check() -> list[dict]:
        return request.app[BACKGROUNDS].look_alikes(open_picture(data))

    try:
        duplicates = await asyncio.to_thread(check)
    except BackgroundError as e:
        return json_error(str(e))
    return web.json_response({"duplicates": duplicates})


async def upload_art(request: web.Request) -> web.Response:
    """Multipart form: ``file`` and optionally ``title``, ``artist``, ``folder``, ``fit``, ``crop``
    and ``zoom``."""
    if not request.content_type.startswith("multipart/"):
        return json_error("send multipart/form-data with a 'file' field")
    text = {"title": "", "artist": "", "folder": "", "fit": "", "crop": "", "zoom": ""}
    filename, data = await _read_form(request, text)
    if data is None:
        return json_error("expected a 'file' field")
    shown = _current(request)
    try:
        library = request.app[BACKGROUNDS]
        text["fit"] = text["fit"] or request.app[SERVICE].settings.bg_fit
        text["crop"] = text["crop"] or CENTER
        text["zoom"] = text["zoom"] or None  # not given: "fit" decides
        name = await asyncio.to_thread(library.add, filename, data, **text)
    except BackgroundError as e:
        return json_error(str(e))
    _keep_current(request, shown)
    log.info("Painting added: %s", name)
    return web.json_response(_one(request, name), status=201)


async def update_art(request: web.Request) -> web.Response:
    name = _known(request)
    body = await _body(request)
    unknown = set(body) - {"title", "artist", "in_rotation", "folder", "fit", "crop", "zoom"}
    if unknown:
        return json_error(f"unknown field {sorted(unknown)[0]!r}")
    for field in ("crop", "zoom"):
        if field in body and type(body[field]) not in (int, float):
            return json_error(f"{field} must be a number from 0 to 1")
    if "in_rotation" in body and not isinstance(body["in_rotation"], bool):
        return json_error("in_rotation must be true or false")
    for field in ("title", "artist", "folder", "fit"):
        if field in body and not isinstance(body[field], str):
            return json_error(f"{field} must be a string")
    library = request.app[BACKGROUNDS]
    service = request.app[SERVICE]
    shown = _current(request)
    try:
        changed = await asyncio.to_thread(library.update, name, **body)
        if changed and name == shown:
            # Other paintings are framed when their turn comes.
            await asyncio.to_thread(library.screen_file, library.dir / name, service.settings.output_size)
    except BackgroundError as e:
        return json_error(str(e))
    if "in_rotation" in body or "folder" in body:
        _keep_current(request, shown)
    if changed and name == shown:
        spawn(service.show_now(service.settings))
    return web.json_response(_one(request, name))


# -- folders -----------------------------------------------------------------------------


async def add_folder(request: web.Request) -> web.Response:
    body = await _body(request)
    try:
        request.app[BACKGROUNDS].add_folder(body.get("name"))
    except BackgroundError as e:
        return json_error(str(e))
    return web.json_response(_folders(request), status=201)


def _known_folder(request: web.Request) -> str:
    name = request.match_info["name"]
    if name not in request.app[BACKGROUNDS].folders():
        raise web.HTTPNotFound(text='{"error": "no such folder"}', content_type="application/json")
    return name


async def rename_folder(request: web.Request) -> web.Response:
    old = _known_folder(request)
    body = await _body(request)
    try:
        request.app[BACKGROUNDS].rename_folder(old, body.get("name"))
    except BackgroundError as e:
        return json_error(str(e))
    return web.json_response(_folders(request))


async def delete_folder(request: web.Request) -> web.Response:
    name = _known_folder(request)
    shown = _current(request)
    try:
        request.app[BACKGROUNDS].delete_folder(name)
    except BackgroundError as e:
        return json_error(str(e))
    _keep_current(request, shown)
    return web.json_response(_folders(request))


async def set_folder(request: web.Request) -> web.Response:
    """``{"folder": "Family"}`` puts a folder on the Frame; ``""`` goes back to all paintings."""
    body = await _body(request)
    folder = body.get("folder")
    library = request.app[BACKGROUNDS]
    if not isinstance(folder, str):
        return json_error("folder must be a folder name, or empty for all paintings")
    if folder and folder not in library.folders():
        return json_error("no such folder", 404)
    members = library.in_folder(folder)
    if folder and not members:
        return json_error("that folder has no paintings yet", 409)
    shown = _current(request)
    try:
        library.show_folder(folder)
    except BackgroundError as e:
        return json_error(str(e))
    if shown in members:
        _keep_current(request, shown)
    elif members:
        _, meta = library.snapshot()
        ticked = [n for n in members if library.info(n, meta)["in_rotation"]]
        if error := _put_on_screen(request, (ticked or members)[0]):
            return error
    return web.json_response(_folders(request))


def _save(request: web.Request, changes: dict[str, str]):
    """Change only the listed look settings; callers never pass connection settings or secrets."""
    return request.app[STORE].update(changes)


async def delete_art(request: web.Request) -> web.Response:
    name = _known(request)
    library = request.app[BACKGROUNDS]
    service = request.app[SERVICE]
    selected = request.app[STORE].effective().get("BG_IMAGE", "")
    if selected and Path(selected).name == name:
        # Stay in the folder on the Frame if it has another painting.
        members = library.in_folder(library.shown_folder())
        others = [n for n in members if n != name] + [n for n in library.list() if n != name]
        if not (others and rotation_period(service.settings.bg_rotate, service.settings.interval_min)):
            return json_error("This painting is in use. Show another one first.", 409)
        try:
            service.settings = _save(request, {"BG_IMAGE": others[0]})
        except ConfigError as e:
            return json_error(str(e))
    shown = _current(request)
    library.delete(name)
    _keep_current(request, shown)
    log.info("Painting moved to the trash: %s", name)
    return web.json_response({"status": "deleted"})


# -- trash -------------------------------------------------------------------------------


def _trashed(request: web.Request) -> str:
    name = request.match_info["id"]
    if request.app[BACKGROUNDS].trash_path(name) is None:
        raise web.HTTPNotFound(text='{"error": "not in the trash"}', content_type="application/json")
    return name


async def trash_thumb(request: web.Request) -> web.StreamResponse:
    path = request.app[BACKGROUNDS].trash_path(_trashed(request), thumb=True)
    if path is None:
        return json_error("no picture", 404)
    return web.FileResponse(path, headers={"Cache-Control": "no-cache"})


async def restore_art(request: web.Request) -> web.Response:
    name = _trashed(request)
    shown = _current(request)
    back = request.app[BACKGROUNDS].restore(name)
    _keep_current(request, shown)
    log.info("Painting restored: %s", back)
    return web.json_response(_one(request, back))


async def purge_art(request: web.Request) -> web.Response:
    name = _trashed(request)
    request.app[BACKGROUNDS].purge(name)
    log.info("Painting deleted for good: %s", name)
    return web.json_response({"status": "deleted"})


async def empty_trash(request: web.Request) -> web.Response:
    request.app[BACKGROUNDS].empty_trash()
    log.info("Trash emptied")
    return web.json_response({"status": "emptied"})


def _put_on_screen(request: web.Request, name: str) -> web.Response | None:
    """Select ``name`` and send it to the Frame. Returns an error response if it cannot be saved."""
    try:
        settings = _save(request, {"BG_IMAGE": name, "STYLE": "image"})
    except ConfigError as e:
        return json_error(str(e))
    period = rotation_period(settings.bg_rotate, settings.interval_min)
    if period:
        request.app[BACKGROUNDS].set_anchor(name, period, datetime.now().astimezone())
    spawn(request.app[SERVICE].show_now(settings))
    return None


async def show_art(request: web.Request) -> web.Response:
    """Put a painting on the Frame now; rotation (if on) continues from it."""
    if error := _put_on_screen(request, _known(request)):
        return error
    return web.json_response({"status": "accepted"}, status=202)


async def set_default_fit(request: web.Request) -> web.Response:
    """``{"fit": "fill"}`` or ``{"fit": "whole"}``: how new uploads start. Paintings keep theirs."""
    body = await _body(request)
    if body.get("fit") not in FITS:
        return json_error("fit must be fill or whole")
    try:
        request.app[SERVICE].settings = _save(request, {"BG_FIT": body["fit"]})
    except ConfigError as e:
        return json_error(str(e))
    return web.json_response({"default_fit": body["fit"]})


async def set_rotation(request: web.Request) -> web.Response:
    """``{"enabled": false}`` or ``{"every": 4, "unit": "h"}`` (units: m, h, d)."""
    body = await _body(request)
    if body.get("enabled") is False:
        changes = {"BG_ROTATE": "off", "BG_ROTATE_EVERY": ""}
    else:
        every, unit = body.get("every"), body.get("unit")
        if type(every) is not int or not 1 <= every <= 9999 or unit not in ROTATION_UNITS:
            return json_error("every must be a whole number from 1 to 9999 and unit one of m, h, d")
        if not request.app[BACKGROUNDS].list():
            return json_error("upload a painting first", 409)
        changes = {"BG_ROTATE": "cycle", "BG_ROTATE_EVERY": f"{every}{unit}"}
        if request.app[SERVICE].settings.style != "image":
            library = request.app[BACKGROUNDS]
            first = (library.in_folder(library.shown_folder()) or library.list())[0]
            changes |= {"STYLE": "image", "BG_IMAGE": first}
    try:
        settings = _save(request, changes)
    except ConfigError as e:
        return json_error(str(e))
    request.app[SERVICE].apply_settings(settings)
    return web.json_response(_rotation(request))


# -- draft preview ------------------------------------------------------------------------


async def draft_preview(request: web.Request) -> web.Response:
    """Render a picture and return it. Nothing is saved and the TV is not contacted.

    Optional body: ``{"layout": {...}, "art": "<painting id>"}``. Query: ``width`` (320-3840).
    """
    body = await _body(request)
    service = request.app[SERVICE]
    settings = service.settings
    if not settings.configured:
        return json_error(f"not configured: {settings.not_configured_reason}", 409)
    try:
        width = min(max(int(request.query.get("width", 1920)), 320), 3840)
    except ValueError:
        return json_error("width must be a number")

    layout = body.get("layout")
    if layout is not None:
        if settings.layout != "cards":
            return json_error("layout only applies when the content is cards")
        try:
            layout = normalize(layout)
        except LayoutError as e:
            return json_error(str(e))
        except (ValueError, TypeError, AttributeError, KeyError):
            return json_error("layout does not match the card schema")
    if art := body.get("art"):
        path = request.app[BACKGROUNDS].path(str(art))
        if path is None:
            return json_error("no such painting", 404)
        settings = dataclasses.replace(settings, style="image", bg_image=str(path), bg_rotate="off")

    try:
        image = await service.render_draft(settings, layout)
    except Exception as e:  # noqa: BLE001 - the detail belongs in the log, not the response
        log.warning("Draft preview failed: %s", e)
        return json_error("Rendering failed. See the log for the reason.", 502)
    if image.width > width:
        size = (width, round(image.height * width / image.width))
        image = await asyncio.to_thread(image.resize, size, Image.Resampling.LANCZOS)
    jpeg = await asyncio.to_thread(compose.to_jpeg, image.convert("RGB"), 85)
    return no_store(web.Response(body=jpeg, content_type="image/jpeg"))


def add_routes(router: web.UrlDispatcher, shared: dict) -> None:
    """``shared`` holds handlers the web UI already uses, keyed by name."""
    both, agent = ("agent", "art"), ("agent",)
    routes = [
        ("GET", "/info", info, both),
        ("GET", "/status", shared["status"], agent),
        ("GET", "/art", list_art, both),
        ("POST", "/art", upload_art, both),
        ("POST", "/art/check", check_art, both),
        ("GET", "/trash/{id}/thumb", trash_thumb, both),
        ("POST", "/trash/{id}/restore", restore_art, both),
        ("GET", "/art/{id}", get_art, both),
        ("GET", "/art/{id}/{kind:image|thumb}", art_file, both),
        ("PATCH", "/art/{id}", update_art, both),
        ("DELETE", "/art/{id}", delete_art, both),
        ("POST", "/art/{id}/show", show_art, both),
        ("PUT", "/rotation", set_rotation, both),
        ("POST", "/folders", add_folder, both),
        ("PATCH", "/folders/{name}", rename_folder, both),
        ("DELETE", "/folders/{name}", delete_folder, both),
        ("PUT", "/folder", set_folder, both),
        ("PUT", "/default-fit", set_default_fit, both),
        ("GET", "/cards", shared["get_cards"], agent),
        ("PUT", "/cards", shared["put_cards"], agent),
        ("GET", "/cards/schema", shared["cards_schema"], agent),
        ("GET", "/entities", shared["ha_entities"], agent),
        ("POST", "/preview", draft_preview, agent),
        ("POST", "/refresh", shared["refresh"], agent),
        ("POST", "/artmode", shared["artmode"], agent),
        ("POST", "/cards/show", shared["show_cards"], agent),
        ("POST", "/cards/hide", shared["hide_cards"], agent),
    ]
    for method, path, handler, scopes in routes:
        router.add_route(method, "/api/v1" + path, scoped(handler, *scopes))
    # Not scoped, so no key reaches these: only someone signed in can delete a painting for good.
    router.add_delete("/api/v1/trash/{id}", purge_art)
    router.add_delete("/api/v1/trash", empty_trash)

"""Regression tests: nothing a picture server, a card layout or another website sends gets further
than it should."""

# ruff: noqa: F811 (the client fixture is shared with the API tests)

import asyncio
import io
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from test_api_v1 import _picture, bearer, client, login, upload  # noqa: F401

from frameartdash.auth import LoginThrottle
from frameartdash.cards.store import LayoutError, LayoutStore, normalize
from frameartdash.config import ConfigError, SettingsStore
from frameartdash.ha import HAClient

# -- pictures from elsewhere ----------------------------------------------------------


async def fetch(content_type: str) -> str | None:
    async def picture(request):
        return web.Response(body=_picture(), headers={"Content-Type": content_type})

    app = web.Application()
    app.router.add_get("/pic", picture)
    async with TestServer(app) as server:
        async with HAClient(str(server.make_url("")).rstrip("/"), "token") as ha:
            return await ha.image("/pic")


async def test_picture_type_never_comes_from_the_header_text():
    assert (await fetch("IMAGE/PNG")).startswith("data:image/png;base64,")
    assert (await fetch("image/jpeg; charset=x")).startswith("data:image/jpeg;base64,")
    for hostile in ('image/png" onerror="alert(1)', "image/x-unknown", "text/html"):
        assert await fetch(hostile) is None, hostile


async def test_a_huge_or_mislabelled_picture_from_another_server_is_not_read_whole(monkeypatch):
    monkeypatch.setattr("frameartdash.ha.IMAGE_MAX", 100 * 1024)
    sent = []

    async def big(request):
        resp = web.StreamResponse(headers={"Content-Type": "image/jpeg"})  # no length given
        await resp.prepare(request)
        try:
            for _ in range(200):
                await resp.write(b"x" * 65536)
                sent.append(1)
        except ConnectionResetError:
            pass
        return resp

    async def html(request):
        return web.Response(body=b"x" * 50000, headers={"Content-Type": "text/html"})

    async def sized(request):  # says how big it is: refused before any of it is read
        return web.Response(body=b"x" * (200 * 1024), headers={"Content-Type": "image/jpeg"})

    app = web.Application()
    app.router.add_get("/big", big)
    app.router.add_get("/html", html)
    app.router.add_get("/sized", sized)
    async with TestServer(app) as server:
        async with HAClient(str(server.make_url("")).rstrip("/"), "token") as ha:
            assert await ha.image("/big") is None
            assert len(sent) < 50  # stopped far short of the 200 chunks the server had ready
            assert await ha.image("/html") is None
            assert await ha.image("/sized") is None


async def test_the_older_background_upload_has_the_same_size_limit(client, monkeypatch):
    await login(client)
    monkeypatch.setattr("frameartdash.api_v1.MAX_UPLOAD", 100)
    resp = await client.post("/api/backgrounds", data={"file": io.BytesIO(_picture())})
    assert resp.status == 413


def test_basic_auth_and_extra_headers_go_to_the_target_only():
    import asyncio as aio

    from frameartdash import render
    from frameartdash.config import Settings

    s = Settings.from_env(
        {
            "TARGET_URL": "https://Dash.example:8443/page?x=1",
            "BASIC_AUTH": "user:pw",
            "EXTRA_HEADERS": '{"X-Api-Key": "k"}',
        }
    )
    assert render.context_credentials(s) == {
        "username": "user",
        "password": "pw",
        "origin": "https://dash.example:8443",
    }
    assert render._origin("https://u:p@Dash.example:8443/x") == "https://dash.example:8443"
    assert render._origin("file:///etc/passwd") is None

    routed = []

    class Request:
        def __init__(self, url):
            self.url, self.headers = url, {"accept": "*/*"}

    class Route:
        def __init__(self, url):
            self.request, self.sent = Request(url), "not sent"

        async def continue_(self, headers=None):
            self.sent = headers

    class Context:
        async def route(self, pattern, handler):
            routed.append((pattern, handler))

    async def run():
        await render.send_headers_to_target_only(Context(), s)
        handler = routed[0][1]
        own, other, lookalike = (
            Route("https://dash.example:8443/api"),
            Route("https://cdn.example/lib.js"),
            Route("https://dash.example:9443/x"),
        )
        for route in (own, other, lookalike):
            await handler(route)
        assert own.sent == {"accept": "*/*", "x-api-key": "k"}
        assert other.sent is None and lookalike.sent is None  # continued untouched

    aio.run(run())
    plain = Settings.from_env({"TARGET_URL": "https://dash.example/"})
    assert render.context_credentials(plain) is None


async def test_card_page_forbids_script(client):
    await login(client)
    resp = await client.get("/canvas.html")
    assert "default-src 'none'" in resp.headers["Content-Security-Policy"]


# -- backgrounds ----------------------------------------------------------------------


async def test_background_must_be_an_uploaded_painting(client):
    await login(client)
    name = (await upload(client, bearer(client, "art")))["id"]
    for bad in ("../settings.json", "/etc/passwd", "..", "nothing.jpg", str(client.tmp / "keys.json")):
        resp = await client.put("/api/settings", json={"values": {"STYLE": "image", "BG_IMAGE": bad}})
        assert resp.status == 400, bad
    resp = await client.put("/api/settings", json={"values": {"STYLE": "image", "BG_IMAGE": name}})
    assert resp.status == 200


def test_stored_path_outside_the_paintings_is_ignored(tmp_path):
    store = SettingsStore({"DATA_DIR": str(tmp_path)})
    for bad in ("../settings.json", "/etc/passwd", ".."):
        store.path.write_text(json.dumps({"BG_IMAGE": bad}))
        assert store.load().bg_image == "", bad


def test_environment_may_still_name_any_file(tmp_path):
    store = SettingsStore({"DATA_DIR": str(tmp_path), "STYLE": "image", "BG_IMAGE": "/srv/wall.jpg"})
    assert store.load().bg_image == "/srv/wall.jpg"
    # The web UI sends every value back when it saves; the unchanged one is accepted.
    assert store.update({"BG_IMAGE": "/srv/wall.jpg"}).bg_image == "/srv/wall.jpg"
    with pytest.raises(ConfigError):
        store.update({"BG_IMAGE": "/srv/other.jpg"})


def test_address_without_a_host_is_refused(tmp_path):
    store = SettingsStore({"DATA_DIR": str(tmp_path)})
    store.update({"TARGET_URL": "http://good.example/x", "BASIC_AUTH": "u:p"})
    with pytest.raises(ConfigError):
        store.update({"TARGET_URL": "http:127.0.0.1:1/x"})
    store.update({"HA_URL": "http://ha.example", "HA_TOKEN": "t"})
    with pytest.raises(ConfigError):
        store.update({"HA_URL": "http:127.0.0.1:1"})


# -- card layouts ---------------------------------------------------------------------


def card(type_: str, **options) -> dict:
    return {"cards": [{"type": type_, "options": options}]}


@pytest.mark.parametrize(
    "bad",
    ["../states?x=1#", "../../local/secret.png", "sensor.a/../b", "sensor.a?x", "Sensor.A", "sensor"],
)
def test_only_entity_ids_are_entities(bad):
    for layout in (card("camera", entity=bad), card("calendar", entities=[bad])):
        with pytest.raises(LayoutError):
            normalize(layout)
    repaired = normalize(card("calendar", entities=[bad, "calendar.home"]), strict=False)
    assert repaired["cards"][0]["options"]["entities"] == ["calendar.home"]


def test_one_bad_stored_value_does_not_empty_the_layout(tmp_path):
    path = tmp_path / "cards.json"
    path.write_text('{"cards": [{"type": "camera", "options": {"entity": "../x"}}, {"type": "date"}]}')
    cards = LayoutStore(path).load()["cards"]
    assert [c["type"] for c in cards] == ["camera", "date"] and cards[0]["options"]["entity"] == ""


def test_numbers_and_sizes_are_bounded():
    out = normalize(
        {"cards": [{"type": "value", "x": float("nan"), "w": float("inf"), "options": {"decimals": 1e8}}]}
    )
    assert out["cards"][0]["options"]["decimals"] == 6
    json.dumps(out, allow_nan=False)
    for bad in (
        card("value", decimals="1e999"),
        card("text", text="x" * 10_001),
        card("entities", entities=[f"sensor.s{i}" for i in range(101)]),
        {"cards": [{"type": "date"}] * 101},
    ):
        with pytest.raises(LayoutError):
            normalize(bad)


# -- the web session -----------------------------------------------------------------


async def test_other_sites_cannot_use_the_session(client):
    await login(client)
    own = f"http://{client.host}:{client.port}"
    body = {"name": "x", "scope": "agent"}
    for origin in ("http://evil.example", f"http://{client.host}:1", "null"):
        resp = await client.post("/api/keys", json=body, headers={"Origin": origin})
        assert resp.status == 403, origin
    assert (await client.post("/api/keys", json=body, headers={"Origin": own})).status == 201
    proxied = {"Origin": "https://art.example", "X-Forwarded-Host": "art.example"}
    assert (await client.post("/api/keys", json=body, headers=proxied)).status == 201


async def test_failed_sign_ins_are_limited(client):
    async def attempt(password):
        resp = await client.post("/login", data={"password": password}, allow_redirects=False)
        return resp.headers["Location"]

    results = await asyncio.gather(*(attempt("no") for _ in range(25)))
    assert results.count("/login?error=1") == 10 and results.count("/login?error=wait") == 15
    assert await attempt("s3cret") == "/login?error=wait"


def test_sign_in_limit_expires():
    now = [0.0]
    throttle = LoginThrottle(clock=lambda: now[0])
    for _ in range(10):
        throttle.failed("a")
    assert throttle.blocked("a") and not throttle.blocked("b")
    now[0] = throttle.WINDOW + 1
    assert not throttle.blocked("a")


async def test_odd_bytes_in_a_cookie_are_just_not_a_login(client):
    resp = await client.get("/api/status", headers={"Cookie": "fad_session=1.\u00e9"})
    assert resp.status == 401


# -- what keys can learn --------------------------------------------------------------


async def test_keys_see_why_a_run_failed_without_any_credentials(client):
    from frameartdash.service import CycleResult

    client.service.history.save_preview(b"j", b"p", {"url": "http://ha.example/dash?token=abc", "seconds": 1})
    reason = "http://me:hunter2@ha.example:8123/dash?token=s3cr3t#frag returned HTTP 500; 192.0.2.7 too"
    client.service.last_result = CycleResult("error", reason=reason)
    text = await (await client.get("/api/v1/status", headers=bearer(client, "agent"))).text()
    body = json.loads(text)
    assert body["last_result"]["reason"] == "http://ha.example:8123/dash returned HTTP 500; 192.0.2.7 too"
    assert "url" not in body["preview"]
    for secret in ("hunter2", "s3cr3t", "abc"):
        assert secret not in text, secret

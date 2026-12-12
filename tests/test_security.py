"""Regression tests: nothing a picture server, a card layout or another website sends gets further
than it should."""

# ruff: noqa: F811 (the client fixture is shared with the API tests)

import asyncio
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

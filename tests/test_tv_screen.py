"""The TV's own Art Mode settings: read, change one, and what the web page may ask for."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest
from test_web import client, login  # noqa: F401 - client is a fixture

from frameartdash import frame as frame_mod, service as service_mod
from frameartdash.config import SettingsStore
from frameartdash.service import Service
from frameartdash.web import KEYS

# As a 2025 Frame (art API 6.0) answers, everything as text.
ITEMS = [
    {"item": "brightness", "value": "3", "min": "0", "max": "10"},
    {"item": "color_temperature", "value": "0", "min": "-5", "max": "5"},
    {"item": "motion_sensitivity", "value": "2", "min": "1", "max": "3"},
    {"item": "motion_timer", "value": "off", "valid_values": '[\n "off",\n "5",\n "15"\n]'},
    {"item": "brightness_sensor_setting", "value": "on"},
]


class FakeTV:
    def __init__(self, items=ITEMS, slideshow="off", mode=0) -> None:
        self.items, self.slideshow, self.mode = items, slideshow, mode
        self.sent: list[tuple] = []

    async def get_artmode_settings(self):
        if self.items is None:
            raise RuntimeError("no such request")
        return self.items

    async def get_slideshow_status(self):
        if self.slideshow is None:
            raise RuntimeError("no such request")
        return {"value": self.slideshow}

    async def get_art_picture_mode(self):
        return self.mode

    async def set_brightness(self, value):
        self.sent.append(("set_brightness", value))

    async def set_motion_timer(self, value):
        self.sent.append(("set_motion_timer", value))

    async def set_brightness_sensor_setting(self, value):
        self.sent.append(("set_brightness_sensor_setting", value))

    async def set_slideshow_status(self, duration):
        self.sent.append(("set_slideshow_status", duration))

    async def set_art_picture_mode(self, mode):
        self.sent.append(("set_art_picture_mode", mode))


def _frame(tv: FakeTV, settings, power="art") -> frame_mod.Frame:
    frame = frame_mod.Frame(settings)
    frame._tv = tv

    async def power_state():
        return power

    frame.power_state = power_state
    return frame


def _service(tmp_path, tv: FakeTV, power="art", **env) -> Service:
    store = SettingsStore({"DATA_DIR": str(tmp_path), "FRAME_HOST": "192.0.2.10", **env})

    @asynccontextmanager
    async def factory(settings):
        yield _frame(tv, settings, power)

    return Service(store.load(), frame_factory=factory)


async def test_reads_what_the_tv_reports(tmp_path):
    result = await _service(tmp_path, FakeTV(slideshow="15", mode=1)).tv_screen()
    assert result == {
        "status": "ok",
        "screen": {
            "brightness": {"value": 3, "min": 0, "max": 10},
            "color_temperature": {"value": 0, "min": -5, "max": 5},
            "motion_sensitivity": {"value": 2, "min": 1, "max": 3},
            "motion_timer": {"value": "off", "options": ["off", "5", "15"]},
            "light_sensor": True,
            "slideshow": True,
            "picture_mode": "photo",
        },
    }


async def test_leaves_out_what_an_older_tv_does_not_report(tmp_path):
    result = await _service(tmp_path, FakeTV(items=ITEMS[:1], slideshow=None)).tv_screen()
    assert result["screen"] == {"brightness": {"value": 3, "min": 0, "max": 10}, "picture_mode": "art"}


async def test_a_tv_that_answers_nothing_is_an_error(tmp_path):
    # A failed picture mode read says "art", which must not count as an answer.
    result = await _service(tmp_path, FakeTV(items=None, slideshow=None)).tv_screen()
    assert result == {"status": "error", "error": "no such request"}


async def test_reading_changes_nothing(tmp_path):
    tv = FakeTV(slideshow="15", mode=1)
    await _service(tmp_path, tv).tv_screen()
    assert tv.sent == []


@pytest.mark.parametrize(
    ("change", "sent"),
    [
        (("brightness", 7), ("set_brightness", 7)),
        (("motion_timer", "15"), ("set_motion_timer", "15")),
        (("light_sensor", False), ("set_brightness_sensor_setting", False)),
        (("slideshow", False), ("set_slideshow_status", 0)),
        (("picture_mode", "art"), ("set_art_picture_mode", 0)),
    ],
)
async def test_sends_one_change(tmp_path, change, sent):
    tv = FakeTV()
    assert (await _service(tmp_path, tv).tv_screen(change))["status"] == "ok"
    assert tv.sent == [sent]


async def test_a_tv_that_is_off_or_test_mode_is_left_alone(tmp_path):
    tv = FakeTV()
    off = await _service(tmp_path, tv, power="standby").tv_screen(("brightness", 7))
    assert off == {"status": "tv_off", "power": "standby"}
    test_mode = await _service(tmp_path, tv, DRY_RUN="true").tv_screen(("brightness", 7))
    assert test_mode == {"status": "test_mode"}
    assert tv.sent == []


async def test_web_routes_need_a_sign_in_and_take_only_offered_changes(client):  # noqa: F811
    assert (await client.get("/api/tv/screen")).status == 401
    change = {"name": "brightness", "value": 5}
    assert (await client.put("/api/tv/screen", json=change)).status == 401
    # No API key reaches the TV's settings, not even an agent key.
    _, agent_key = client.server.app[KEYS].create("test agent", "agent")
    for token in (client.auth.api_key, agent_key):
        headers = {"Authorization": f"Bearer {token}"}
        for path in ("/api/tv/screen", "/api/v1/tv/screen"):
            assert (await client.put(path, json=change, headers=headers)).status == 401

    await login(client)
    assert await (await client.get("/api/tv/screen")).json() == {"status": "not_configured"}
    resp = await client.put("/api/tv/screen", json=change, headers={"Origin": "http://elsewhere.test"})
    assert resp.status == 403
    for bad in (
        {"name": "slideshow", "value": True},
        {"name": "picture_mode", "value": "photo"},
        {"name": "brightness", "value": "5"},
        {"name": "brightness", "value": True},
        {"name": "motion_timer", "value": "soon"},
        {"name": "artmode", "value": "off"},
        {"name": ["brightness"], "value": 5},
        {"value": 5},
        [],
    ):
        assert (await client.put("/api/tv/screen", json=bad)).status == 400, bad


async def test_a_tv_waiting_for_allow_says_so_in_the_box_and_in_the_last_run(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "FRAME_HOST": "192.0.2.10", "TARGET_URL": "http://example.test/"}
    store = SettingsStore(env)

    @asynccontextmanager
    async def factory(settings):
        raise frame_mod.FrameNotAllowed(frame_mod.NOT_ANSWERED)
        yield

    service = Service(store.load(), frame_factory=factory)
    service.preview_pending = False
    assert await service.tv_screen() == {"status": "not_allowed", "error": frame_mod.NOT_ANSWERED}
    result = await service.run_cycle(force=True)
    assert (result.status, result.reason) == ("skipped", frame_mod.NOT_ANSWERED)


async def test_reading_the_tv_waits_for_an_upload(tmp_path, monkeypatch):
    service = _service(tmp_path, FakeTV())
    async with service.tv_lock:  # as while a picture is uploading
        read = asyncio.create_task(service.tv_screen())
        await asyncio.sleep(0.05)
        assert not read.done()
    assert (await read)["status"] == "ok"

    monkeypatch.setattr(service_mod, "TV_TURN_S", 0.05)
    async with service.tv_lock:
        assert (await service.tv_screen())["status"] == "busy"


@pytest.mark.parametrize(("name", "value"), [("artmode", "off"), ("slideshow", True), ("brightness", "3")])
async def test_the_tv_module_itself_refuses_what_is_not_offered(name, value):
    frame = frame_mod.Frame.__new__(frame_mod.Frame)  # not connected: the check comes first
    with pytest.raises(ValueError):
        await frame.set_screen(name, value)


async def test_an_unpaired_tv_is_named_on_the_page_and_left_alone(client):  # noqa: F811
    """With the real TV module and an address no TV has: nothing may be connected to."""
    await login(client)
    client.service.settings = client.store.update({"FRAME_HOST": "192.0.2.10"})
    client.service.frame_factory = frame_mod.connect
    for path, key in (("/api/tv", "power"), ("/api/tv/screen", "status")):
        body = await (await client.get(path)).json()
        assert body[key] in ("not paired", "not_paired") and "Start pairing" in body["error"]
    resp = await client.post("/artmode", headers={"Authorization": f"Bearer {client.auth.api_key}"})
    assert (resp.status, (await resp.json())["status"]) == (409, "not_paired")

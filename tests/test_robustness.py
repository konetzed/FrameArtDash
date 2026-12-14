"""Bad stored data and odd requests must give clear answers, and listing must stay cheap."""

# The fixtures come from test_api_v1.
# ruff: noqa: F811

import asyncio
import dataclasses
import json
import os
import struct
import zlib

import pytest
from aiohttp import FormData
from test_api_v1 import _picture, bearer, client, login, upload  # noqa: F401

from frameartdash.backgrounds import Backgrounds
from frameartdash.cards.store import LayoutStore, normalize
from frameartdash.config import ConfigError, Settings, SettingsStore
from frameartdash.files import atomic_write
from frameartdash.service import CycleResult, Service


def _bomb() -> bytes:
    """A tiny PNG that claims 20000 x 20000 pixels."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 20000, 20000, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", b"") + chunk(b"IEND", b"")


async def test_listing_reads_the_metadata_a_fixed_number_of_times(client, monkeypatch):
    headers = bearer(client, "art")
    for i in range(6):
        await upload(client, headers, f"p{i}.jpg")
    await client.post("/api/v1/folders", json={"name": "A"}, headers=headers)
    await client.delete("/api/v1/art/p5.jpg", headers=headers)
    reads = []
    original = Backgrounds._meta
    monkeypatch.setattr(Backgrounds, "_meta", lambda self: reads.append(1) or original(self))
    body = await (await client.get("/api/v1/art", headers=headers)).json()
    assert len(body["paintings"]) == 5 and len(body["trash"]) == 1
    assert len(reads) <= 3


async def test_older_paintings_get_their_size_and_signature_filled_in(client):
    headers = bearer(client, "art")
    art = await upload(client, headers, "old.jpg")
    meta_file = client.tmp / "backgrounds" / "art.json"
    meta = json.loads(meta_file.read_text())
    for field in ("width", "height", "sig"):
        del meta["paintings"][art["id"]][field]
    meta_file.write_text(json.dumps(meta))

    listed = (await (await client.get("/api/v1/art", headers=headers)).json())["paintings"][0]
    assert (listed["width"], listed["height"]) == (art["width"], art["height"])
    form = FormData()
    form.add_field("file", _picture(), filename="again.jpg", content_type="image/jpeg")
    check = await (await client.post("/api/v1/art/check", data=form, headers=headers)).json()
    assert [d["id"] for d in check["duplicates"]] == [art["id"]]
    assert {"width", "height", "sig"} <= set(json.loads(meta_file.read_text())["paintings"][art["id"]])


async def test_thumbnail_addresses_change_with_the_picture(client):
    headers = bearer(client, "art")
    art = await upload(client, headers, "t.jpg")
    resp = await client.get(art["thumb"], headers=headers)
    assert "immutable" in resp.headers["Cache-Control"]
    await asyncio.sleep(0.02)
    changed = await (
        await client.patch(f"/api/v1/art/{art['id']}", json={"fit": "whole"}, headers=headers)
    ).json()
    assert changed["thumb"] != art["thumb"]
    stale = await client.get(art["thumb"], headers=headers)
    assert stale.headers["Cache-Control"] == "no-cache"


async def test_decompression_bomb_is_refused(client):
    headers = bearer(client, "art")
    for url in ("/api/v1/art", "/api/v1/art/check"):
        form = FormData()
        form.add_field("file", _bomb(), filename="b.png", content_type="image/png")
        resp = await client.post(url, data=form, headers=headers)
        assert resp.status == 400 and "8K" in (await resp.json())["error"], url


async def test_uploads_at_once_keep_their_own_files(tmp_path):
    library = Backgrounds(tmp_path)
    data = _picture()
    names = await asyncio.gather(*(asyncio.to_thread(library.add, "same.jpg", data) for _ in range(8)))
    assert len(set(names)) == 8 and len(library.list()) == 8
    assert not list(tmp_path.glob("*.tmp"))


async def test_odd_values_get_a_400(client):
    headers = bearer(client, "art")
    art = await upload(client, headers, "o.jpg")
    for body in ({"title": 5}, {"artist": ["x"]}):
        resp = await client.patch(f"/api/v1/art/{art['id']}", json=body, headers=headers)
        assert resp.status == 400, body
    assert (await client.post("/api/v1/folders", json={"name": 5}, headers=headers)).status == 400

    await login(client)
    for body in ([], {"clear": 5}, {"values": {"INTERVAL_MIN": "inf"}}):
        assert (await client.put("/api/settings", json=body)).status == 400, body


@pytest.mark.parametrize(
    "changes",
    [
        {"DEVICE_SCALE": "nan"},
        {"OUTPUT_SIZE": "99999x99999"},
        {"BG_GRADIENT": "red;} body{display:none"},
    ],
)
def test_settings_refuse_what_could_only_fail_later(tmp_path, changes):
    store = SettingsStore({"DATA_DIR": str(tmp_path)})
    with pytest.raises(ConfigError):
        store.update(changes)
    assert not store.path.exists()


def test_settings_file_stays_private(tmp_path):
    store = SettingsStore({"DATA_DIR": str(tmp_path)})
    store.update({"BG_GRADIENT": "#123456, navy", "OUTPUT_SIZE": "3840x2160"})
    assert store.path.stat().st_mode & 0o777 == 0o600


def test_unreadable_cards_file_is_reported_not_fatal(tmp_path, caplog):
    path = tmp_path / "cards.json"
    for text in ("[1, 2]", "{broken", '{"cards": 5}'):
        path.write_text(text)
        caplog.clear()
        assert LayoutStore(path).load()["cards"] == []
        assert "cards.json" in caplog.text, text


def test_graph_hours_stop_at_a_week():
    layout = normalize({"cards": [{"type": "graph", "options": {"hours": 720}}]})
    assert layout["cards"][0]["options"]["hours"] == 168


async def test_many_show_requests_queue_one_cycle(tmp_path, monkeypatch):
    settings = Settings.from_env({"DATA_DIR": str(tmp_path)})
    service = Service(settings, renderer=None, card_renderer=None, frame_factory=None)
    ran = []

    async def cycle(force, upload):
        ran.append(service.settings)
        return CycleResult("skipped", reason="test")

    monkeypatch.setattr(service, "_cycle", cycle)
    async with service.lock:  # a render is in progress
        asked = [dataclasses.replace(settings, jpeg_quality=50 + i) for i in range(30)]
        tasks = [asyncio.create_task(service.show_now(s)) for s in asked]
        await asyncio.sleep(0)
    await asyncio.gather(*tasks)
    assert ran == [asked[-1]]
    await service.show_now(settings)  # and the next request runs again
    assert len(ran) == 2


async def test_one_painting_is_looked_up_without_scanning_them_all(client, monkeypatch):
    headers = bearer(client, "art")
    for i in range(6):
        art = await upload(client, headers, f"s{i}.jpg")
    await client.put("/api/v1/rotation", json={"every": 4, "unit": "h"}, headers=headers)
    scans, reads = [], []
    listing, meta = Backgrounds.list, Backgrounds._meta
    monkeypatch.setattr(Backgrounds, "list", lambda self: scans.append(1) or listing(self))
    monkeypatch.setattr(Backgrounds, "_meta", lambda self: reads.append(1) or meta(self))

    assert (await client.get(art["thumb"], headers=headers)).status == 200
    assert scans == [] and reads == []

    resp = await client.patch(f"/api/v1/art/{art['id']}", json={"title": "New"}, headers=headers)
    assert resp.status == 200
    assert len(scans) <= 2 and len(reads) <= 4


def test_only_paintings_are_found_by_name(tmp_path):
    library = Backgrounds(tmp_path)
    name = library.add("a.jpg", _picture())
    assert library.path(name) == tmp_path / name
    for other in ("a.thumb.jpg", "art.json", "../a.jpg", f"./{name}", str(tmp_path / name), ""):
        assert library.path(other) is None, other


def test_an_unreadable_art_json_is_kept_when_something_is_saved(tmp_path):
    library = Backgrounds(tmp_path)
    name = library.add("a.jpg", _picture(), title="Keep this title")
    meta_file = tmp_path / "art.json"
    broken = meta_file.read_text().rstrip().removesuffix("}")
    meta_file.write_text(broken)

    assert library.list() == [name]
    library.details(*library.snapshot())  # listing leaves the file alone
    assert meta_file.read_text() == broken

    library.update(name, in_rotation=False)
    assert (tmp_path / "art.json.bad").read_text() == broken
    assert json.loads(meta_file.read_text())["paintings"][name] == {"in_rotation": False}


def test_trashed_paintings_survive_an_unreadable_art_json(tmp_path):
    library = Backgrounds(tmp_path)
    binned = library.add("a.jpg", _picture(), title="Binned")
    other = library.add("b.jpg", _picture())
    library.delete(binned)
    (tmp_path / "art.json").write_text("{")

    library.update(other, in_rotation=False)  # the first save starts a new record
    assert [item["id"] for item in library.trash()] == [binned]
    assert library.restore(binned) == binned


def test_capture_size_is_limited_as_a_whole(tmp_path):
    store = SettingsStore({"DATA_DIR": str(tmp_path)})
    store.update({"DEVICE_SCALE": "2"})
    for changes in ({"DEVICE_SCALE": "8"}, {"VIEWPORT": "7680x4320"}):
        with pytest.raises(ConfigError, match="8K"):
            store.update(changes)


def test_written_files_follow_the_umask(tmp_path):
    old = os.umask(0o077)
    try:
        atomic_write(tmp_path / "plain", "x")
        atomic_write(tmp_path / "shared", "x", mode=0o644)
    finally:
        os.umask(old)
    assert (tmp_path / "plain").stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "shared").stat().st_mode & 0o777 == 0o644

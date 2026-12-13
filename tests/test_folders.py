"""Painting folders and showing a painting whole on a soft border."""

# The fixtures come from test_api_v1.
# ruff: noqa: F811

from datetime import datetime
from pathlib import Path

from PIL import Image
from test_api_v1 import _picture, bearer, client, login, upload  # noqa: F401

from frameartdash import compose
from frameartdash.backgrounds import Backgrounds
from frameartdash.config import Settings

NOW = datetime(2026, 1, 1, 12, 0).astimezone()


def _library(tmp_path) -> Backgrounds:
    return Backgrounds(tmp_path / "backgrounds")


def _portrait(tmp_path, fit="whole") -> tuple[Backgrounds, str]:
    library = _library(tmp_path)
    return library, library.add("tall.png", _picture((200, 0, 0), (300, 600), "PNG"), fit=fit)


def test_whole_picture_keeps_all_of_it_and_fill_crops(tmp_path):
    library, name = _portrait(tmp_path)
    framed = library.screen_file(library.dir / name, (640, 360))
    assert framed != library.dir / name
    with Image.open(framed) as img:
        assert img.size == (640, 360)
        middle, side = img.getpixel((320, 180)), img.getpixel((20, 180))
        # The picture runs the full height in the middle; the border is a darker copy.
        assert middle[0] > 180 and 70 < side[0] < 140
    with Image.open(library.path(name, thumb=True)) as thumb:
        assert thumb.getpixel((5, 90))[0] < 140
    assert library.list() == [name]  # the framed copy is not a painting of its own

    library.update(name, fit="fill")
    assert library.screen_file(library.dir / name, (640, 360)) == library.dir / name
    with Image.open(library.path(name, thumb=True)) as thumb:
        assert thumb.getpixel((5, 90))[0] > 180
    with Image.open(library.dir / name) as original:
        assert original.size == (300, 600)

    library.delete(name)
    library.purge(name)
    assert list(library.dir.rglob("*.jpg")) == []


def test_the_rendered_picture_uses_the_framing(tmp_path):
    library, name = _portrait(tmp_path)
    env = {"DATA_DIR": str(tmp_path), "STYLE": "image", "BG_IMAGE": name, "OUTPUT_SIZE": "640x360"}
    settings = Settings.from_env(env)
    assert Path(settings.screen_bg_image()).parent.name == "framed"
    picture = compose._background(Image.new("RGB", (64, 36)), settings)
    assert picture.getpixel((20, 180))[0] < 140 < picture.getpixel((320, 180))[0]


def test_rotation_stays_in_the_folder_on_the_frame(tmp_path):
    library = _library(tmp_path)
    library.add_folder("Family")
    names = [
        library.add(f"{n}.jpg", _picture(size=(16, 9)), folder=f)
        for n, f in (("a", ""), ("b", "Family"), ("c", "Family"))
    ]
    library.show_folder("Family")
    hour = 3600
    seen = {library.pick(hour, NOW.replace(hour=h)) for h in range(6)}
    assert seen == set(names[1:])

    library.rename_folder("Family", "Kids")
    assert library.shown_folder() == "Kids" and library.in_folder("Kids") == names[1:]
    for name in names[1:]:
        library.update(name, folder="")  # emptied: fall back to everything rather than nothing
    assert {library.pick(hour, NOW.replace(hour=h)) for h in range(6)} == set(names)

    library.delete_folder("Kids")
    assert library.folders() == [] and library.shown_folder() == "" and library.list() == names


async def test_folders_through_the_api(client):
    headers = bearer(client, "art")

    async def add(name):
        return await client.post("/api/v1/folders", json={"name": name}, headers=headers)

    assert (await add("Family")).status == 201
    for bad in ("family", "", "..", "a/b", "x" * 41):
        assert (await add(bad)).status == 400, bad

    plain = await upload(client, headers, "plain.jpg")
    assert plain["folder"] == "" and plain["fit"] == "fill"
    resp = await client.put("/api/v1/folder", json={"folder": "Family"}, headers=headers)
    assert resp.status == 409  # empty
    photo = await upload(client, headers, "photo.jpg", folder="Family", fit="whole")
    assert photo["folder"] == "Family" and photo["fit"] == "whole"

    resp = await client.put("/api/v1/folder", json={"folder": "Family"}, headers=headers)
    body = await resp.json()
    assert resp.status == 200 and body["folder"] == "Family"
    assert body["folders"] == [{"name": "Family", "count": 1}]
    listing = await (await client.get("/api/v1/art", headers=headers)).json()
    assert listing["folder"] == "Family" and listing["current"] == photo["id"]
    assert client.store.effective()["BG_IMAGE"] == photo["id"]

    # Changing the framing of the picture on screen sends it again.
    before = len(client.shown)
    resp = await client.patch(f"/api/v1/art/{photo['id']}", json={"fit": "fill"}, headers=headers)
    assert resp.status == 200
    await client.get("/api/v1/art", headers=headers)
    assert len(client.shown) == before + 1

    for bad in ({"fit": "stretch"}, {"folder": "Nope"}, {"folder": 3}):
        resp = await client.patch(f"/api/v1/art/{photo['id']}", json=bad, headers=headers)
        assert resp.status == 400, bad

    resp = await client.patch("/api/v1/folders/Family", json={"name": "Our kids"}, headers=headers)
    assert (await resp.json())["folder"] == "Our kids"
    resp = await client.delete("/api/v1/folders/Our%20kids", headers=headers)
    assert await resp.json() == {"folders": [], "folder": ""}
    assert (await client.delete("/api/v1/folders/Nope", headers=headers)).status == 404


async def test_editor_canvas_picture_follows_the_fit(client):
    await login(client)
    art = await upload(client, {})
    await client.patch(f"/api/v1/art/{art['id']}", json={"fit": "whole"})
    resp = await client.get(f"/api/backgrounds/{art['id']}?fit=whole")
    assert resp.status == 200 and len(await resp.read()) > 0
    assert (client.tmp / "backgrounds" / "framed" / art["id"]).is_file()


async def test_new_uploads_fill_the_screen_unless_the_default_is_changed(client):
    headers = bearer(client, "art")
    first = await upload(client, headers, "first.jpg")
    assert first["fit"] == "fill"
    resp = await client.put("/api/v1/default-fit", json={"fit": "stretch"}, headers=headers)
    assert resp.status == 400
    resp = await client.put("/api/v1/default-fit", json={"fit": "whole"}, headers=headers)
    assert resp.status == 200
    listing = await (await client.get("/api/v1/art", headers=headers)).json()
    assert listing["default_fit"] == "whole"
    assert (await upload(client, headers, "second.jpg"))["fit"] == "whole"
    assert (await upload(client, headers, "third.jpg", fit="fill"))["fit"] == "fill"
    # Paintings already there keep what they have.
    listing = await (await client.get("/api/v1/art", headers=headers)).json()
    assert {p["id"]: p["fit"] for p in listing["paintings"]}[first["id"]] == "fill"

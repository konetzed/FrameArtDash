"""Crop position, the trash, look-alike pictures and the supported formats."""

# The fixtures come from test_api_v1.
# ruff: noqa: F811

import io
from datetime import datetime, timedelta

import pytest
from aiohttp import FormData
from PIL import Image, ImageCms, ImageDraw, JpegImagePlugin
from test_api_v1 import _picture, bearer, client, login, upload  # noqa: F401

from frameartdash.backgrounds import TRASH_DAYS, Backgrounds


def _scene(seed: int = 0, size=(600, 900), fmt="JPEG", quality=90) -> bytes:
    """A picture with enough shapes to tell it apart from another one."""
    img = Image.new("RGB", (600, 900), (30 + seed * 90, 60, 120))
    draw = ImageDraw.Draw(img)
    for i in range(12):
        x, y = (i * 97 + seed * 211) % 500, (i * 173 + seed * 131) % 800
        draw.ellipse(
            (x, y, x + 110, y + 90), fill=((i * 53) % 255, (i * 91 + seed * 80) % 255, (i * 31) % 255)
        )
    buf = io.BytesIO()
    img.resize(size).save(buf, fmt, **({"quality": quality} if fmt == "JPEG" else {}))
    return buf.getvalue()


def _halves() -> bytes:
    img = Image.new("RGB", (400, 800), (200, 0, 0))
    ImageDraw.Draw(img).rectangle((0, 400, 399, 799), fill=(0, 0, 200))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def test_crop_position_chooses_what_a_filled_screen_keeps(tmp_path):
    library = Backgrounds(tmp_path)
    name = library.add("tall.png", _halves())
    assert library.screen_file(tmp_path / name, (640, 360)) == tmp_path / name  # centered: as before

    for crop, channel in ((0, 0), (1, 2)):
        library.update(name, crop=crop)
        with Image.open(library.screen_file(tmp_path / name, (640, 360))) as img:
            assert img.size == (640, 360) and img.getpixel((320, 180))[channel] > 150
        with Image.open(library.path(name, thumb=True)) as thumb:
            assert thumb.getpixel((160, 90))[channel] > 150


def test_deleted_paintings_can_be_restored_until_they_expire(tmp_path):
    library = Backgrounds(tmp_path)
    library.add_folder("Family")
    name = library.add("a.jpg", _picture(size=(16, 9)), title="Keep me", folder="Family")
    now = datetime.now().astimezone()

    assert library.delete(name, now) and library.list() == []
    (item,) = library.trash(now)
    assert item["id"] == name and item["title"] == "Keep me" and item["days_left"] == TRASH_DAYS
    other = library.add("a.jpg", _picture(size=(16, 9)))
    assert other != name  # the trashed file keeps its name

    assert library.restore(name) == name
    assert library.info(name)["title"] == "Keep me" and library.info(name)["folder"] == "Family"
    assert library.trash() == []

    library.delete(name, now)
    library.expire_trash(now + timedelta(days=TRASH_DAYS - 1))
    assert len(library.trash()) == 1
    library.expire_trash(now + timedelta(days=TRASH_DAYS))
    assert library.trash() == [] and not (tmp_path / "trash" / name).exists()
    assert library.restore("../art.json") is None and library.trash_path("../art.json") is None


async def test_keys_can_trash_and_restore_but_not_delete_for_good(client):
    for scope in ("art", "agent"):
        headers = bearer(client, scope)
        art = await upload(client, headers, f"{scope}.jpg")
        assert (await client.delete(f"/api/v1/art/{art['id']}", headers=headers)).status == 200
        listing = await (await client.get("/api/v1/art", headers=headers)).json()
        assert art["id"] in [t["id"] for t in listing["trash"]] and listing["trash_days"] == TRASH_DAYS
        assert (await client.get(f"/api/v1/trash/{art['id']}/thumb", headers=headers)).status == 200
        for url in (f"/api/v1/trash/{art['id']}", "/api/v1/trash"):
            assert (await client.delete(url, headers=headers)).status == 401, url
        assert (await client.post(f"/api/v1/trash/{art['id']}/restore", headers=headers)).status == 200
        assert (await client.delete(f"/api/v1/art/{art['id']}", headers=headers)).status == 200

    await login(client)
    assert (await client.delete("/api/v1/trash/art.jpg")).status == 200
    assert (await client.delete("/api/v1/trash/art.jpg")).status == 404
    assert (await client.delete("/api/v1/trash")).status == 200
    listing = await (await client.get("/api/v1/art")).json()
    assert listing["trash"] == [] and list((client.tmp / "backgrounds" / "trash").iterdir()) == []


async def test_check_finds_the_same_picture_and_refuses_other_formats(client):
    headers = bearer(client, "art")

    async def check(data: bytes, name="x.jpg"):
        form = FormData()
        form.add_field("file", data, filename=name, content_type="image/jpeg")
        resp = await client.post("/api/v1/art/check", data=form, headers=headers)
        return resp.status, await resp.json()

    form = FormData()
    form.add_field("file", _scene(), filename="mine.jpg", content_type="image/jpeg")
    assert (await client.post("/api/v1/art", data=form, headers=headers)).status == 201

    for copy in (_scene(), _scene(size=(300, 450), quality=60), _scene(fmt="PNG")):
        status, body = await check(copy)
        assert status == 200 and [d["id"] for d in body["duplicates"]] == ["mine.jpg"]
    for different in (_scene(seed=1), _picture(), _picture((250, 250, 250))):
        assert (await check(different))[1]["duplicates"] == []

    for data, word in (
        (_scene(fmt="GIF"), "GIF"),
        (b"\0\0\0\x18ftypheic" + b"\0" * 20, "HEIC"),
        (b"nope", "JPEG"),
    ):
        status, body = await check(data)
        assert status == 400 and word in body["error"] and "WebP" in body["error"]
    assert len((await (await client.get("/api/v1/art", headers=headers)).json())["paintings"]) == 1


async def test_crop_through_the_api(client):
    headers = bearer(client, "art")
    art = await upload(client, headers, "c.jpg", crop="0.2")
    assert art["crop"] == 0.2
    resp = await client.patch(f"/api/v1/art/{art['id']}", json={"crop": 0.9}, headers=headers)
    assert (await resp.json())["crop"] == 0.9
    for bad in (-0.1, 1.5, "0.5", True, None):
        resp = await client.patch(f"/api/v1/art/{art['id']}", json={"crop": bad}, headers=headers)
        assert resp.status == 400, bad


def _swapped_profile() -> bytes:
    """sRGB with its red and blue primaries exchanged: a profile that visibly matters."""
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    return icc.replace(b"rXYZ", b"????").replace(b"bXYZ", b"rXYZ").replace(b"????", b"bXYZ")


def test_upload_converts_a_color_profile_to_srgb(tmp_path):
    library = Backgrounds(tmp_path)
    buf = io.BytesIO()
    Image.new("RGB", (160, 90), (220, 20, 20)).save(buf, "JPEG", icc_profile=_swapped_profile())
    name = library.add("red.jpg", buf.getvalue())
    for path in (library.path(name), library.path(name, thumb=True)):
        with Image.open(path) as saved:
            red, _, blue = saved.getpixel((5, 5))
            assert blue > 180 and red < 60  # what the profile says the picture looks like

    broken = io.BytesIO()
    Image.new("RGB", (160, 90), (220, 20, 20)).save(broken, "JPEG", icc_profile=b"not a profile")
    with Image.open(library.path(library.add("odd.jpg", broken.getvalue()))) as saved:
        assert saved.getpixel((5, 5))[0] > 180


def _jpeg(img: Image.Image, **options) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", **options)
    return buf.getvalue()


def _camera_jpeg(**options) -> bytes:
    """A JPEG carrying what a phone adds: camera details, a comment and more after the end."""
    exif = Image.Exif()
    exif[0x010F] = "SomeCamera"
    with Image.open(io.BytesIO(_scene())) as scene:
        return _jpeg(scene, exif=exif, comment=b"at home", **options) + b"hidden trailer"


def _pixels(source) -> bytes:
    with Image.open(source) as img:
        return img.tobytes()


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"progressive": True},
        {"subsampling": 0, "restart_marker_rows": 4},
        {"icc_profile": ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()},
    ],
)
def test_a_jpeg_that_needs_no_change_keeps_its_picture_data(tmp_path, options):
    library = Backgrounds(tmp_path)
    data = _camera_jpeg(**options)
    path = library.path(library.add("a.jpg", data))
    saved = path.read_bytes()
    assert _pixels(path) == _pixels(io.BytesIO(data))  # not one value changed
    assert len(saved) < len(data) and saved.endswith(b"\xff\xd9")
    for gone in (b"SomeCamera", b"at home", b"hidden trailer"):
        assert gone not in saved
    with Image.open(path) as img:
        assert img.info.get("icc_profile") == options.get("icc_profile")


def test_a_segment_that_is_neither_picture_nor_metadata_is_not_kept(tmp_path):
    """Only known segments are copied; a file with anything else is saved anew."""
    payload = b"SomethingHidden"
    data = _camera_jpeg()
    at = data.index(b"\xff\xda")
    segment = b"\xff\xdc" + (len(payload) + 2).to_bytes(2, "big") + payload
    library = Backgrounds(tmp_path)
    path = library.path(library.add("a.jpg", data[:at] + segment + data[at:]))
    assert payload not in path.read_bytes()


def test_a_jfif_thumbnail_is_not_kept(tmp_path):
    library = Backgrounds(tmp_path)
    plain = _scene()
    assert plain[2:4] == b"\xff\xe0" and plain[4:6] == b"\x00\x10"
    thumbnail = b"\x07\x08\x09"  # one pixel
    head = b"\xff\xd8\xff\xe0\x00\x13" + plain[6:18] + b"\x01\x01" + thumbnail
    saved = library.path(library.add("a.jpg", head + plain[20:])).read_bytes()
    assert thumbnail not in saved[:40] and saved == plain


def test_a_picture_that_needs_changing_is_saved_anew(tmp_path):
    library = Backgrounds(tmp_path)
    turned = Image.Exif()
    turned[0x0112] = 6  # to be shown a quarter turn round
    with Image.open(io.BytesIO(_scene())) as scene:
        sideways = _jpeg(scene, exif=turned)
    for data, size in ((sideways, (900, 600)), (_scene(1, fmt="PNG"), (600, 900))):
        with Image.open(library.path(library.add("a.jpg", data))) as img:
            assert img.format == "JPEG" and img.size == size and not img.getexif()
            assert JpegImagePlugin.get_sampling(img) == 0  # full color resolution


def test_upload_keeps_the_whole_name_as_the_title_and_the_time(tmp_path):
    library = Backgrounds(tmp_path)
    long = "Claude Monet - Water Lilies and the Japanese Bridge"
    name = library.add(f"{long}.jpg", _scene())
    assert len(name) <= 44 and library.info(name)["title"] == long
    named = library.add("x.jpg", _scene(1), title="Mine")
    assert library.info(named)["title"] == "Mine"

    meta = library._meta()
    added = library.details([name], meta)[name]["added"]
    assert datetime.fromisoformat(added).tzinfo
    del meta["paintings"][name]["added"]  # as uploaded by an earlier version
    assert datetime.fromisoformat(library.details([name], meta)[name]["added"]).tzinfo


def test_zoom_goes_from_the_whole_picture_to_a_filled_screen(tmp_path):
    library = Backgrounds(tmp_path)
    name = library.add("tall.png", _halves())  # 400 x 800, red above blue, on a 16:9 screen
    path = tmp_path / name

    def framed(zoom, crop=0.5):
        library.update(name, zoom=zoom, crop=crop)
        with Image.open(library.screen_file(path, (640, 360))) as img:
            return img.convert("RGB")

    def sharp_columns(img):  # the picture itself is brighter than the darkened border
        return sum(max(img.getpixel((x, 90))) > 150 for x in range(640))

    widths = [sharp_columns(framed(z)) for z in (0, 0.5, 0.9)]
    assert abs(widths[0] - 180) <= 2 and abs(widths[1] - 410) <= 2 and abs(widths[2] - 594) <= 2
    # Part way in, top and bottom run over the screen, and crop chooses what stays.
    assert framed(0.5, crop=0).getpixel((320, 180))[0] > 150
    assert framed(0.5, crop=1).getpixel((320, 180))[2] > 150
    assert library.info(name)["fit"] == "whole"  # as an earlier version would show it
    library.update(name, fit="whole")
    assert library.info(name)["zoom"] == 0
    library.update(name, fit="fill", crop=0.5)
    assert library.info(name)["zoom"] == 1 and library.screen_file(path, (640, 360)) == path

    other = library.add("b.png", _halves(), zoom=0.25)
    assert library.info(other)["zoom"] == 0.25 and library.info(other)["fit"] == "whole"
    assert library.info(library.add("c.png", _halves(), fit="whole"))["zoom"] == 0


async def test_zoom_through_the_api(client):
    headers = bearer(client, "art")
    art = await upload(client, headers, "a.jpg", zoom="0.4")
    assert art["zoom"] == 0.4 and art["fit"] == "whole"
    url = f"/api/v1/art/{art['id']}"
    changed = await (await client.patch(url, json={"zoom": 1}, headers=headers)).json()
    assert changed["zoom"] == 1 and changed["fit"] == "fill" and changed["thumb"] != art["thumb"]
    for bad in (1.5, -0.1, "0.5", True, None):
        assert (await client.patch(url, json={"zoom": bad}, headers=headers)).status == 400

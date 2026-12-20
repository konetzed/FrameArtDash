"""Uploaded paintings: the files, their titles, folders and framing, and which one rotation shows."""

from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

from PIL import (
    ExifTags,
    Image,
    ImageChops,
    ImageCms,
    ImageEnhance,
    ImageFilter,
    ImageOps,
    UnidentifiedImageError,
)

from frameartdash.files import atomic_write

log = logging.getLogger(__name__)

MAX_PIXELS = 7680 * 4320
THUMB = (320, 180)
META_FILE = "art.json"
TEXT_LIMIT = 120
FITS = ("fill", "whole")  # crop to fill the screen, or show all of it on a soft blurred border
FOLDER_LIMIT = 40
MAX_FOLDERS = 30
FORMATS = ("JPEG", "MPO", "PNG", "WEBP")  # MPO is a JPEG with extra frames, as some phones write
FORMAT_HINT = "Use JPEG, PNG or WebP."
_HEIF_BRANDS = (b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1", b"avif")
TRASH_DAYS = 30
CENTER = 0.5
ROTATION_UNITS = {"m": 60, "h": 3600, "d": 86400}
_SAFE = re.compile(r"[^a-z0-9_-]+")
_EVERY = re.compile(r"([1-9][0-9]{0,3})([mhd])")
_META_LOCK = threading.Lock()  # listing and uploads run in worker threads
_RESERVED: set[Path] = set()  # names being written by an upload


class BackgroundError(ValueError):
    pass


# -- rotation timing -------------------------------------------------------------------


def rotation_period(value: str, interval_min: int) -> int | None:
    """Seconds between painting changes; None when rotation is off.

    ``off``, ``cycle`` (every refresh), ``daily``, or a number followed by m, h or d.
    """
    value = (value or "").strip().lower()
    if value in ("", "off"):
        return None
    if value == "cycle":
        return max(interval_min, 1) * 60
    if value == "daily":
        return ROTATION_UNITS["d"]
    match = _EVERY.fullmatch(value)
    if not match:
        raise BackgroundError(
            f"expected off, cycle, daily or a number with m, h or d such as 4h, got {value!r}"
        )
    return int(match[1]) * ROTATION_UNITS[match[2]]


def _utc_offset(now: datetime) -> float:
    offset = now.utcoffset()
    return offset.total_seconds() if offset else 0.0


def slot_at(period: int, now: datetime) -> int:
    """Which period ``now`` falls in, counted in local time so days change at midnight."""
    now = now if now.tzinfo else now.astimezone()
    return int((now.timestamp() + _utc_offset(now)) // period)


def next_change(period: int, now: datetime) -> datetime:
    now = now if now.tzinfo else now.astimezone()
    boundary = (slot_at(period, now) + 1) * period - _utc_offset(now)
    return datetime.fromtimestamp(boundary, now.tzinfo)


# -- framing ---------------------------------------------------------------------------


def frame_image(img: Image.Image, size: tuple[int, int], zoom: float, crop: float = CENTER) -> Image.Image:
    """``img`` at ``size``, from the whole picture (``zoom`` 0) to filling the screen (1).

    Below 1 the picture does not reach two of the edges, where a blurred, darkened copy of
    itself shows. ``crop`` says which part is kept of what runs over the other two: 0 is the
    left or top edge, 1 the right or bottom. Only one direction is ever cut, so one number is
    enough.
    """
    if zoom >= 1:
        return ImageOps.fit(img, size, Image.Resampling.LANCZOS, centering=(crop, crop))
    # Blur a downscaled copy: looks the same and is much faster.
    small = (max(size[0] // 8, 1), max(size[1] // 8, 1))
    back = ImageOps.fit(img, small, Image.Resampling.LANCZOS)
    back = back.filter(ImageFilter.GaussianBlur(small[0] / 20))
    back = ImageEnhance.Brightness(back.resize(size, Image.Resampling.BICUBIC)).enhance(0.55)
    across, down = size[0] / img.width, size[1] / img.height
    scale = min(across, down) + zoom * (max(across, down) - min(across, down))
    scaled = (round(img.width * scale), round(img.height * scale))
    shown = tuple(max(min(want, have), 1) for want, have in zip(scaled, size, strict=True))
    # The part of the picture that lands on the screen.
    kept = [
        whole if want <= have else min(have / scale, whole)
        for whole, want, have in zip(img.size, scaled, size, strict=True)
    ]
    left, top = ((whole - part) * crop for whole, part in zip(img.size, kept, strict=True))
    front = img.resize(shown, Image.Resampling.LANCZOS, box=(left, top, left + kept[0], top + kept[1]))
    back.paste(front, ((size[0] - front.width) // 2, (size[1] - front.height) // 2))
    return back


def _write_jpeg(img: Image.Image, path: Path, quality: int) -> None:
    buf = io.BytesIO()
    # At high quality keep color at full resolution, for sharp color edges.
    img.save(buf, "JPEG", quality=quality, subsampling=0 if quality >= 90 else 2)
    atomic_write(path, buf.getvalue())


def crop_position(value: object) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = math.nan
    if not 0 <= number <= 1:
        raise BackgroundError("crop must be a number from 0 to 1")
    return round(number, 3)


# -- reading pictures ------------------------------------------------------------------


def _to_srgb(img: Image.Image) -> Image.Image:
    """``img`` in RGB with standard sRGB colors, whatever color profile it came with."""
    profile = img.info.get("icc_profile")
    if img.mode not in ("RGB", "CMYK", "L"):
        img = img.convert("RGB")
    if profile:
        try:
            return ImageCms.profileToProfile(
                img,
                ImageCms.ImageCmsProfile(io.BytesIO(profile)),
                ImageCms.createProfile("sRGB"),
                outputMode="RGB",
            )
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass  # a broken or mismatched profile: take the numbers as they are
    return img.convert("RGB")


def open_picture(data: bytes) -> Image.Image:
    """The uploaded picture, upright and in sRGB. Refuses what the app does not support."""
    if data[4:8] == b"ftyp" and data[8:12] in _HEIF_BRANDS:
        kind = "AVIF" if data[8:12] == b"avif" else "HEIC"
        raise BackgroundError(f"{kind} isn't supported yet. {FORMAT_HINT}")
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format not in FORMATS:
                raise BackgroundError(f"{img.format} isn't supported. {FORMAT_HINT}")
            if img.width * img.height > MAX_PIXELS:
                raise BackgroundError("Image is larger than 8K")
            return _to_srgb(ImageOps.exif_transpose(img))
    except Image.DecompressionBombError:
        raise BackgroundError("Image is larger than 8K") from None
    except (UnidentifiedImageError, OSError) as e:
        raise BackgroundError(f"Not a supported image. {FORMAT_HINT} ({e})") from None


# A marker inside compressed picture data: not a stuffed 0xFF, a restart or a fill byte.
_NEXT_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
# The kinds of JPEG every browser draws: baseline, extended and progressive.
_DRAWABLE = (0xC0, 0xC1, 0xC2)
# The only segments kept as they are: those, their tables, the scans and the restart interval.
_PICTURE_SEGMENTS = (*_DRAWABLE, 0xC4, 0xDA, 0xDB, 0xDD)


def _without_extras(data: bytes) -> bytes | None:
    """The same JPEG picture data without metadata, or None if the file cannot be taken apart or
    holds something that is neither picture nor metadata.

    Camera and location details, comments and embedded thumbnails go, and so does whatever
    follows the picture, such as a second frame or a motion clip.
    """
    if not data.startswith(b"\xff\xd8"):
        return None
    out, at, drawable = bytearray(data[:2]), 2, False
    while at + 1 < len(data) and data[at] == 0xFF:
        marker = data[at + 1]
        if marker == 0xD9:  # the end of the picture
            return bytes(out) + b"\xff\xd9" if drawable else None
        if marker == 0xFF:  # padding
            at += 1
            continue
        end = at + 2 + int.from_bytes(data[at + 2 : at + 4], "big")
        metadata = 0xE0 <= marker <= 0xEF or marker == 0xFE  # application data and comments
        if end < at + 4 or end > len(data) or not (metadata or marker in _PICTURE_SEGMENTS):
            return None
        drawable = drawable or marker in _DRAWABLE
        body = data[at + 4 : end]
        if marker == 0xE0 and body.startswith(b"JFIF\x00") and len(body) >= 12:
            out += b"\xff\xe0\x00\x10" + body[:12] + b"\x00\x00"  # without its thumbnail
        elif (
            not metadata
            or (marker == 0xE2 and body.startswith(b"ICC_PROFILE\x00"))
            or (marker == 0xEE and body.startswith(b"Adobe"))  # says how the colors are stored
        ):
            out += data[at:end]
        at = end
        if marker == 0xDA:  # the compressed picture runs up to the next marker
            found = _NEXT_MARKER.search(data, at)
            if not found:
                return None
            out += data[at : found.start()]
            at = found.start()
    return None


def _as_uploaded(data: bytes, picture: Image.Image) -> bytes | None:
    """The upload's own JPEG data, or None if the painting has to be saved anew.

    ``picture`` is what ``open_picture`` made of it. Where that differs, because the file had
    to be turned or its colors converted, or was no JPEG at all, the file cannot be kept.
    """
    with Image.open(io.BytesIO(data)) as img:
        if img.format not in ("JPEG", "MPO") or img.mode != "RGB" or img.size != picture.size:
            return None
        if img.getexif().get(ExifTags.Base.Orientation, 1) in range(2, 9):
            return None
        changed = ImageChops.difference(img.convert("RGB"), picture).getextrema()
    if max(highest for _, highest in changed) > 2:  # more than rounding
        return None
    return _without_extras(data)


def difference_bits(img: Image.Image, size: int = 16) -> int:
    """One bit per pixel of a small gray copy, set if it is brighter than its left neighbour."""
    px = img.convert("L").resize((size + 1, size), Image.Resampling.LANCZOS).load()
    bits = 0
    for y in range(size):
        for x in range(size):
            bits = (bits << 1) | (px[x + 1, y] > px[x, y])
    return bits


def signature(img: Image.Image) -> tuple[int, bytes]:
    """What a picture roughly looks like: its pattern of light and dark, and its colors."""
    return difference_bits(img), img.resize((8, 8), Image.Resampling.BOX).tobytes()


def similar(a: tuple[int, bytes], b: tuple[int, bytes]) -> bool:
    """The same picture at another size or quality. A different crop does not count."""
    if (a[0] ^ b[0]).bit_count() > 20:
        return False
    return sum(abs(x - y) for x, y in zip(a[1], b[1], strict=True)) / len(a[1]) <= 10


def _file_signature(path: Path) -> tuple[int, bytes]:
    with Image.open(path) as img:
        img.draft("RGB", (256, 256))  # decode a small version of a large JPEG
        return signature(img.convert("RGB"))


def _pack_signature(value: tuple[int, bytes]) -> str:
    return f"{value[0]:064x}:{value[1].hex()}"


def _unpack_signature(text: object) -> tuple[int, bytes] | None:
    try:
        bits, _, colors = str(text).partition(":")
        value = int(bits, 16), bytes.fromhex(colors)
    except ValueError:
        return None
    return value if len(value[1]) == 8 * 8 * 3 else None


def _time_left(entry: object, now: datetime) -> tuple[datetime, int]:
    """When a trashed painting was deleted, and how many days it still has."""
    try:
        deleted = datetime.fromisoformat(entry["deleted"])
        left = deleted + timedelta(days=TRASH_DAYS) - now
    except (KeyError, TypeError, ValueError):
        deleted, left = now, timedelta(days=TRASH_DAYS)
    return deleted, max(math.ceil(left.total_seconds() / 86400), 0)


# -- paintings -------------------------------------------------------------------------


def _clean(text: object) -> str:
    return " ".join(str(text or "").split())[:TEXT_LIMIT]


def _credit(entry: dict) -> dict | None:
    """Where a painting came from, if it was added from an art source. Only plain text and https links."""
    found = entry.get("credit")
    if not isinstance(found, dict):
        return None
    page = found.get("page")
    return {
        "source": _clean(found.get("source")),
        "source_id": _clean(found.get("source_id")),
        "work": found.get("work", "")[:1100] if isinstance(found.get("work"), str) else "",
        "rights": _clean(found.get("rights")),
        "page": page if isinstance(page, str) and page.startswith("https://") and len(page) < 1000 else "",
    }


def _folder_name(text: object) -> str:
    if text is not None and not isinstance(text, str):
        raise BackgroundError("A folder name must be text")
    name = " ".join((text or "").split())
    if not name.strip("."):
        raise BackgroundError("Give the folder a name")
    if len(name) > FOLDER_LIMIT:
        raise BackgroundError(f"A folder name can be at most {FOLDER_LIMIT} characters")
    if "/" in name or "\\" in name:
        raise BackgroundError("A folder name cannot contain / or \\")
    return name


def zoom_level(value: object) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = math.nan
    if not 0 <= number <= 1:
        raise BackgroundError("zoom must be a number from 0 to 1")
    return round(number, 3)


def _stored_zoom(entry: dict) -> float:
    """ "fit" says which end a painting is at; "zoom" is only kept for one that is in between."""
    if entry.get("fit") != "whole":
        return 1.0
    try:
        return zoom_level(entry.get("zoom", 0))
    except BackgroundError:
        return 0.0


def _set_zoom(entry: dict, zoom: float) -> None:
    # An in-between picture counts as "whole" for versions that know only the two ends.
    entry["fit"] = "fill" if zoom >= 1 else "whole"
    if 0 < zoom < 1:
        entry["zoom"] = zoom
    else:
        entry.pop("zoom", None)


def _stored_crop(entry: dict) -> float:
    try:
        return crop_position(entry.get("crop", CENTER))
    except BackgroundError:
        return CENTER


def _is_painting_name(name: str) -> bool:
    return name.endswith(".jpg") and not name.endswith(".thumb.jpg") and not name.startswith(".")


def _empty_meta() -> dict:
    return {"paintings": {}, "anchor": None, "folders": [], "shown": "", "trash": {}}


class Backgrounds:
    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def list(self) -> list[str]:
        try:
            with os.scandir(self.dir) as entries:  # says what is a file without asking again
                return sorted(e.name for e in entries if _is_painting_name(e.name) and e.is_file())
        except (FileNotFoundError, NotADirectoryError):
            return []

    # -- metadata (titles, folders, framing, rotation membership, "show now" position) --

    def _meta(self) -> dict:
        try:
            raw = json.loads((self.dir / META_FILE).read_text())
            paintings, folders = raw.get("paintings"), raw.get("folders")
            folders = [f for f in folders if isinstance(f, str) and f] if isinstance(folders, list) else []
            return {
                "paintings": paintings if isinstance(paintings, dict) else {},
                "anchor": raw.get("anchor"),
                "folders": folders,
                "shown": raw.get("shown") if raw.get("shown") in folders else "",
                "trash": raw.get("trash") if isinstance(raw.get("trash"), dict) else {},
            }
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            log.warning("Ignoring unreadable %s: %s", self.dir / META_FILE, e)
            return {**_empty_meta(), "unreadable": True}
        return _empty_meta()

    def _save_meta(self, meta: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        if meta.pop("unreadable", False):
            self._set_aside()
            self._adopt_trash(meta)
        atomic_write(self.dir / META_FILE, json.dumps(meta, indent=2, ensure_ascii=False))

    def _set_aside(self) -> None:
        """Keep the file that could not be read: it still holds the titles and folders."""
        kept, n = self.dir / (META_FILE + ".bad"), 2
        while kept.exists():
            kept, n = self.dir / f"{META_FILE}.bad-{n}", n + 1
        try:
            os.replace(self.dir / META_FILE, kept)
        except FileNotFoundError:
            return
        log.error("%s could not be read. It was kept as %s and a new one started.", META_FILE, kept)

    def _adopt_trash(self, meta: dict) -> None:
        """Give trashed files a new record, so they can be restored and expire as usual."""
        deleted = datetime.now().astimezone().isoformat(timespec="seconds")
        for path in (self.dir / "trash").glob("*.jpg"):
            if _is_painting_name(path.name):
                meta["trash"].setdefault(path.name, {"deleted": deleted})

    def _remember(self, facts: dict[str, dict]) -> None:
        """Keep what was just read from painting files, so it is not read again."""
        if not facts:
            return
        with _META_LOCK:
            meta = self._meta()
            if meta.get("unreadable"):
                return  # nothing worth replacing the file for
            for name, values in facts.items():
                if (self.dir / name).is_file():
                    meta["paintings"].setdefault(name, {}).update(values)
            self._save_meta(meta)

    def snapshot(self) -> tuple[list[str], dict]:
        """One directory scan and one read of art.json, to answer many questions from."""
        return self.list(), self._meta()

    def info(self, name: str, meta: dict | None = None) -> dict:
        meta = meta or self._meta()
        entry = meta["paintings"].get(name) or {}
        return {
            "title": entry.get("title") or Path(name).stem.replace("_", " "),
            "artist": entry.get("artist", ""),
            "in_rotation": entry.get("in_rotation", True) is not False,
            "folder": entry.get("folder") if entry.get("folder") in meta["folders"] else "",
            "fit": "whole" if entry.get("fit") == "whole" else "fill",
            "zoom": _stored_zoom(entry),
            "crop": _stored_crop(entry),
            "credit": _credit(entry),
        }

    def credited(self, meta: dict | None = None) -> dict[tuple[str, str], str]:
        """The paintings that came from an art source, by source id and the source's id for the work."""
        found = {}
        for name, entry in (meta or self._meta())["paintings"].items():
            credit = _credit(entry) if isinstance(entry, dict) else None
            if credit and credit["source_id"] and credit["work"]:
                found[(credit["source_id"], credit["work"])] = name
        return found

    def update(
        self,
        name: str,
        title: str | None = None,
        artist: str | None = None,
        in_rotation: bool | None = None,
        folder: str | None = None,
        fit: str | None = None,
        crop: float | None = None,
        zoom: float | None = None,
    ) -> bool:
        """Change a painting's details. Returns True if it now looks different on the screen."""
        if fit is not None and fit not in FITS:
            raise BackgroundError("fit must be fill or whole")
        if crop is not None:
            crop = crop_position(crop)
        if zoom is not None:
            zoom = zoom_level(zoom)
        elif fit is not None:
            zoom = 1.0 if fit == "fill" else 0.0
        with _META_LOCK:
            meta = self._meta()
            before = self.info(name, meta)
            if folder and folder not in meta["folders"]:
                raise BackgroundError("No such folder")
            entry = meta["paintings"].setdefault(name, {})
            if folder is not None:
                entry["folder"] = folder
            if zoom is not None:
                _set_zoom(entry, zoom)
            if crop is not None:
                entry["crop"] = crop
            if title is not None:
                entry["title"] = _clean(title)
            if artist is not None:
                entry["artist"] = _clean(artist)
            if in_rotation is not None:
                entry["in_rotation"] = bool(in_rotation)
            self._save_meta(meta)
            after = self.info(name, meta)
        # A whole picture looks the same wherever the crop is.
        changed = before["zoom"] != after["zoom"] or (after["zoom"] > 0 and before["crop"] != after["crop"])
        if changed:
            self._framed(name).unlink(missing_ok=True)
            with Image.open(self.dir / name) as img:
                thumb = frame_image(img.convert("RGB"), THUMB, after["zoom"], after["crop"])
            _write_jpeg(thumb, self._thumb(name), 80)
        return changed

    # -- folders --

    def folders(self) -> list[str]:
        return self._meta()["folders"]

    def shown_folder(self) -> str:
        """The folder on the Frame; empty for all paintings."""
        return self._meta()["shown"]

    def in_folder(self, folder: str, names: list[str] | None = None, meta: dict | None = None) -> list[str]:
        """The paintings in ``folder``; all of them when it is empty."""
        names = self.list() if names is None else names
        if not folder:
            return names
        paintings = (meta or self._meta())["paintings"]
        return [n for n in names if (paintings.get(n) or {}).get("folder") == folder]

    def add_folder(self, name: str) -> str:
        name = _folder_name(name)
        with _META_LOCK:
            meta = self._meta()
            if name.casefold() in (f.casefold() for f in meta["folders"]):
                raise BackgroundError("There is already a folder with that name")
            if len(meta["folders"]) >= MAX_FOLDERS:
                raise BackgroundError(f"There can be at most {MAX_FOLDERS} folders")
            meta["folders"].append(name)
            self._save_meta(meta)
        return name

    def rename_folder(self, old: str, new: str) -> str:
        new = _folder_name(new)
        with _META_LOCK:
            meta = self._meta()
            if old not in meta["folders"]:
                raise BackgroundError("No such folder")
            if new.casefold() in (f.casefold() for f in meta["folders"] if f != old):
                raise BackgroundError("There is already a folder with that name")
            meta["folders"] = [new if f == old else f for f in meta["folders"]]
            for entry in meta["paintings"].values():
                if entry.get("folder") == old:
                    entry["folder"] = new
            if meta["shown"] == old:
                meta["shown"] = new
            self._save_meta(meta)
        return new

    def delete_folder(self, name: str) -> None:
        """Remove the folder. Its paintings stay, in no folder."""
        with _META_LOCK:
            meta = self._meta()
            if name not in meta["folders"]:
                raise BackgroundError("No such folder")
            meta["folders"].remove(name)
            for entry in meta["paintings"].values():
                if entry.get("folder") == name:
                    entry["folder"] = ""
            if meta["shown"] == name:
                meta["shown"] = ""
            self._save_meta(meta)

    def show_folder(self, name: str) -> None:
        with _META_LOCK:
            meta = self._meta()
            if name and name not in meta["folders"]:
                raise BackgroundError("No such folder")
            meta["shown"] = name
            self._save_meta(meta)

    # -- rotation --

    def set_anchor(self, name: str, period: int, now: datetime) -> None:
        """Show ``name`` for the rest of the current period; rotation continues from it."""
        with _META_LOCK:
            meta = self._meta()
            meta["anchor"] = {"name": name, "period": period, "slot": slot_at(period, now)}
            self._save_meta(meta)

    def pick(
        self, period: int, now: datetime, names: list[str] | None = None, meta: dict | None = None
    ) -> str | None:
        """The painting rotation shows at ``now``. Stateless: it follows the clock, so a
        restart never repeats or skips more than one painting."""
        names = self.list() if names is None else names
        meta = meta or self._meta()
        slot = slot_at(period, now)
        anchor = meta["anchor"] if isinstance(meta["anchor"], dict) else {}
        anchored = anchor.get("name") if anchor.get("period") == period else None
        if anchored not in names:
            anchored = None
        if anchored and anchor.get("slot") == slot:
            return anchored
        # An emptied folder must not leave the screen without paintings.
        members = self.in_folder(meta["shown"], names, meta) or names
        rotating = [
            n for n in members if (meta["paintings"].get(n) or {}).get("in_rotation", True) is not False
        ]
        if not rotating:
            return None
        if anchored in rotating:
            return rotating[(rotating.index(anchored) + slot - int(anchor["slot"])) % len(rotating)]
        return rotating[slot % len(rotating)]

    # -- files --

    def _thumb(self, name: str) -> Path:
        return self.dir / name.replace(".jpg", ".thumb.jpg")

    def _framed(self, name: str) -> Path:
        # In a subfolder so that nothing, older versions included, takes it for a painting.
        return self.dir / "framed" / name

    def screen_file(self, path: str | Path, size: tuple[int, int]) -> Path:
        """The file to draw for ``path``: the painting itself, or its framed copy of ``size``."""
        path = Path(path)
        if path.parent != self.dir or self.path(path.name) is None:
            return path
        info = self.info(path.name)
        if info["zoom"] == 1 and info["crop"] == CENTER:
            return path  # drawn with a centered crop anyway
        framed = self._framed(path.name)
        framed.parent.mkdir(exist_ok=True)
        try:
            with Image.open(framed) as img:
                if img.size == size:
                    return framed
        except OSError:
            pass
        with Image.open(path) as img:
            _write_jpeg(frame_image(img.convert("RGB"), size, info["zoom"], info["crop"]), framed, 95)
        return framed

    def _name(self, filename: str) -> str:
        stem = _SAFE.sub("-", Path(filename).stem.lower()).strip("-") or "background"
        name, n = f"{stem[:40]}.jpg", 2
        while (
            (self.dir / name).exists() or (self.dir / "trash" / name).exists() or self.dir / name in _RESERVED
        ):
            name, n = f"{stem[:40]}-{n}.jpg", n + 1
        return name

    def add(
        self,
        filename: str,
        data: bytes,
        title: str = "",
        artist: str = "",
        folder: str = "",
        fit: str = "fill",
        crop: float = CENTER,
        zoom: float | None = None,
        credit: dict | None = None,
    ) -> str:
        crop = crop_position(crop)
        if fit not in FITS:
            raise BackgroundError("fit must be fill or whole")
        zoom = zoom_level((1.0 if fit == "fill" else 0.0) if zoom is None else zoom)
        if folder and folder not in self.folders():
            raise BackgroundError("No such folder")
        img = open_picture(data)
        self.dir.mkdir(parents=True, exist_ok=True)
        with _META_LOCK:
            name = self._name(filename)
            _RESERVED.add(self.dir / name)  # two uploads at once must not get the same name
        try:
            # The thumbnail first: the painting counts as soon as its own file is there.
            _write_jpeg(frame_image(img, THUMB, zoom, crop), self._thumb(name), 80)
            original = _as_uploaded(data, img)
            if original is None:
                _write_jpeg(img, self.dir / name, 95)
            else:
                atomic_write(self.dir / name, original)
            self._framed(name).unlink(missing_ok=True)
            # The painting's file name is shortened and lowercased; the title keeps it whole.
            title = _clean(title) or _clean(Path(filename).stem.replace("_", " "))
            entry = {"title": title, "artist": _clean(artist), "folder": folder}
            entry = {k: v for k, v in entry.items() if v}
            if credit:
                entry["credit"] = credit
            if zoom < 1:
                _set_zoom(entry, zoom)
            if crop != CENTER:
                entry["crop"] = crop
            entry |= {"width": img.width, "height": img.height, "sig": _pack_signature(signature(img))}
            entry["added"] = datetime.now().astimezone().isoformat(timespec="seconds")
            with _META_LOCK:
                meta = self._meta()
                # Replaces anything left over under a reused name.
                meta["paintings"][name] = entry
                self._save_meta(meta)
        finally:
            _RESERVED.discard(self.dir / name)
        return name

    def thumb_version(self, name: str) -> int:
        """Changes whenever the thumbnail does, so a browser may keep each one."""
        try:
            return self._thumb(name).stat().st_mtime_ns // 1_000_000
        except OSError:
            return 0

    def details(self, names: list[str], meta: dict) -> dict[str, dict]:
        """Size in pixels and bytes, upload time and thumbnail version of each painting."""
        found, learned = {}, {}
        for name in names:
            entry = meta["paintings"].get(name) or {}
            width, height = entry.get("width"), entry.get("height")
            if not (isinstance(width, int) and isinstance(height, int)):
                try:
                    with Image.open(self.dir / name) as img:
                        width, height = img.size
                    learned[name] = {"width": width, "height": height}
                except OSError:
                    width = height = 0
            added = entry.get("added")
            try:
                stat = (self.dir / name).stat()
                size = stat.st_size
                if not isinstance(added, str):  # uploaded before this was kept: the file's own time
                    added = datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds")
            except OSError:
                size = 0
            found[name] = {
                "width": width,
                "height": height,
                "bytes": size,
                "added": added if isinstance(added, str) else None,
                "version": self.thumb_version(name),
            }
        self._remember(learned)
        return found

    def path(self, name: str, thumb: bool = False) -> Path | None:
        # Still looked up in the directory listing, but without examining every other file.
        try:
            listed = _is_painting_name(name) and name in os.listdir(self.dir)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if not listed or not (self.dir / name).is_file():
            return None
        return self._thumb(name) if thumb else self.dir / name

    def delete(self, name: str, now: datetime | None = None) -> bool:
        """Move a painting to the trash, where it stays for ``TRASH_DAYS``."""
        path = self.path(name)
        if path is None:
            return False
        now = now or datetime.now().astimezone()
        trash = self.dir / "trash"
        trash.mkdir(exist_ok=True)
        with _META_LOCK:  # the files and the record move together
            os.replace(path, trash / name)
            if self._thumb(name).is_file():
                os.replace(self._thumb(name), trash / self._thumb(name).name)
            self._framed(name).unlink(missing_ok=True)
            meta = self._meta()
            entry = meta["paintings"].pop(name, None) or {}
            meta["trash"][name] = {**entry, "deleted": now.isoformat(timespec="seconds")}
            self._save_meta(meta)
        return True

    # -- trash --

    def trash(self, now: datetime | None = None, meta: dict | None = None) -> list[dict]:
        """What can still be restored, the latest first."""
        now = now or datetime.now().astimezone()
        items = []
        for name, entry in (meta or self._meta())["trash"].items():
            if not (self.dir / "trash" / name).is_file():
                continue
            deleted, days_left = _time_left(entry, now)
            items.append(
                {
                    "id": name,
                    "title": entry.get("title") or Path(name).stem.replace("_", " "),
                    "artist": entry.get("artist", ""),
                    "deleted": deleted.isoformat(timespec="seconds"),
                    "days_left": days_left,
                }
            )
        return sorted(items, key=lambda item: item["deleted"], reverse=True)

    def trash_path(self, name: str, thumb: bool = False) -> Path | None:
        # Looked up among the recorded names, so a request cannot name any other file.
        if name not in self._meta()["trash"]:
            return None
        path = self.dir / "trash" / name
        if thumb:
            path = path.with_name(self._thumb(name).name)
        return path if path.is_file() else None

    def restore(self, name: str) -> str | None:
        """Bring a painting back. Returns its name, or None if it is not in the trash."""
        with _META_LOCK:
            meta = self._meta()
            path = self.dir / "trash" / name
            if name not in meta["trash"] or not path.is_file():
                return None
            back = self._name(name) if (self.dir / name).exists() else name
            thumb = path.with_name(self._thumb(name).name)
            os.replace(path, self.dir / back)
            if thumb.is_file():
                os.replace(thumb, self._thumb(back))
            entry = meta["trash"].pop(name)
            entry.pop("deleted", None)
            if entry.get("folder") not in meta["folders"]:
                entry.pop("folder", None)
            meta["paintings"][back] = entry
            self._save_meta(meta)
        return back

    def _remove_trashed(self, name: str, meta: dict) -> None:
        meta["trash"].pop(name, None)
        (self.dir / "trash" / name).unlink(missing_ok=True)
        (self.dir / "trash" / self._thumb(name).name).unlink(missing_ok=True)

    def purge(self, name: str) -> bool:
        """Delete a painting in the trash for good."""
        with _META_LOCK:
            meta = self._meta()
            if name not in meta["trash"]:
                return False
            self._remove_trashed(name, meta)
            self._save_meta(meta)
        return True

    def empty_trash(self) -> None:
        with _META_LOCK:
            meta = self._meta()
            for name in list(meta["trash"]):
                self._remove_trashed(name, meta)
            self._save_meta(meta)

    def expire_trash(self, now: datetime | None = None) -> None:
        """Remove what has had its ``TRASH_DAYS``, and records whose file is gone."""
        now = now or datetime.now().astimezone()
        with _META_LOCK:
            meta = self._meta()
            gone = [
                name
                for name, entry in meta["trash"].items()
                if not (self.dir / "trash" / name).is_file() or _time_left(entry, now)[1] == 0
            ]
            if not gone:
                return
            for name in gone:
                self._remove_trashed(name, meta)
            self._save_meta(meta)
        log.info("Removed from the trash: %s", ", ".join(gone))

    # -- duplicates --

    def look_alikes(self, img: Image.Image) -> list[dict]:
        wanted = signature(img)
        names, meta = self.snapshot()
        found, learned = [], {}
        for name in names:
            known = _unpack_signature((meta["paintings"].get(name) or {}).get("sig"))
            if known is None:  # uploaded before these were kept
                try:
                    known = _file_signature(self.dir / name)
                except OSError:
                    continue
                learned[name] = {"sig": _pack_signature(known)}
            if similar(wanted, known):
                found.append({"id": name, "title": self.info(name, meta)["title"]})
        self._remember(learned)
        return found

"""Uploaded paintings: the files, their titles, folders and framing, and which one rotation shows."""

from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageEnhance, ImageFilter, ImageOps, UnidentifiedImageError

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
_META_LOCK = threading.Lock()  # uploads run in a worker thread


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


def frame_image(img: Image.Image, size: tuple[int, int], fit: str, crop: float = CENTER) -> Image.Image:
    """``img`` at ``size``: cropped to fill it, or whole on a blurred, darkened copy of itself.

    ``crop`` says which part a filled screen keeps: 0 is the left or top edge, 1 the right or
    bottom. Only one direction is ever cut, so one number is enough.
    """
    if fit != "whole":
        return ImageOps.fit(img, size, Image.Resampling.LANCZOS, centering=(crop, crop))
    # Blur a downscaled copy: looks the same and is much faster.
    small = (max(size[0] // 8, 1), max(size[1] // 8, 1))
    back = ImageOps.fit(img, small, Image.Resampling.LANCZOS)
    back = back.filter(ImageFilter.GaussianBlur(small[0] / 20))
    back = ImageEnhance.Brightness(back.resize(size, Image.Resampling.BICUBIC)).enhance(0.55)
    front = ImageOps.contain(img, size, Image.Resampling.LANCZOS)
    back.paste(front, ((size[0] - front.width) // 2, (size[1] - front.height) // 2))
    return back


def _write_jpeg(img: Image.Image, path: Path, quality: int) -> None:
    """Write through a temporary file, so a reader never sees half a picture."""
    handle, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(handle, "wb") as out:
        img.save(out, "JPEG", quality=quality)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def crop_position(value: object) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = math.nan
    if not 0 <= number <= 1:
        raise BackgroundError("crop must be a number from 0 to 1")
    return round(number, 3)


# -- reading pictures ------------------------------------------------------------------


def open_picture(data: bytes) -> Image.Image:
    """The uploaded picture, upright and in RGB. Refuses what the app does not support."""
    if data[4:8] == b"ftyp" and data[8:12] in _HEIF_BRANDS:
        kind = "AVIF" if data[8:12] == b"avif" else "HEIC"
        raise BackgroundError(f"{kind} isn't supported yet. {FORMAT_HINT}")
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format not in FORMATS:
                raise BackgroundError(f"{img.format} isn't supported. {FORMAT_HINT}")
            if img.width * img.height > MAX_PIXELS:
                raise BackgroundError("Image is larger than 8K")
            return ImageOps.exif_transpose(img).convert("RGB")
    except (UnidentifiedImageError, OSError) as e:
        raise BackgroundError(f"Not a supported image. {FORMAT_HINT} ({e})") from None


def signature(img: Image.Image) -> tuple[int, bytes]:
    """What a picture roughly looks like: its pattern of light and dark, and its colors."""
    gray = img.convert("L").resize((17, 16), Image.Resampling.LANCZOS).load()
    bits = 0
    for y in range(16):
        for x in range(16):
            bits = (bits << 1) | (gray[x + 1, y] > gray[x, y])
    return bits, img.resize((8, 8), Image.Resampling.BOX).tobytes()


def similar(a: tuple[int, bytes], b: tuple[int, bytes]) -> bool:
    """The same picture at another size or quality. A different crop does not count."""
    if (a[0] ^ b[0]).bit_count() > 20:
        return False
    return sum(abs(x - y) for x, y in zip(a[1], b[1], strict=True)) / len(a[1]) <= 10


_SIGNATURES: dict[tuple[str, int, int], tuple[int, bytes]] = {}


def _file_signature(path: Path) -> tuple[int, bytes]:
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key not in _SIGNATURES:
        with Image.open(path) as img:
            img.draft("RGB", (256, 256))  # decode a small version of a large JPEG
            _SIGNATURES[key] = signature(img.convert("RGB"))
    return _SIGNATURES[key]


# -- paintings -------------------------------------------------------------------------


def _clean(text: object) -> str:
    return " ".join(str(text or "").split())[:TEXT_LIMIT]


def _folder_name(text: object) -> str:
    name = " ".join(str(text or "").split())
    if not name.strip("."):
        raise BackgroundError("Give the folder a name")
    if len(name) > FOLDER_LIMIT:
        raise BackgroundError(f"A folder name can be at most {FOLDER_LIMIT} characters")
    if "/" in name or "\\" in name:
        raise BackgroundError("A folder name cannot contain / or \\")
    return name


def _stored_crop(entry: dict) -> float:
    try:
        return crop_position(entry.get("crop", CENTER))
    except BackgroundError:
        return CENTER


class Backgrounds:
    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def list(self) -> list[str]:
        if not self.dir.is_dir():
            return []
        return sorted(
            p.name for p in self.dir.glob("*.jpg") if p.is_file() and not p.name.endswith(".thumb.jpg")
        )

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
        return {"paintings": {}, "anchor": None, "folders": [], "shown": "", "trash": {}}

    def _save_meta(self, meta: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / (META_FILE + ".tmp")
        tmp.write_text(json.dumps(meta, indent=2, ensure_ascii=False))
        os.replace(tmp, self.dir / META_FILE)

    def info(self, name: str) -> dict:
        meta = self._meta()
        entry = meta["paintings"].get(name) or {}
        return {
            "title": entry.get("title") or Path(name).stem.replace("_", " "),
            "artist": entry.get("artist", ""),
            "in_rotation": entry.get("in_rotation", True) is not False,
            "folder": entry.get("folder") if entry.get("folder") in meta["folders"] else "",
            "fit": "whole" if entry.get("fit") == "whole" else "fill",
            "crop": _stored_crop(entry),
        }

    def update(
        self,
        name: str,
        title: str | None = None,
        artist: str | None = None,
        in_rotation: bool | None = None,
        folder: str | None = None,
        fit: str | None = None,
        crop: float | None = None,
    ) -> None:
        if fit is not None and fit not in FITS:
            raise BackgroundError("fit must be fill or whole")
        if crop is not None:
            crop = crop_position(crop)
        before = self.info(name)
        reframe = (fit is not None and fit != before["fit"]) or (crop is not None and crop != before["crop"])
        with _META_LOCK:
            meta = self._meta()
            if folder and folder not in meta["folders"]:
                raise BackgroundError("No such folder")
            entry = meta["paintings"].setdefault(name, {})
            if folder is not None:
                entry["folder"] = folder
            if fit is not None:
                entry["fit"] = fit
            if crop is not None:
                entry["crop"] = crop
            if title is not None:
                entry["title"] = _clean(title)
            if artist is not None:
                entry["artist"] = _clean(artist)
            if in_rotation is not None:
                entry["in_rotation"] = bool(in_rotation)
            self._save_meta(meta)
        if reframe:
            now = self.info(name)
            self._framed(name).unlink(missing_ok=True)
            with Image.open(self.dir / name) as img:
                thumb = frame_image(img.convert("RGB"), THUMB, now["fit"], now["crop"])
            _write_jpeg(thumb, self._thumb(name), 80)

    # -- folders --

    def folders(self) -> list[str]:
        return self._meta()["folders"]

    def shown_folder(self) -> str:
        """The folder on the Frame; empty for all paintings."""
        return self._meta()["shown"]

    def in_folder(self, folder: str) -> list[str]:
        """The paintings in ``folder``; all of them when it is empty."""
        if not folder:
            return self.list()
        paintings = self._meta()["paintings"]
        return [n for n in self.list() if (paintings.get(n) or {}).get("folder") == folder]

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

    def pick(self, period: int, now: datetime) -> str | None:
        """The painting rotation shows at ``now``. Stateless: it follows the clock, so a
        restart never repeats or skips more than one painting."""
        names = self.list()
        meta = self._meta()
        slot = slot_at(period, now)
        anchor = meta["anchor"] if isinstance(meta["anchor"], dict) else {}
        anchored = anchor.get("name") if anchor.get("period") == period else None
        if anchored not in names:
            anchored = None
        if anchored and anchor.get("slot") == slot:
            return anchored
        # An emptied folder must not leave the screen without paintings.
        members = self.in_folder(meta["shown"]) or names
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
        if path.parent != self.dir or path.name not in self.list():
            return path
        info = self.info(path.name)
        if info["fit"] == "fill" and info["crop"] == CENTER:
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
            _write_jpeg(frame_image(img.convert("RGB"), size, info["fit"], info["crop"]), framed, 92)
        return framed

    def _name(self, filename: str) -> str:
        stem = _SAFE.sub("-", Path(filename).stem.lower()).strip("-") or "background"
        name, n = f"{stem[:40]}.jpg", 2
        while (self.dir / name).exists() or (self.dir / "trash" / name).exists():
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
    ) -> str:
        crop = crop_position(crop)
        if fit not in FITS:
            raise BackgroundError("fit must be fill or whole")
        if folder and folder not in self.folders():
            raise BackgroundError("No such folder")
        img = open_picture(data)
        self.dir.mkdir(parents=True, exist_ok=True)
        name = self._name(filename)
        img.save(self.dir / name, "JPEG", quality=92)
        _write_jpeg(frame_image(img, THUMB, fit, crop), self._thumb(name), 80)
        self._framed(name).unlink(missing_ok=True)
        # A reused filename must not inherit the old title or choices.
        with _META_LOCK:
            meta = self._meta()
            meta["paintings"].pop(name, None)
            entry = {"title": _clean(title), "artist": _clean(artist), "folder": folder}
            entry = {k: v for k, v in entry.items() if v}
            if fit != "fill":
                entry["fit"] = fit
            if crop != CENTER:
                entry["crop"] = crop
            meta["paintings"][name] = entry
            self._save_meta(meta)
        return name

    def path(self, name: str, thumb: bool = False) -> Path | None:
        if name not in self.list():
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
        os.replace(path, trash / name)
        if self._thumb(name).is_file():
            os.replace(self._thumb(name), trash / self._thumb(name).name)
        self._framed(name).unlink(missing_ok=True)
        with _META_LOCK:
            meta = self._meta()
            entry = meta["paintings"].pop(name, None) or {}
            meta["trash"][name] = {**entry, "deleted": now.isoformat(timespec="seconds")}
            self._save_meta(meta)
        return True

    # -- trash --

    def trash(self, now: datetime | None = None) -> list[dict]:
        """What can still be restored, the latest first."""
        now = now or datetime.now().astimezone()
        items = []
        for name, entry in self._meta()["trash"].items():
            path = self.trash_path(name)
            if path is None:
                continue
            try:
                deleted = datetime.fromisoformat(entry["deleted"])
                left = deleted + timedelta(days=TRASH_DAYS) - now
            except (KeyError, TypeError, ValueError):
                deleted, left = now, timedelta(days=TRASH_DAYS)
            items.append(
                {
                    "id": name,
                    "title": entry.get("title") or Path(name).stem.replace("_", " "),
                    "artist": entry.get("artist", ""),
                    "deleted": deleted.isoformat(timespec="seconds"),
                    "days_left": max(math.ceil(left.total_seconds() / 86400), 0),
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
        path = self.trash_path(name)
        if path is None:
            return None
        back = self._name(name) if (self.dir / name).exists() else name
        thumb = self.trash_path(name, thumb=True)
        os.replace(path, self.dir / back)
        if thumb:
            os.replace(thumb, self._thumb(back))
        with _META_LOCK:
            meta = self._meta()
            entry = meta["trash"].pop(name, {})
            entry.pop("deleted", None)
            if entry.get("folder") not in meta["folders"]:
                entry.pop("folder", None)
            meta["paintings"][back] = entry
            self._save_meta(meta)
        return back

    def purge(self, name: str) -> bool:
        """Delete a painting in the trash for good."""
        with _META_LOCK:
            meta = self._meta()
            if meta["trash"].pop(name, None) is None:
                return False
            (self.dir / "trash" / name).unlink(missing_ok=True)
            (self.dir / "trash" / self._thumb(name).name).unlink(missing_ok=True)
            self._save_meta(meta)
        return True

    def empty_trash(self) -> None:
        for name in list(self._meta()["trash"]):
            self.purge(name)

    def expire_trash(self, now: datetime | None = None) -> None:
        for item in self.trash(now):
            if item["days_left"] == 0:
                self.purge(item["id"])
                log.info("Removed from the trash after %d days: %s", TRASH_DAYS, item["id"])

    # -- duplicates --

    def look_alikes(self, img: Image.Image) -> list[dict]:
        wanted = signature(img)
        found = []
        for name in self.list():
            try:
                if similar(wanted, _file_signature(self.dir / name)):
                    found.append({"id": name, "title": self.info(name)["title"]})
            except OSError:
                continue
        return found

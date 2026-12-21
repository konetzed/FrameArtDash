"""The art browser: search the sources, show thumbnails, add a work to the paintings, fetch daily."""

from __future__ import annotations

import asyncio
import collections
import io
import logging
import random
import secrets
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageOps, UnidentifiedImageError

from frameartdash.art import iiif
from frameartdash.art.net import IMAGE_LIMIT, Fetcher, FetchError, valid_host
from frameartdash.art.sources import BUILTIN, Source, Work, clean_text, https_only
from frameartdash.art.store import MAX_CUSTOM, MAX_HOSTS, SEEN_LIMIT, ArtConfig
from frameartdash.backgrounds import FORMATS, MAX_PIXELS, BackgroundError, Backgrounds

log = logging.getLogger(__name__)

SUBJECTS = {
    "": "",
    "landscape": "landscape",
    "seascape": "sea",
    "impressionism": "impressionism",
    "still-life": "still life",
    "abstract": "abstract",
    "space": "",
}
PER_PAGE = 12
THUMB_SIDE = 480
THUMB_LIMIT = 8 * 1024 * 1024
THUMB_CACHE = 300
LISTING_SECONDS = 15 * 60
MAX_SIDE = 4096  # more than a 4K screen can show; larger pictures are made smaller on the way in
FOLDER_DEFAULT = "Daily art"


def _too_big(img: Image.Image) -> bool:
    """More pixels than is safe to decode. A JPEG can be read at a smaller size, so it may be larger,
    but even then a very large one costs hundreds of megabytes, so only twice the upload limit."""
    limit = MAX_PIXELS * 2 if img.format in ("JPEG", "MPO") else MAX_PIXELS
    return img.width * img.height > limit


def _applies(source: Source, subject: str) -> bool:
    if source.only_for is None:
        return subject != "space"
    return subject in source.only_for


def make_thumb(data: bytes) -> bytes:
    """A small JPEG made from whatever a source sent, which is never passed on as it came."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format not in FORMATS or _too_big(img):
                raise FetchError("Not a picture that can be shown")
            img.draft("RGB", (THUMB_SIDE * 2, THUMB_SIDE * 2))
            small = ImageOps.exif_transpose(img).convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, ValueError):
        raise FetchError("Not a picture that can be shown") from None
    small.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    small.save(out, "JPEG", quality=75)
    return out.getvalue()


def prepare(data: bytes) -> bytes:
    """The picture as the painting library can take it: not larger than a 4K screen can use."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format not in FORMATS or _too_big(img):
                raise FetchError("The source did not send a picture the app can use")
            if max(img.size) <= MAX_SIDE:
                return data
            profile = img.info.get("icc_profile") if img.mode == "RGB" else None
            img.draft("RGB", (MAX_SIDE, MAX_SIDE))
            big = ImageOps.exif_transpose(img).convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, ValueError):
        raise FetchError("The source did not send a picture the app can use") from None
    big.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    big.save(out, "JPEG", quality=95, **({"icc_profile": profile} if profile else {}))
    return out.getvalue()


class Keeper:
    """What the paintings need to stay as they are on the Frame while the set of them changes.

    The app gives its own: which painting is on the screen, how to keep it there for the rest of its
    time, and which one is chosen as the background. This one does nothing.
    """

    def current(self) -> str | None:
        return None

    def keep(self, shown: str | None) -> None:
        pass

    def selected(self) -> str:
        return ""


class ArtBrowser:
    def __init__(
        self,
        data_dir: Path,
        library: Backgrounds,
        fetcher: Fetcher | None = None,
        keeper: Keeper | None = None,
    ) -> None:
        self.config = ArtConfig(data_dir / "art_sources.json")
        self.library = library
        self.keeper = keeper or Keeper()
        self._adding: set[tuple[str, str]] = set()
        self.fetcher = fetcher or Fetcher()
        self._listings: dict[str, tuple[float, iiif.Listing]] = {}
        self._thumbs: collections.OrderedDict[tuple[str, str], bytes] = collections.OrderedDict()
        self._downloads = asyncio.Semaphore(2)
        self._thumb_gate = asyncio.Semaphore(6)
        self._decode = asyncio.Semaphore(2)  # pictures being decoded, thumbnails and new works together
        self._daily_lock = asyncio.Lock()

    async def close(self) -> None:
        await self.fetcher.close()

    # -- the sources --

    def sources(self, config: dict | None = None) -> list[Source]:
        config = config or self.config.load()
        found: list[Source] = [cls(self.fetcher) for cls in BUILTIN]
        found += [iiif.IIIFSource(self.fetcher, entry) for entry in config["custom"]]
        return found

    def _source(self, source_id: str, config: dict | None = None) -> Source:
        for source in self.sources(config):
            if source.id == source_id:
                return source
        raise FetchError("There is no such source")

    def describe(self) -> dict:
        config = self.config.load()
        listed = []
        for source in self.sources(config):
            item = {
                "id": source.id,
                "name": source.name,
                "builtin": source.builtin,
                "enabled": config["enabled"].get(source.id, True),
                "hosts": sorted(source.hosts),
                "only_for": sorted(source.only_for) if source.only_for is not None else None,
            }
            if isinstance(source, iiif.IIIFSource):
                item |= {"url": source.url, "unknown_ok": source.unknown_ok}
            listed.append(item)
        return {"sources": listed, "daily": config["daily"], "daily_last": config["daily_last"]}

    def set_enabled(self, source_id: str, enabled: bool) -> None:
        self._source(source_id)
        self.config.change(lambda c: c["enabled"].__setitem__(source_id, enabled))

    def set_unknown_ok(self, source_id: str, allowed: bool) -> None:
        def edit(config: dict) -> None:
            entry = next((e for e in config["custom"] if e["id"] == source_id), None)
            if entry is None:
                raise FetchError("There is no such source of your own")
            entry["unknown_ok"] = allowed

        self.config.change(edit)

    def allow_host(self, source_id: str, host: object) -> str:
        name = valid_host(host)
        if name is None:
            raise FetchError("That is not a public site name")

        def edit(config: dict) -> None:
            entry = next((e for e in config["custom"] if e["id"] == source_id), None)
            if entry is None:
                raise FetchError("There is no such source of your own")
            if len(entry["hosts"]) >= MAX_HOSTS and name not in entry["hosts"]:
                raise FetchError(f"A source can use at most {MAX_HOSTS} sites")
            entry["hosts"] = sorted({*entry["hosts"], name})

        self.config.change(edit)
        return name

    def remove_custom(self, source_id: str) -> None:
        def edit(config: dict) -> None:
            if not any(e["id"] == source_id for e in config["custom"]):
                raise FetchError("There is no such source of your own")
            config["custom"] = [e for e in config["custom"] if e["id"] != source_id]
            config["enabled"].pop(source_id, None)

        self.config.change(edit)
        self._listings.pop(source_id, None)

    # -- adding a source of your own --

    @staticmethod
    def _site_of(url: object) -> tuple[str, str]:
        """The address and its site, if it is an https address on a public site name."""
        if not isinstance(url, str) or not url.strip():
            raise FetchError("Enter the address of a IIIF collection or manifest")
        parts = urlsplit(url.strip())
        if parts.scheme != "https":
            raise FetchError("Only https addresses are allowed")
        try:
            port = parts.port
        except ValueError:
            port = -1
        if parts.username is not None or parts.password is not None or port not in (None, 443):
            raise FetchError("Leave out the login and the port: only plain https addresses are allowed")
        host = valid_host(parts.hostname)
        if not host or len(url) > 1000:
            raise FetchError(
                "That is not a public site name. Art sources must be on the public internet, not your own network."
            )
        return url.strip(), host

    async def check_custom(self, url: object) -> dict:
        """Look at an address without keeping anything: what it holds and which sites it uses."""
        address, host = self._site_of(url)
        listing = await iiif.load(self.fetcher, address, {host})
        sites = {host, *listing.hosts}
        first = listing.works[0]
        manifest = first.id.split("|")[1] if first.id.startswith(("m|", "c|")) else ""
        if listing.kind == "collection" and manifest and urlsplit(manifest).hostname == host:
            try:  # one manifest shows where the pictures themselves are kept
                sites |= iiif.picture_sites(await self.fetcher.json(manifest, {host}), manifest)
            except FetchError:
                pass
        counts = collections.Counter(w.rights for w in listing.works)
        if len(sites) > MAX_HOSTS:
            raise FetchError(f"That collection uses more than {MAX_HOSTS} different sites")
        return {
            "name": listing.name,
            "kind": listing.kind,
            "url": address,
            "count": len(listing.works),
            "rights": {k: counts.get(k, 0) for k in ("open", "unknown", "closed")},
            "hosts": sorted(sites),
        }

    async def add_custom(self, name: object, url: object, hosts: object, unknown_ok: object) -> dict:
        address, host = self._site_of(url)
        approved = (
            sorted({h for h in (valid_host(h) for h in hosts if isinstance(h, str)) if h} | {host})
            if isinstance(hosts, list)
            else [host]
        )
        if len(approved) > MAX_HOSTS:
            raise FetchError(f"A source can use at most {MAX_HOSTS} sites")
        entry = {
            "id": "iiif-" + secrets.token_hex(4),
            "name": clean_text(name, 60),
            "url": address,
            "hosts": approved,
            "unknown_ok": unknown_ok is True,
            "added": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        listing = await iiif.load(self.fetcher, address, set(approved))
        entry["name"] = entry["name"] or clean_text(listing.name, 60) or "IIIF source"

        def edit(config: dict) -> None:
            if len(config["custom"]) >= MAX_CUSTOM:
                raise FetchError(f"You can add at most {MAX_CUSTOM} sources of your own")
            config["custom"].append(entry)

        self.config.change(edit)
        self._listings[entry["id"]] = (time.monotonic(), listing)
        return {"id": entry["id"], "name": entry["name"]}

    async def _listing(self, source: iiif.IIIFSource) -> iiif.Listing:
        kept = self._listings.get(source.id)
        if kept and time.monotonic() - kept[0] < LISTING_SECONDS:
            return kept[1]
        listing = await iiif.load(self.fetcher, source.url, source.hosts)
        self._listings[source.id] = (time.monotonic(), listing)
        return listing

    # -- searching --

    async def _search_one(
        self, source: Source, query: str, subject: str, page: int, per_page: int, paintings: bool
    ):
        if isinstance(source, iiif.IIIFSource):
            works = (await self._listing(source)).works
            words = query.lower().split()
            if words:
                works = [w for w in works if all(x in f"{w.title} {w.artist}".lower() for x in words)]
            start = (page - 1) * per_page
            return works[start : start + per_page], start + per_page < len(works)
        words = " ".join(x for x in (query, SUBJECTS.get(subject, "")) if x) or source.default_query
        return await source.search(words, page, per_page, paintings)

    async def search(
        self, query: object, subject: object, source_ids: list[str], page: object, paintings: bool = False
    ) -> dict:
        query = clean_text(query, 100)
        subject = subject if isinstance(subject, str) and subject in SUBJECTS else ""
        page = page if isinstance(page, int) and 1 <= page <= 1000 else 1
        paintings = paintings is True and subject != "space"  # space pictures are never paintings
        config = self.config.load()
        chosen = [
            s
            for s in self.sources(config)
            if config["enabled"].get(s.id, True)
            and (not source_ids or s.id in source_ids)
            and _applies(s, subject)
            and not (paintings and s.no_paintings)
        ]
        per_page = PER_PAGE if len(chosen) <= 1 else max(4, PER_PAGE // len(chosen))
        answers = await asyncio.gather(
            *(self._search_one(s, query, subject, page, per_page, paintings) for s in chosen),
            return_exceptions=True,
        )
        have = self.library.credited()
        lists, errors, more = [], {}, False
        for source, answer in zip(chosen, answers, strict=True):
            if isinstance(answer, FetchError):
                errors[source.id] = str(answer)
            elif isinstance(answer, BaseException):
                log.warning("Art source %s failed: %s", source.id, type(answer).__name__)
                errors[source.id] = f"{source.name} did not answer as expected"
            else:
                works, source_more = answer
                more = more or source_more
                lists.append([self._shown(source, w, have) for w in works])
        merged = [w for group in _interleave(lists) for w in group]
        return {"works": merged, "more": more, "errors": errors, "sources": [s.id for s in chosen]}

    @staticmethod
    def _shown(source: Source, work: Work, have: dict) -> dict:
        return {
            **work.as_dict(),
            "source": source.id,
            "source_name": source.name,
            "have": (source.id, work.id) in have,
        }

    # -- pictures --

    async def thumb(self, source_id: str, url: str, work_id: str = "") -> bytes:
        """A small picture, by address or, for a listing that gave none, by work (IIIF sources only)."""
        source = self._source(source_id)
        key = (source_id, url or f"work:{work_id}")
        if key in self._thumbs:
            self._thumbs.move_to_end(key)
            return self._thumbs[key]
        if not url:
            if not (isinstance(source, iiif.IIIFSource) and 0 < len(work_id) <= 1100):
                raise FetchError("No picture")
            async with self._thumb_gate:
                url = await source.thumb_url(work_id)
        async with self._thumb_gate:
            data = await self.fetcher.get(url, source.hosts, THUMB_LIMIT, "image/*", source.headers)
        async with self._decode:
            small = await asyncio.to_thread(make_thumb, data)
        self._thumbs[key] = small
        while len(self._thumbs) > THUMB_CACHE:
            self._thumbs.popitem(last=False)
        return small

    async def add(self, source_id: str, work_id: object, folder: str = "", fit: str = "fill") -> dict:
        """Fetch one work into the paintings. A work already there is not fetched twice."""
        config = self.config.load()
        source = self._source(source_id, config)
        if not isinstance(work_id, str) or not work_id or len(work_id) > 1100:
            raise FetchError("That is not a work from this source")
        if not config["enabled"].get(source.id, True):
            raise FetchError(f"{source.name} is switched off")
        if folder and folder not in self.library.folders():  # before anything is downloaded
            raise FetchError("That folder no longer exists. Choose another one and try again.")
        key = (source.id, work_id)
        if (existing := self.library.credited().get(key)) is not None:
            return {"name": existing, "existing": True}
        if key in self._adding:
            raise FetchError("That work is already being added")
        self._adding.add(key)
        try:
            return await self._add(source, work_id, folder, fit)
        finally:
            self._adding.discard(key)

    async def _add(self, source: Source, work_id: str, folder: str, fit: str) -> dict:
        async with self._downloads:
            try:
                work, urls = await source.resolve(work_id)
            except FetchError:
                raise
            except Exception as e:  # noqa: BLE001 - a source that answers in a shape we did not expect
                log.warning("Art source %s answered oddly: %s", source.id, type(e).__name__)
                raise FetchError(f"{source.name} did not answer as expected") from None
            data, failure = None, None
            for url in urls[:4]:
                try:
                    data = await self.fetcher.get(url, source.hosts, IMAGE_LIMIT, "image/*", source.headers)
                    break
                except FetchError as e:
                    failure = e
        if data is None:
            raise failure or FetchError("This work has no picture to fetch")
        async with self._decode:
            data = await asyncio.to_thread(prepare, data)
        credit = {
            "source": source.name,
            "source_id": source.id,
            "work": work_id,
            "page": https_only(work.page),
            "rights": work.rights,
        }

        def store() -> str:
            shown = self.keeper.current()  # a new painting must not change the one on the screen
            name = self.library.add(
                f"{work.title}.jpg", data, work.title, work.artist, folder, fit, credit=credit
            )
            self.keeper.keep(shown)
            return name

        try:
            name = await asyncio.to_thread(store)
        except BackgroundError as e:
            raise FetchError(str(e)) from None
        return {"name": name, "existing": False}

    # -- the daily fetch --

    def set_daily(self, values: dict) -> dict:
        def edit(config: dict) -> None:
            config["daily"] = {**config["daily"], **{k: v for k, v in values.items() if k in config["daily"]}}

        return self.config.change(edit)["daily"]

    def _folder_for(self, wanted: str) -> str:
        for existing in self.library.folders():
            if existing.casefold() == wanted.casefold():
                return existing
        try:
            return self.library.add_folder(wanted)
        except BackgroundError as e:
            raise FetchError(str(e)) from None

    async def daily_once(self, now: datetime | None = None, force: bool = False) -> dict | None:
        """Fetch today's work, unless that was done already. Returns what was added."""
        if self._daily_lock.locked():
            raise FetchError("A daily fetch is already running")
        async with self._daily_lock:
            return await self._daily_once(now, force)

    async def _daily_once(self, now: datetime | None, force: bool) -> dict | None:
        config = self.config.load()
        daily = config["daily"]
        today = (now or datetime.now().astimezone()).date().isoformat()
        if not force and (not daily["enabled"] or config["daily_last"] == today):
            return None
        seen = set(config["daily_seen"])
        pick = None
        for page in random.sample(range(1, 6), 3):
            found = await self.search(
                daily["query"], daily["subject"], daily["sources"], page, daily["paintings"]
            )
            fresh = [w for w in found["works"] if not w["have"] and f"{w['source']}|{w['id']}" not in seen]
            # A picture wider than tall fills the screen best; one of unknown size is as good as any.
            wide = [w for w in fresh if w["width"] >= 1.2 * w["height"] > 0 or not w["width"]]
            if chosen := wide or fresh:
                pick = random.choice(chosen)
                break
        if pick is None:
            raise FetchError("No new work was found for the daily fetch")
        added = await self.add(
            pick["source"], pick["id"], self._folder_for(daily["folder"] or FOLDER_DEFAULT)
        )

        def record(config: dict) -> None:
            config["daily_seen"] = [*config["daily_seen"], f"{pick['source']}|{pick['id']}"][-SEEN_LIMIT:]
            config["daily_files"] = [*config["daily_files"], added["name"]]
            config["daily_last"] = today

        stored = self.config.change(record)
        self._prune(stored)
        log.info("Daily art: added %s from %s", pick["title"], pick["source_name"])
        return {**pick, "name": added["name"]}

    def _prune(self, config: dict) -> None:
        """Keep the newest ``keep`` of the works fetched daily. Nothing else is ever touched, and a
        work that was moved to another folder is kept: that is someone saying they like it. A work that
        is on the screen or chosen as the background is left for a later day, like the page's own delete."""
        keep, files = config["daily"]["keep"], config["daily_files"]
        older = files[:-keep] if len(files) > keep else []
        folder = self._folder_for(config["daily"]["folder"] or FOLDER_DEFAULT)
        _, meta = self.library.snapshot()
        shown, chosen = self.keeper.current(), Path(self.keeper.selected()).name
        waiting = []
        for name in older:
            if name in (shown, chosen):
                waiting.append(name)
            elif self.library.info(name, meta)["folder"] == folder:
                self.library.delete(name)
        self.keeper.keep(shown)
        self.config.change(lambda c: c.__setitem__("daily_files", [*waiting, *c["daily_files"][-keep:]]))

    async def daily_loop(self) -> None:
        while True:
            try:
                await self.daily_once()
            except FetchError as e:
                log.info("Daily art: %s", e)
            except Exception as e:  # noqa: BLE001 - the loop must keep going
                log.warning("Daily art failed: %s", type(e).__name__)
            await asyncio.sleep(3600)


def _interleave(lists: list[list[dict]]) -> list[list[dict]]:
    """One work from each source in turn, so no source fills the page."""
    longest = max((len(x) for x in lists), default=0)
    return [[x[i] for x in lists if i < len(x)] for i in range(longest)]

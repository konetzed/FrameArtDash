"""Sources the user adds: a IIIF collection or manifest (Presentation API 2 and 3).

IIIF is the format many museums and libraries publish their pictures in. A collection lists works
(manifests), a manifest lists pictures (canvases). Everything in these documents is written by
someone else, so it is read defensively: a field of the wrong kind is ignored, never trusted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from frameartdash.art.net import Fetcher, FetchError, valid_host
from frameartdash.art.sources import Source, Work, clean_text, https_only

MAX_WORKS = 400
MAX_PAGES = 5  # pages of one collection that are followed
MAX_SUBCOLLECTIONS = 8
_OPEN_RIGHTS = (
    "creativecommons.org/publicdomain/zero/",
    "creativecommons.org/publicdomain/mark/",
    "rightsstatements.org/vocab/noc-us/",
    "rightsstatements.org/vocab/noc-oklr/",
    "rightsstatements.org/vocab/nkc/",
)
_ARTIST_LABEL = re.compile(r"(creator|artist|author|maker|painter)s?", re.IGNORECASE)


def lang_text(value: object, limit: int = 200) -> str:
    """Text from a IIIF label: a string, a list of them or of ``{"@value": ...}``, or ``{"en": [...]}``."""
    if isinstance(value, str):
        return clean_text(value, limit)
    if isinstance(value, dict):
        if "@value" in value:
            return lang_text(value["@value"], limit)
        for key in ("en", "none", *value):
            if key in value:
                if text := lang_text(value[key], limit):
                    return text
        return ""
    if isinstance(value, list):
        for item in value:
            if text := lang_text(item, limit):
                return text
    return ""


def rights_class(value: object) -> str:
    """open (public domain or CC0), closed (anything else said) or unknown (nothing said)."""
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("id") or value.get("@id")
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    text = value.strip().lower().split("://", 1)[-1]
    return "open" if text.startswith(_OPEN_RIGHTS) else "closed"


def _id(node: object) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        value = node.get("id") or node.get("@id")
        return value if isinstance(value, str) else ""
    return ""


def _kind(node: dict) -> str:
    kind = node.get("type") or node.get("@type") or ""
    if isinstance(kind, list):
        kind = kind[0] if kind else ""
    return str(kind).split(":")[-1].lower()


def _first(value: object) -> object:
    return value[0] if isinstance(value, list) and value else value


def image_service(body: object) -> str:
    """The base address of the image server behind a picture, or nothing."""
    body = _first(body)
    if not isinstance(body, dict):
        return ""
    services = body.get("service") or body.get("services")
    for node in services if isinstance(services, list) else [services]:
        if not isinstance(node, dict):
            continue
        # Version 3 says what it is; version 2 says it in its profile or its context.
        hints = f"{_kind(node)} {node.get('profile', '')} {node.get('@context', '')}".lower().replace(" ", "")
        if "imageservice" in hints or "iiif.io/api/image" in hints:
            return _id(node).rstrip("/")
    return ""


def canvas_body(canvas: dict) -> dict:
    """The picture on a canvas, for either version of the format."""
    if isinstance(canvas.get("images"), list) and canvas["images"]:  # version 2
        resource = _first(canvas["images"])
        return (
            resource.get("resource")
            if isinstance(resource, dict) and isinstance(resource.get("resource"), dict)
            else {}
        )
    pages = canvas.get("items")  # version 3: annotation pages holding annotations
    page = _first(pages)
    annotation = _first(page.get("items")) if isinstance(page, dict) else None
    body = _first(annotation.get("body")) if isinstance(annotation, dict) else None
    if isinstance(body, dict) and _kind(body) == "choice":
        body = _first(body.get("items"))
    return body if isinstance(body, dict) else {}


def _thumb(node: dict, body: dict) -> str:
    given = _id(_first(node.get("thumbnail")))
    if https_only(given):
        return given
    service = image_service(body)
    if https_only(service):
        return f"{service}/full/!400,400/0/default.jpg"
    return ""


def _metadata_artist(doc: dict) -> str:
    for pair in doc.get("metadata") or []:
        if isinstance(pair, dict) and _ARTIST_LABEL.fullmatch(lang_text(pair.get("label"), 40)):
            if text := lang_text(pair.get("value"), 120):
                return text
    return ""


def _homepage(doc: dict) -> str:
    for key in ("homepage", "related"):
        for node in doc.get(key) if isinstance(doc.get(key), list) else [doc.get(key)]:
            if https_only(_id(node)):
                return _id(node)
    return ""


def canvases(doc: dict) -> list[dict]:
    if isinstance(doc.get("sequences"), list) and doc["sequences"]:  # version 2
        sequence = doc["sequences"][0]
        found = sequence.get("canvases") if isinstance(sequence, dict) else None
    else:
        found = doc.get("items")
    return [c for c in found if isinstance(c, dict)] if isinstance(found, list) else []


def picture_sites(doc: dict, url: str) -> set[str]:
    """The sites the first picture of a manifest and its small copy are kept on."""
    sites = set()
    for work, canvas in zip(manifest_works(doc, url)[:1], canvases(doc)[:1], strict=False):
        body = canvas_body(canvas)
        for found in (work.thumb, image_service(body), _id(body)):
            if name := valid_host(urlsplit(found).hostname):
                sites.add(name)
    return sites


@dataclass
class Listing:
    name: str
    kind: str  # collection or manifest
    works: list[Work]
    hosts: set[str] = field(default_factory=set)  # sites its documents point at


def manifest_works(doc: dict, manifest_url: str) -> list[Work]:
    """One work for each picture in a manifest."""
    label = lang_text(doc.get("label"))
    artist = _metadata_artist(doc)
    shared = rights_class(doc.get("rights") or doc.get("license"))
    page = _homepage(doc) or https_only(manifest_url)
    works = []
    for index, canvas in enumerate(canvases(doc)[:MAX_WORKS]):
        body = canvas_body(canvas)
        own = rights_class(canvas.get("rights") or canvas.get("license"))
        works.append(
            Work(
                id=f"c|{manifest_url}|{index}",
                title=lang_text(canvas.get("label")) or (f"{label} ({index + 1})" if label else "Untitled"),
                artist=artist,
                thumb=_thumb(canvas, body) or _thumb(doc, {}),
                page=page,
                rights=own if own != "unknown" else shared,
                width=int(canvas["width"]) if isinstance(canvas.get("width"), int) else 0,
                height=int(canvas["height"]) if isinstance(canvas.get("height"), int) else 0,
            )
        )
    return works


def _collection_entries(doc: dict) -> tuple[list[dict], list[str]]:
    """The manifests and the sub-collections a collection lists."""
    manifests, collections = [], []
    members = []
    for key in ("items", "manifests", "members", "collections"):
        if isinstance(doc.get(key), list):
            members += [m for m in doc[key] if isinstance(m, dict)]
    for member in members:
        kind = _kind(member)
        if kind == "manifest" or (not kind and member.get("@id")):
            manifests.append(member)
        elif kind == "collection" and _id(member):
            collections.append(_id(member))
    return manifests, collections


def _next(doc: dict) -> str:
    for key in ("first", "next"):
        if address := _id(doc.get(key)):
            return address
    return ""


async def load(fetcher: Fetcher, url: str, hosts: set[str] | frozenset[str]) -> Listing:
    """What a collection or manifest address offers. Sites outside ``hosts`` are noted, not visited."""
    doc = await fetcher.json(url, hosts)
    if not isinstance(doc, dict):
        raise FetchError("That is not a IIIF collection or manifest")
    kind = _kind(doc)
    seen: set[str] = set()

    def note(address: str) -> None:
        if name := valid_host(urlsplit(address).hostname):
            seen.add(name)

    if kind == "manifest" or (canvases(doc) and kind != "collection"):
        works = manifest_works(doc, url)
        if not works:
            raise FetchError("That manifest has no pictures")
        for w, canvas in zip(works[:20], canvases(doc)[:20], strict=False):
            body = canvas_body(canvas)
            for address in (w.thumb, image_service(body), _id(body)):
                note(address)
        return Listing(lang_text(doc.get("label")) or "IIIF manifest", "manifest", works, seen)
    if kind != "collection":
        raise FetchError("That is not a IIIF collection or manifest")

    works: list[Work] = []

    def take(node: dict) -> None:
        for m in _collection_entries(node)[0]:
            address = _id(m)
            if not https_only(address) or len(works) >= MAX_WORKS:
                continue
            note(address)
            thumb = _thumb(m, {})
            note(thumb)
            works.append(
                Work(
                    id=f"m|{address}",
                    title=lang_text(m.get("label")) or "Untitled",
                    thumb=thumb,
                    page=_homepage(m) or address,
                    rights=rights_class(m.get("rights") or m.get("license")),
                )
            )

    async def read(address: str) -> dict | None:
        note(address)
        if urlsplit(address).hostname not in hosts:
            return None  # a site nobody approved is only noted, for the user to decide on
        try:
            node = await fetcher.json(address, hosts)
        except FetchError:
            return None
        return node if isinstance(node, dict) else None

    take(doc)
    node, followed = doc, 0
    while (address := _next(node)) and followed < MAX_PAGES and len(works) < MAX_WORKS:
        followed += 1
        if (node := await read(address)) is None:
            break
        take(node)
    for address in _collection_entries(doc)[1][:MAX_SUBCOLLECTIONS]:
        if len(works) < MAX_WORKS and (sub := await read(address)) is not None:
            take(sub)
    if not works:
        raise FetchError("That collection lists no works")
    return Listing(lang_text(doc.get("label")) or "IIIF collection", "collection", works, seen)


def small_copy(url: str) -> str:
    """The address of a thumbnail-sized copy of a picture that ``resolve`` named, if the site can make one."""
    big = "/full/!3840,3840/0/default.jpg"
    return url[: -len(big)] + "/full/!480,480/0/default.jpg" if url.endswith(big) else url


class IIIFSource(Source):
    """A source the user added. ``hosts`` are the sites they approved for it."""

    builtin = False

    def __init__(self, fetcher: Fetcher, entry: dict) -> None:
        super().__init__(fetcher)
        self.id = str(entry["id"])
        self.name = str(entry["name"])
        self.url = str(entry["url"])
        self.hosts = frozenset(entry["hosts"])
        self.unknown_ok = bool(entry.get("unknown_ok"))
        self.default_query = ""

    async def search(self, query, page, per_page):
        # The listing is kept by the browser; see ArtBrowser.
        raise NotImplementedError

    async def resolve(self, work_id):
        kind, _, rest = work_id.partition("|")
        if kind == "m":
            url, index = rest, 0
        elif kind == "c":
            url, _, number = rest.rpartition("|")
            if not (number.isascii() and number.isdecimal() and len(number) < 6):
                raise FetchError("That is not a work from this source")
            index = int(number)
        else:
            raise FetchError("That is not a work from this source")
        doc = await self._json(url)
        if not isinstance(doc, dict):
            raise FetchError("That is not a IIIF manifest")
        works = manifest_works(doc, url)
        if index >= len(works):
            raise FetchError("That picture is no longer in the manifest")
        work, canvas = works[index], canvases(doc)[index]
        if work.rights == "closed" or (work.rights == "unknown" and not self.unknown_ok):
            say = (
                "has no rights statement"
                if work.rights == "unknown"
                else "is not marked public domain or CC0"
            )
            raise FetchError(f"This work {say}")
        body = canvas_body(canvas)
        service = image_service(body)
        urls = []
        if https_only(service):
            urls.append(f"{service}/full/!3840,3840/0/default.jpg")
        if https_only(_id(body)):
            urls.append(_id(body))
        if not urls:
            raise FetchError("This work has no picture to fetch")
        return work, urls

    async def thumb_url(self, work_id: str) -> str:
        """Where a small picture of a work is, for a listing that gave none. Same rules as ``resolve``."""
        _, urls = await self.resolve(work_id)
        return small_copy(urls[0])

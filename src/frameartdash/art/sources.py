"""The built-in sources: collections that publish their public-domain works through an open API.

Each source says which sites it talks to (``hosts``): nothing else is ever fetched for it. A source
searches, and later, given the id of one work from its own search, looks that work up again and says
where the full picture is. Titles and names are text from other people's servers: they are cleaned
here, and escaped wherever they are shown.
"""

from __future__ import annotations

import asyncio
import html
import re
from dataclasses import asdict, dataclass
from urllib.parse import quote, urlencode

from frameartdash.art.net import Fetcher, FetchError

TEXT_LIMIT = 200
_TAGS = re.compile(r"<[^>]*>")
_SPACE = re.compile(r"\s+")


def clean_text(value: object, limit: int = TEXT_LIMIT) -> str:
    """Plain text from a field that may hold markup, a number or nothing."""
    if not isinstance(value, str | int | float) or isinstance(value, bool):
        return ""
    text = html.unescape(_TAGS.sub(" ", str(value)))
    text = "".join(ch for ch in text if ch.isprintable() or ch in " \t\n")
    return _SPACE.sub(" ", text).strip()[:limit]


def https_only(value: object) -> str:
    """The address if it is an https one, else nothing. For links shown to the user."""
    return value if isinstance(value, str) and value.startswith("https://") and len(value) < 1000 else ""


def as_int(value: object) -> int:
    try:
        return max(0, int(value))  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class Work:
    id: str  # what the source gave it; handed back to look the work up again
    title: str
    artist: str = ""
    date: str = ""
    thumb: str = ""  # a small picture, on one of the source's sites
    page: str = ""  # where the source describes the work
    rights: str = "open"  # open, or unknown when the source said nothing
    width: int = 0
    height: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


class Source:
    id = ""
    name = ""
    hosts: frozenset[str] = frozenset()
    default_query = "painting"
    only_for: frozenset[str] | None = None  # subjects it answers to; None for all
    builtin = True
    headers: dict[str, str] = {}  # how the site asks to be told who is calling
    no_paintings = False  # holds no paintings at all, so "paintings only" leaves it out

    def __init__(self, fetcher: Fetcher) -> None:
        self.fetcher = fetcher

    async def _json(self, url: str):
        return await self.fetcher.json(url, self.hosts, headers=self.headers)

    async def search(
        self, query: str, page: int, per_page: int, paintings: bool = False
    ) -> tuple[list[Work], bool]:
        raise NotImplementedError

    async def resolve(self, work_id: str) -> tuple[Work, list[str]]:
        """The work again, and the addresses of its picture, best first."""
        raise NotImplementedError


def _number(work_id: str) -> int:
    if not re.fullmatch(r"[0-9]{1,12}", work_id):
        raise FetchError("That is not a work from this source")
    return int(work_id)


class Met(Source):
    id = "met"
    name = "Met Museum"
    hosts = frozenset({"collectionapi.metmuseum.org", "images.metmuseum.org"})
    API = "https://collectionapi.metmuseum.org/public/collection"

    def _work(self, o: dict, paintings: bool = False) -> Work | None:
        small, big = https_only(o.get("primaryImageSmall")), https_only(o.get("primaryImage"))
        if (
            o.get("isPublicDomain") is not True
            or not (small or big)
            or not isinstance(o.get("objectID"), int)
        ):
            return None
        # The search's own medium filter also matches "underglaze painting" on a vase, so each object is
        # checked too: classed as a painting, or named one where the American Wing leaves the class blank.
        if paintings and o.get("classification") != "Paintings" and o.get("objectName") != "Painting":
            return None
        return Work(
            id=str(o["objectID"]),
            title=clean_text(o.get("title")) or "Untitled",
            artist=clean_text(o.get("artistDisplayName")),
            date=clean_text(o.get("objectDate"), 60),
            thumb=small or big,
            page=https_only(o.get("objectURL")),
        )

    async def search(self, query, page, per_page, paintings=False):
        params = {"q": query, "hasImages": "true", "isPublicDomain": "true", "limit": per_page}
        params["offset"] = (page - 1) * per_page
        if paintings:
            params["medium"] = "Paintings"
        found = await self._json(f"{self.API}/v1.1/search?{urlencode(params)}")
        ids = [i for i in (found.get("objectIDs") or []) if isinstance(i, int)][:per_page]
        total = as_int(found.get("total"))
        gate = asyncio.Semaphore(6)

        async def one(object_id: int) -> Work | None:
            async with gate:
                try:
                    return self._work(await self._json(f"{self.API}/v1/objects/{object_id}"), paintings)
                except FetchError:
                    return None  # one missing object is not worth failing the page

        works = [w for w in await asyncio.gather(*(one(i) for i in ids)) if w]
        return works, params["offset"] + len(ids) < total

    async def resolve(self, work_id):
        o = await self._json(f"{self.API}/v1/objects/{_number(work_id)}")
        work = self._work(o)
        if work is None:
            raise FetchError("That work is not open access")
        return work, [
            u for u in (https_only(o.get("primaryImage")), https_only(o.get("primaryImageSmall"))) if u
        ]


class AIC(Source):
    id = "aic"
    name = "Art Institute of Chicago"
    hosts = frozenset({"api.artic.edu", "www.artic.edu"})
    # The museum's API terms ask for this header, and its picture server turns away callers without it.
    headers = {"AIC-User-Agent": "FrameArtDash (https://github.com/konetzed/FrameArtDash)"}
    API = "https://api.artic.edu/api/v1/artworks"
    IIIF = "https://www.artic.edu/iiif/2"
    FIELDS = "id,title,artist_display,image_id,is_public_domain,date_display"

    def _work(self, a: dict) -> Work | None:
        image = a.get("image_id")
        if (
            a.get("is_public_domain") is not True
            or not isinstance(image, str)
            or not re.fullmatch(r"[0-9a-f-]{36}", image)
        ):
            return None
        if not isinstance(a.get("id"), int):
            return None
        return Work(
            id=str(a["id"]),
            title=clean_text(a.get("title")) or "Untitled",
            artist=clean_text(str(a.get("artist_display") or "").split("\n")[0]),
            date=clean_text(a.get("date_display"), 60),
            thumb=f"{self.IIIF}/{image}/full/400,/0/default.jpg",
            page=f"https://www.artic.edu/artworks/{a['id']}",
        )

    async def search(self, query, page, per_page, paintings=False):
        params = {
            "q": query,
            "fields": self.FIELDS,
            "limit": per_page,
            "page": page,
        }
        if paintings:  # type 1 is "Painting"; two conditions need the longer form
            params["query[bool][filter][0][term][is_public_domain]"] = "true"
            params["query[bool][filter][1][term][artwork_type_id]"] = "1"
        else:
            params["query[term][is_public_domain]"] = "true"
        found = await self._json(f"{self.API}/search?{urlencode(params)}")
        paging = found.get("pagination") or {}
        works = [w for a in found.get("data") or [] if isinstance(a, dict) and (w := self._work(a))]
        return works, as_int(paging.get("current_page")) < as_int(paging.get("total_pages"))

    async def resolve(self, work_id):
        found = await self._json(f"{self.API}/{_number(work_id)}?{urlencode({'fields': self.FIELDS})}")
        work = self._work(found.get("data") or {})
        if work is None:
            raise FetchError("That work is not open access")
        image = work.thumb.split("/")[-5]
        return work, [f"{self.IIIF}/{image}/full/{width},/0/default.jpg" for width in (1686, 843)]


class Cleveland(Source):
    id = "cma"
    name = "Cleveland Museum of Art"
    hosts = frozenset({"openaccess-api.clevelandart.org", "openaccess-cdn.clevelandart.org"})
    API = "https://openaccess-api.clevelandart.org/api/artworks/"
    FIELDS = "id,title,creation_date,creators,url,images"

    def _work(self, a: dict) -> Work | None:
        images = a.get("images") if isinstance(a.get("images"), dict) else {}
        urls = [https_only((images.get(k) or {}).get("url")) for k in ("print", "web")]
        creators = a.get("creators") if isinstance(a.get("creators"), list) else []
        if not any(urls) or not isinstance(a.get("id"), int):
            return None
        return Work(
            id=str(a["id"]),
            title=clean_text(a.get("title")) or "Untitled",
            artist=clean_text((creators[0] or {}).get("description") if creators else ""),
            date=clean_text(a.get("creation_date"), 60),
            thumb=urls[1] or urls[0],
            page=https_only(a.get("url")),
        )

    async def search(self, query, page, per_page, paintings=False):
        skip = (page - 1) * per_page
        params = {
            "q": query,
            "has_image": 1,
            "cc0": 1,
            "limit": per_page,
            "skip": skip,
            "fields": self.FIELDS,
        }
        if paintings:
            params["type"] = "Painting"
        found = await self._json(f"{self.API}?{urlencode(params)}")
        works = [w for a in found.get("data") or [] if isinstance(a, dict) and (w := self._work(a))]
        return works, skip + len(found.get("data") or []) < as_int((found.get("info") or {}).get("total"))

    async def resolve(self, work_id):
        number = _number(work_id)
        found = await self._json(
            f"{self.API}{number}?{urlencode({'fields': self.FIELDS + ',share_license_status'})}"
        )
        a = found.get("data") or {}
        if a.get("share_license_status") != "CC0" or (work := self._work(a)) is None:
            raise FetchError("That work is not open access")
        images = a.get("images") or {}
        return work, [u for k in ("print", "web") if (u := https_only((images.get(k) or {}).get("url")))]


_NASA_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")


class NASA(Source):
    id = "nasa"
    name = "NASA images"
    hosts = frozenset({"images-api.nasa.gov", "images-assets.nasa.gov"})
    only_for = frozenset({"", "space"})
    no_paintings = True
    default_query = "nebula"
    API = "https://images-api.nasa.gov"

    def _work(self, item: dict) -> Work | None:
        data = (item.get("data") or [{}])[0]
        nasa_id = data.get("nasa_id")
        if (
            not isinstance(nasa_id, str)
            or not _NASA_ID.fullmatch(nasa_id)
            or data.get("media_type") != "image"
        ):
            return None
        links = [x for x in item.get("links") or [] if isinstance(x, dict) and x.get("render") == "image"]
        return Work(
            id=nasa_id,
            title=clean_text(data.get("title")) or "Untitled",
            artist=clean_text(
                data.get("photographer") or data.get("secondary_creator") or data.get("center")
            ),
            date=clean_text(str(data.get("date_created") or "")[:10], 20),
            thumb=https_only(links[0].get("href")) if links else "",
            page=f"https://images.nasa.gov/details/{quote(nasa_id)}",
        )

    async def search(self, query, page, per_page, paintings=False):
        params = {"q": query, "media_type": "image", "page": page, "page_size": per_page}
        found = (await self._json(f"{self.API}/search?{urlencode(params)}")).get("collection") or {}
        works = [w for it in found.get("items") or [] if isinstance(it, dict) and (w := self._work(it))]
        more = any(isinstance(x, dict) and x.get("rel") == "next" for x in found.get("links") or [])
        return works, more

    async def resolve(self, work_id):
        if not _NASA_ID.fullmatch(work_id):
            raise FetchError("That is not a work from this source")
        found = (await self._json(f"{self.API}/search?{urlencode({'nasa_id': work_id})}")).get(
            "collection"
        ) or {}
        work = next(
            (w for it in found.get("items") or [] if isinstance(it, dict) and (w := self._work(it))), None
        )
        if work is None:
            raise FetchError("NASA has no such picture")
        assets = (await self._json(f"{self.API}/asset/{quote(work_id)}")).get("collection") or {}
        # NASA lists its own files with http addresses; the same files are served over https.
        hrefs = [
            https_only(
                str(i.get("href")).replace(
                    "http://images-assets.nasa.gov/", "https://images-assets.nasa.gov/", 1
                )
            )
            for i in assets.get("items") or []
            if isinstance(i, dict)
        ]
        pick = []
        for suffix in ("~orig.jpg", "~large.jpg", "~medium.jpg"):
            pick += [h for h in hrefs if h.lower().endswith(suffix)]
        return work, pick


def _commons_title(file_name: object, artist: str) -> str:
    """A title from a file name such as ``File:Gustave Courbet - Waves - Google Art Project.jpg``.

    The page's own ObjectName is not used: for many files it is a block of data-entry markup.
    """
    name = clean_text(str(file_name or "").removeprefix("File:").rsplit(".", 1)[0])
    name = re.sub(r"\s*-\s*Google Art Project.*$", "", name, flags=re.IGNORECASE)
    head, _, tail = name.partition(" - ")
    if tail and artist and (head.lower() in artist.lower() or artist.lower() in head.lower()):
        name = tail
    return name or "Untitled"


def _commons_date(raw: str) -> str:
    """The date as written, without the Wikidata statement some files carry after it."""
    return re.sub(r"\s*(date\s+)?QS:.*$", "", raw, flags=re.IGNORECASE | re.DOTALL).strip()[:60]


_FREE = re.compile(r"(public domain|pd\b|pd-|cc0|cc[- ]zero|no restrictions)", re.IGNORECASE)
_PICTURE_TYPES = ("image/jpeg", "image/png", "image/webp")
_WIDTHS = (3840, 2560, 1920)  # sizes the site makes ready


class Commons(Source):
    id = "commons"
    name = "Wikimedia Commons"
    hosts = frozenset({"commons.wikimedia.org", "upload.wikimedia.org", "thumb.wikimedia.org"})
    API = "https://commons.wikimedia.org/w/api.php"
    META = "LicenseShortName|Artist|ObjectName|DateTimeOriginal"

    def _work(self, page: dict) -> Work | None:
        info = (page.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}

        def field(name: str) -> str:
            return clean_text((meta.get(name) or {}).get("value"))

        if info.get("mime") not in _PICTURE_TYPES or not _FREE.search(field("LicenseShortName")):
            return None
        if not isinstance(page.get("pageid"), int):
            return None
        artist = field("Artist")
        return Work(
            id=str(page["pageid"]),
            title=_commons_title(page.get("title"), artist),
            artist=field("Artist"),
            date=_commons_date(field("DateTimeOriginal")),
            thumb=https_only(info.get("thumburl")) or https_only(info.get("url")),
            page=https_only(info.get("descriptionurl")),
            width=as_int(info.get("width")),
            height=as_int(info.get("height")),
        )

    def _query(self, **more) -> str:
        base = {
            "action": "query",
            "format": "json",
            "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata",
            "iiextmetadatafilter": self.META,
            "iiurlwidth": 320,
        }
        return f"{self.API}?{urlencode({**base, **more})}"

    async def search(self, query, page, per_page, paintings=False):
        offset = (page - 1) * per_page
        found = await self._json(
            self._query(
                generator="search",
                gsrsearch=f'{query} deepcat:"Google Art Project"',  # the museum photographs: art, not snapshots
                gsrnamespace=6,
                gsrlimit=per_page,
                gsroffset=offset,
            )
        )
        pages = sorted(
            ((found.get("query") or {}).get("pages") or {}).values(), key=lambda p: p.get("index", 0)
        )
        works = [w for p in pages if isinstance(p, dict) and (w := self._work(p))]
        return works, "continue" in found

    async def resolve(self, work_id):
        number = _number(work_id)
        found = await self._json(self._query(pageids=number, iiurlwidth=_WIDTHS[0]))
        page = ((found.get("query") or {}).get("pages") or {}).get(str(number)) or {}
        work = self._work(page) if isinstance(page, dict) else None
        if work is None:
            raise FetchError("That file is not marked as public domain")
        info = page["imageinfo"][0]
        return work, [u for u in (https_only(info.get("thumburl")), https_only(info.get("url"))) if u]


BUILTIN: tuple[type[Source], ...] = (Met, AIC, Cleveland, Commons, NASA)

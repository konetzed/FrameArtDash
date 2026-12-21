"""The art browser: what may be fetched from where, how each source's answers are read, and the
routes. Nothing here touches the network: sources get a fake fetcher, the fetcher gets a local server."""

# ruff: noqa: F811 (the client fixture is shared with the API tests)

import io
from datetime import datetime, timedelta

import pytest
from aiohttp import web
from aiohttp.resolver import ThreadedResolver
from aiohttp.test_utils import TestServer
from PIL import Image
from test_api_v1 import _picture, bearer, client, login  # noqa: F401

from frameartdash.art import iiif, sources as sources_mod
from frameartdash.art.browser import ArtBrowser, Keeper, make_thumb, prepare
from frameartdash.art.net import (
    Fetcher,
    FetchError,
    NotPublic,
    PublicResolver,
    check_url,
    is_public,
    valid_host,
)
from frameartdash.art.store import ArtConfig, normalize
from frameartdash.backgrounds import Backgrounds
from frameartdash.webart import ART

# -- what may be fetched ------------------------------------------------------------------


def test_only_public_addresses_count_as_public():
    for ok in ("8.8.8.8", "93.184.216.34", "2606:4700:4700::1111"):
        assert is_public(ok), ok
    for bad in (
        "127.0.0.1", "10.1.2.3", "192.168.0.5", "172.16.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
        "::1", "fe80::1", "fc00::1", "::ffff:10.0.0.1", "::ffff:127.0.0.1", "64:ff9b::a00:1", "224.0.0.1",
        "2002:c0a8:0101::1", "not an address", "",
    ):  # fmt: skip
        assert not is_public(bad), bad


def test_only_public_looking_names_are_site_names():
    assert valid_host("IIIF.Example.org.") == "iiif.example.org"
    for bad in (
        "localhost", "router", "127.0.0.1", "2130706433", "0x7f.1", "printer.local", "nas.home.int", "a b.com",
        "host:8080", "x.org/path", "user@x.org", "", None, 5, "-a.example.org",
    ):  # fmt: skip
        assert valid_host(bad) is None, bad


def test_an_address_must_be_plain_https_on_an_approved_site():
    hosts = {"api.example.org"}
    assert check_url("https://api.example.org/a?b=1", hosts)
    for bad in (
        "http://api.example.org/a", "ftp://api.example.org/a", "https://api.example.org:8443/a",
        "https://user:pw@api.example.org/a", "https://other.example.org/a", "https://127.0.0.1/a",
        "//api.example.org/a", "https://api.example.org/a b", "https://api.example.org/\n", None, 7,
    ):  # fmt: skip
        with pytest.raises(FetchError):
            check_url(bad, hosts)


async def test_a_name_with_any_private_address_is_refused(monkeypatch):
    answers = []

    async def resolve(self, host, port=0, family=0):
        return [{"host": a} for a in answers]

    monkeypatch.setattr(ThreadedResolver, "resolve", resolve)
    resolver = PublicResolver()
    answers[:] = ["93.184.216.34"]
    assert await resolver.resolve("example.org")
    for mixed in (["93.184.216.34", "10.0.0.5"], ["127.0.0.1"], ["::1"], []):
        answers[:] = mixed
        with pytest.raises(NotPublic):
            await resolver.resolve("example.org")


@pytest.fixture
async def site():
    """A server on this machine. The fetcher is told to talk plain http to it, as nothing else would."""
    routes = web.RouteTableDef()
    state = {"served": 0}

    @routes.get("/ok")
    async def ok(request):
        return web.Response(body=b'{"a": 1}')

    @routes.get("/big")
    async def big(request):
        return web.Response(body=b"x" * 5000)

    @routes.get("/stream")
    async def stream(request):  # no length announced
        out = web.StreamResponse()
        await out.prepare(request)
        for _ in range(10):
            await out.write(b"y" * 1000)
        return out

    @routes.get("/away")
    async def away(request):
        raise web.HTTPFound(f"http://localhost:{request.url.port}/ok")

    @routes.get("/hop/{n}")
    async def hop(request):
        n = int(request.match_info["n"])
        raise web.HTTPFound(f"/hop/{n + 1}" if n < 9 else "/ok")

    @routes.get("/near")
    async def near(request):
        raise web.HTTPFound("/ok")

    @routes.get("/missing")
    async def missing(request):
        return web.Response(status=404)

    @routes.get("/junk")
    async def junk(request):
        return web.Response(body=b"<html>not json")

    app = web.Application()
    app.add_routes(routes)
    async with TestServer(app) as server:
        fetcher = Fetcher(resolver=ThreadedResolver(), https_only=False)
        yield fetcher, server, state
        await fetcher.close()


async def test_fetcher_reads_what_it_may(site):
    fetcher, server, _ = site
    base, hosts = f"http://127.0.0.1:{server.port}", {"127.0.0.1"}
    assert await fetcher.json(base + "/ok", hosts) == {"a": 1}
    assert await fetcher.json(base + "/near", hosts) == {"a": 1}  # a redirect on the same site
    for path, limit in (("/big", 1000), ("/stream", 5000)):
        with pytest.raises(FetchError, match="more than"):
            await fetcher.get(base + path, hosts, limit)
    for path in ("/away", "/hop/0"):  # to a site nobody approved; and one redirect too many
        with pytest.raises(FetchError):
            await fetcher.get(base + path, hosts)
    with pytest.raises(FetchError, match="404"):
        await fetcher.get(base + "/missing", hosts)
    with pytest.raises(FetchError, match="usable data"):
        await fetcher.json(base + "/junk", hosts)
    with pytest.raises(FetchError, match="not one of"):
        await fetcher.get(base + "/ok", {"example.org"})


# -- the built-in sources -----------------------------------------------------------------


class FakeFetcher:
    """Answers by address. Applies the same rule about sites as the real one."""

    def __init__(self, pages):
        self.pages, self.calls, self.headers = pages, [], []

    async def json(self, url, hosts, limit=None, headers=None):
        return await self._answer(url, hosts, headers)

    async def get(self, url, hosts, limit=None, accept="*/*", headers=None):
        return await self._answer(url, hosts, headers)

    async def _answer(self, url, hosts, headers):
        check_url(url, hosts)
        self.calls.append(url)
        self.headers.append(headers)
        page = self.pages.get(url)
        if page is None:
            raise FetchError("404")
        if isinstance(page, Exception):
            raise page
        return page

    async def close(self):
        pass


def test_text_from_a_source_is_made_plain():
    assert sources_mod.clean_text("<b>Wave</b> &amp; <i>sea</i>\x00\n") == "Wave & sea"
    assert sources_mod.clean_text(["x"]) == "" and sources_mod.clean_text(True) == ""
    assert sources_mod.clean_text("a" * 500) == "a" * 200
    assert sources_mod.https_only("http://x.org/a") == "" and sources_mod.https_only("https://x.org/a")
    assert sources_mod.https_only("javascript:alert(1)") == ""


MET_OBJECT = {
    "objectID": 45434, "isPublicDomain": True, "title": "The <i>Great</i> Wave", "artistDisplayName": "Hokusai",
    "objectDate": "ca. 1830", "primaryImage": "https://images.metmuseum.org/a/original/x.jpg",
    "primaryImageSmall": "https://images.metmuseum.org/a/web-large/x.jpg",
    "objectURL": "https://www.metmuseum.org/art/collection/search/45434", "classification": "Paintings", "objectName": "Painting",
}  # fmt: skip


async def test_met_search_keeps_open_access_works_with_pictures():
    api = "https://collectionapi.metmuseum.org/public/collection"
    fake = FakeFetcher(
        {
            **{
                u: {"total": 30, "objectIDs": [45434, 2, 3]}
                for u in (f"{api}/v1.1/search?q=wave&hasImages=true&isPublicDomain=true&limit=3&offset=0",)
            },
            f"{api}/v1/objects/45434": MET_OBJECT,
            f"{api}/v1/objects/2": {**MET_OBJECT, "objectID": 2, "isPublicDomain": False},
            f"{api}/v1/objects/3": {**MET_OBJECT, "objectID": 3, "primaryImage": "", "primaryImageSmall": ""},
        }
    )
    works, more = await sources_mod.Met(fake).search("wave", 1, 3)
    assert [w.id for w in works] == ["45434"] and more
    assert works[0].title == "The Great Wave" and works[0].thumb.startswith("https://images.metmuseum.org/")
    work, urls = await sources_mod.Met(fake).resolve("45434")
    assert urls[0].endswith("original/x.jpg") and work.page.startswith("https://www.metmuseum.org/")
    for bad in ("../x", "4 5", "", "1" * 20):
        with pytest.raises(FetchError):
            await sources_mod.Met(fake).resolve(bad)


def test_each_source_drops_what_is_not_open_or_not_a_picture():
    fetcher = FakeFetcher({})
    aic = sources_mod.AIC(fetcher)
    good = {"id": 5, "title": "T", "artist_display": "A\nGreek", "is_public_domain": True, "date_display": "1900",
            "image_id": "99afadf9-919e-6759-64f6-1a23aae8219a"}  # fmt: skip
    assert aic._work(good).artist == "A" and aic._work(good).thumb.startswith("https://www.artic.edu/iiif/2/")
    assert aic._work({**good, "is_public_domain": False}) is None
    assert aic._work({**good, "image_id": "../../x"}) is None
    assert aic.headers["AIC-User-Agent"]  # the museum's picture server turns away callers without it

    cma = sources_mod.Cleveland(fetcher)
    one = {"id": 9, "title": "T", "creators": [{"description": "Gauguin (French)"}],
           "images": {"print": {"url": "https://openaccess-cdn.clevelandart.org/p.jpg"}, "web": {"url": "http://x.org/w.jpg"}}}  # fmt: skip
    assert cma._work(one).artist == "Gauguin (French)"
    assert cma._work({**one, "images": {}}) is None

    nasa = sources_mod.NASA(fetcher)
    item = {"data": [{"nasa_id": "PIA1", "title": "Nebula", "media_type": "image"}], "links": [{"render": "image", "href": "https://images-assets.nasa.gov/t.jpg"}]}  # fmt: skip
    assert nasa._work(item).page == "https://images.nasa.gov/details/PIA1"
    for bad in ("../x", "a/b", "", "a b"):
        item["data"][0]["nasa_id"] = bad
        assert nasa._work(item) is None

    commons = sources_mod.Commons(fetcher)
    page = {"pageid": 7, "title": "File:Wave.jpg",
            "imageinfo": [{"mime": "image/jpeg", "thumburl": "https://thumb.wikimedia.org/a.jpg", "width": 3000, "height": 2000,
                           "descriptionurl": "https://commons.wikimedia.org/wiki/File:Wave.jpg",
                           "extmetadata": {"LicenseShortName": {"value": "Public domain"}, "Artist": {"value": "<a href='x'>Turner</a>"}}}]}  # fmt: skip
    work = commons._work(page)
    assert work.title == "Wave" and work.artist == "Turner" and work.width == 3000
    for name, artist, title in (
        ("File:Gustave Courbet - Waves - Google Art Project.jpg", "Gustave Courbet", "Waves"),
        (
            "File:Ivan Aivazovsky - The Ninth Wave - Google Art Project (cropped).jpg",
            "Ivan Aivazovsky",
            "The Ninth Wave",
        ),
        ("File:Unknown - Waves at Matsushima.jpg", "", "Unknown - Waves at Matsushima"),
        ("File:.jpg", "", "Untitled"),
    ):
        assert sources_mod._commons_title(name, artist) == title, name
    for license in ("CC BY-SA 4.0", "All rights reserved", ""):
        page["imageinfo"][0]["extmetadata"]["LicenseShortName"]["value"] = license
        assert commons._work(page) is None
    page["imageinfo"][0]["extmetadata"]["LicenseShortName"]["value"] = "CC0"
    page["imageinfo"][0]["mime"] = "image/tiff"
    assert commons._work(page) is None


async def test_nasa_files_are_fetched_over_https():
    api = "https://images-api.nasa.gov"
    item = {"data": [{"nasa_id": "PIA1", "title": "Nebula", "media_type": "image"}], "links": []}
    fake = FakeFetcher(
        {
            f"{api}/search?nasa_id=PIA1": {"collection": {"items": [item]}},
            f"{api}/asset/PIA1": {
                "collection": {
                    "items": [
                        {"href": "http://images-assets.nasa.gov/image/PIA1/PIA1~medium.jpg"},
                        {"href": "http://images-assets.nasa.gov/image/PIA1/PIA1~orig.jpg"},
                        {"href": "http://elsewhere.example.org/PIA1~large.jpg"},
                    ]
                }
            },
        }
    )
    _, urls = await sources_mod.NASA(fake).resolve("PIA1")
    assert urls == [
        "https://images-assets.nasa.gov/image/PIA1/PIA1~orig.jpg",
        "https://images-assets.nasa.gov/image/PIA1/PIA1~medium.jpg",
    ]


# -- IIIF ---------------------------------------------------------------------------------


V3 = {
    "type": "Manifest", "id": "https://iiif.example.org/m/1", "label": {"en": ["Harbour"]}, "rights": "http://creativecommons.org/publicdomain/zero/1.0/",
    "metadata": [{"label": {"en": ["Creator"]}, "value": {"en": ["<b>Signac</b>"]}}],
    "homepage": [{"id": "https://iiif.example.org/work/1"}],
    "items": [{"type": "Canvas", "id": "https://iiif.example.org/m/1/c1", "label": {"none": ["Sunset"]}, "width": 4000, "height": 3000,
               "items": [{"type": "AnnotationPage", "items": [{"type": "Annotation", "motivation": "painting",
                          "body": {"id": "https://img.example.org/i/1/full/max/0/default.jpg", "type": "Image",
                                   "service": [{"id": "https://img.example.org/i/1", "type": "ImageService3"}]}}]}]}],
}  # fmt: skip
V2 = {
    "@type": "sc:Manifest", "@id": "https://iiif.example.org/m/2", "label": "Old book", "license": "https://example.org/all-rights-reserved",
    "metadata": [{"label": "Author", "value": "Someone"}],
    "sequences": [{"canvases": [{"@id": "c", "label": [{"@value": "Page 1", "@language": "en"}], "width": 10, "height": 20,
                  "thumbnail": {"@id": "https://img.example.org/t.jpg"},
                  "images": [{"resource": {"@id": "https://img.example.org/full.jpg", "service": {"@id": "https://img.example.org/i/2/", "profile": "http://iiif.io/api/image/2/level1.json"}}}]}]}],
}  # fmt: skip


def test_iiif_labels_and_rights_are_read_in_every_form():
    assert iiif.lang_text({"en": ["a"]}) == "a" and iiif.lang_text("<i>x</i>") == "x"
    assert iiif.lang_text([{"@value": "v"}]) == "v" and iiif.lang_text({"fr": ["b"]}) == "b"
    assert iiif.lang_text(5) == "" and iiif.lang_text({"en": [{"x": 1}]}) == ""
    for url in ("http://creativecommons.org/publicdomain/zero/1.0/", "https://creativecommons.org/publicdomain/mark/1.0/",
                "http://rightsstatements.org/vocab/NoC-US/1.0/", ["https://rightsstatements.org/vocab/NKC/1.0/"]):  # fmt: skip
        assert iiif.rights_class(url) == "open", url
    for url in (
        "http://creativecommons.org/licenses/by-nc/4.0/",
        "http://rightsstatements.org/vocab/InC/1.0/",
        "anything",
    ):
        assert iiif.rights_class(url) == "closed", url
    for none in (None, "", "  ", [], {}):
        assert iiif.rights_class(none) == "unknown", none


def test_manifests_of_both_versions_become_works():
    (work,) = iiif.manifest_works(V3, "https://iiif.example.org/m/1")
    assert (work.title, work.artist, work.rights, work.width) == ("Sunset", "Signac", "open", 4000)
    assert work.thumb == "https://img.example.org/i/1/full/!400,400/0/default.jpg"
    assert work.page == "https://iiif.example.org/work/1" and work.id == "c|https://iiif.example.org/m/1|0"
    (old,) = iiif.manifest_works(V2, "https://iiif.example.org/m/2")
    assert (old.title, old.artist, old.rights, old.thumb) == (
        "Page 1",
        "Someone",
        "closed",
        "https://img.example.org/t.jpg",
    )
    assert iiif.image_service(iiif.canvas_body(iiif.canvases(V2)[0])) == "https://img.example.org/i/2"
    for junk in ({}, {"items": "x"}, {"items": [5, None]}, {"sequences": [None]}):
        assert iiif.manifest_works(junk, "https://x.org/m") == []


async def test_a_collection_lists_manifests_follows_pages_and_only_notes_unapproved_sites():
    top = "https://iiif.example.org/c"

    def manifest(n, host="iiif.example.org"):
        return {
            "type": "Manifest",
            "id": f"https://{host}/m/{n}",
            "label": {"en": [f"M{n}"]},
            "thumbnail": [{"id": f"https://img.example.org/t{n}.jpg"}],
        }

    fake = FakeFetcher(
        {
            top: {"type": "Collection", "label": {"en": ["Prints"]}, "items": [manifest(1), manifest(2, "other.example.net"), {"type": "Collection", "id": "https://iiif.example.org/sub"},
                                                                              {"type": "Collection", "id": "https://far.example.net/sub"}], "next": f"{top}?page=2"},
            f"{top}?page=2": {"type": "Collection", "items": [manifest(3)]},
            "https://iiif.example.org/sub": {"type": "Collection", "items": [manifest(4)]},
        }
    )  # fmt: skip
    found = await iiif.load(fake, top, {"iiif.example.org"})
    assert (found.kind, found.name) == ("collection", "Prints")
    assert [w.title for w in found.works] == ["M1", "M2", "M3", "M4"]
    assert {"other.example.net", "far.example.net", "img.example.org"} <= found.hosts
    assert not any(
        "far.example.net" in c or "other.example.net" in c for c in fake.calls
    )  # noted, never visited


async def test_a_manifest_alone_is_a_list_of_its_pictures_and_other_documents_are_refused():
    fake = FakeFetcher(
        {
            "https://iiif.example.org/m/1": V3,
            "https://iiif.example.org/x": {"hello": 1},
            "https://iiif.example.org/l": [1],
        }
    )
    found = await iiif.load(fake, "https://iiif.example.org/m/1", {"iiif.example.org"})
    assert found.kind == "manifest" and len(found.works) == 1 and "img.example.org" in found.hosts
    for bad in ("x", "l"):
        with pytest.raises(FetchError):
            await iiif.load(fake, f"https://iiif.example.org/{bad}", {"iiif.example.org"})


def _own(unknown_ok=False):
    return {"id": "iiif-0a1b2c3d", "name": "Mine", "url": "https://iiif.example.org/c", "hosts": ["iiif.example.org", "img.example.org"], "unknown_ok": unknown_ok}  # fmt: skip


async def test_a_work_without_open_rights_is_only_fetched_when_the_source_allows_it():
    open_doc = V3
    unknown = {**V3, "rights": None}
    unknown.pop("rights")
    for doc, unknown_ok, ok in (
        (open_doc, False, True),
        (unknown, False, False),
        (unknown, True, True),
        (V2, True, False),
    ):
        fake = FakeFetcher({"https://iiif.example.org/m/1": doc})
        source = iiif.IIIFSource(fake, _own(unknown_ok))
        if ok:
            work, urls = await source.resolve("m|https://iiif.example.org/m/1")
            assert urls[0] == "https://img.example.org/i/1/full/!3840,3840/0/default.jpg"
        else:
            with pytest.raises(FetchError, match="rights|public domain"):
                await source.resolve("m|https://iiif.example.org/m/1")
    source = iiif.IIIFSource(FakeFetcher({}), _own())
    for bad in (
        "",
        "x|y",
        "c|https://iiif.example.org/m/1|z",
        "c|https://elsewhere.example.net/m|0",
        "m|http://iiif.example.org/m",
    ):
        with pytest.raises(FetchError):
            await source.resolve(bad)


# -- what is remembered -------------------------------------------------------------------


def test_damaged_stored_values_are_repaired_not_trusted():
    bad = normalize(
        {
            "enabled": {"met": "yes", "aic": False},
            "custom": [
                {"id": "iiif-0a1b2c3d", "name": "<b>ok</b>", "url": "https://iiif.example.org/c", "hosts": ["iiif.example.org", "127.0.0.1", "localhost", 5]},
                {"id": "iiif-0a1b2c3d", "name": "duplicate", "url": "https://iiif.example.org/c", "hosts": ["iiif.example.org"]},
                {"id": "../etc", "url": "https://iiif.example.org/c", "hosts": ["iiif.example.org"]},
                {"id": "iiif-11111111", "url": "http://iiif.example.org/c", "hosts": ["iiif.example.org"]},
                {"id": "iiif-22222222", "url": "https://iiif.example.org/c", "hosts": ["localhost"]},
                "text",
            ],
            "daily": {"enabled": "true", "keep": 0, "folder": "", "sources": "all"},
            "daily_seen": [1, "a|1"],
        }
    )  # fmt: skip
    assert bad["enabled"] == {"aic": False}
    assert [c["id"] for c in bad["custom"]] == ["iiif-0a1b2c3d"]
    assert bad["custom"][0]["hosts"] == ["iiif.example.org"] and bad["custom"][0]["name"] == "ok"
    assert bad["daily"] == {
        "enabled": False,
        "folder": "Daily art",
        "query": "",
        "subject": "",
        "sources": [],
        "keep": 30,
        "paintings": True,
    }
    assert bad["daily_seen"] == ["a|1"]
    assert normalize(None) == normalize([]) == normalize({})


def test_an_unreadable_file_means_defaults(tmp_path):
    path = tmp_path / "art_sources.json"
    path.write_text("{ not json")
    assert ArtConfig(path).load() == normalize({})


# -- the browser --------------------------------------------------------------------------


@pytest.fixture
def browser(tmp_path):
    library = Backgrounds(tmp_path / "backgrounds")
    made = ArtBrowser(tmp_path, library, FakeFetcher({}))
    made.library = library
    return made


def _met(browser, ids=(45434,), image=None):
    api = "https://collectionapi.metmuseum.org/public/collection"
    pages = browser.fetcher.pages
    for query in ("wave", "painting"):  # a page holds fewer works when several sources share it
        for limit in (12, 6, 4):
            for page in range(5):
                pages[
                    f"{api}/v1.1/search?q={query}&hasImages=true&isPublicDomain=true&limit={limit}&offset={page * limit}"
                ] = pages[
                    f"{api}/v1.1/search?q={query}&hasImages=true&isPublicDomain=true&limit={limit}&offset={page * limit}&medium=Paintings"
                ] = {
                    "total": len(ids),
                    "objectIDs": list(ids)[page * limit :][:limit],
                }
    for i in ids:
        pages[f"{api}/v1/objects/{i}"] = {**MET_OBJECT, "objectID": i, "title": f"Wave {i}"}
    pages[MET_OBJECT["primaryImage"]] = image or _picture(size=(1600, 900))


async def test_search_names_a_source_that_failed_and_keeps_the_rest(browser):
    _met(browser)
    for other in ("aic", "cma", "commons", "nasa"):
        browser.config.change(lambda c, other=other: c["enabled"].__setitem__(other, False))
    found = await browser.search("wave", "", [], 1)
    assert (
        [w["id"] for w in found["works"]] == ["45434"]
        and found["errors"] == {}
        and not found["works"][0]["have"]
    )
    browser.config.change(lambda c: c["enabled"].__setitem__("aic", True))
    browser.fetcher.pages[
        "https://api.artic.edu/api/v1/artworks/search?q=wave&fields=id%2Ctitle%2Cartist_display%2Cimage_id%2Cis_public_domain%2Cdate_display&limit=6&page=1&query%5Bterm%5D%5Bis_public_domain%5D=true"
    ] = RuntimeError("secret detail https://10.0.0.1/key")
    found = await browser.search("wave", "", [], 1)
    assert set(found["sources"]) == {"met", "aic"}
    assert found["errors"] == {
        "aic": "Art Institute of Chicago did not answer as expected"
    }  # no detail leaks
    browser.fetcher.pages[
        "https://api.artic.edu/api/v1/artworks/search?q=wave&fields=id%2Ctitle%2Cartist_display%2Cimage_id%2Cis_public_domain%2Cdate_display&limit=6&page=1&query%5Bterm%5D%5Bis_public_domain%5D=true"
    ] = FetchError("api.artic.edu answered 500")
    assert (await browser.search("wave", "", [], 1))["errors"] == {"aic": "api.artic.edu answered 500"}


async def test_subjects_and_switches_decide_which_sources_are_asked(browser):
    both = lambda s: sorted(s["sources"])  # noqa: E731
    assert both(await browser.search("", "space", [], 1)) == ["nasa"]
    assert "nasa" not in (await browser.search("", "landscape", [], 1))["sources"]
    browser.set_enabled("met", False)
    assert "met" not in (await browser.search("", "", [], 1))["sources"]
    assert both(await browser.search("", "", ["cma"], 1)) == ["cma"]
    with pytest.raises(FetchError):
        browser.set_enabled("nope", True)


def test_thumbnails_and_downloads_are_made_safe():
    thumb = Image.open(io.BytesIO(make_thumb(_picture(size=(2000, 1000), fmt="PNG"))))
    assert thumb.format == "JPEG" and max(thumb.size) == 480
    for junk in (b"<svg onload=alert(1)>", b"GIF89a....", b""):
        with pytest.raises(FetchError):
            make_thumb(junk)
        with pytest.raises(FetchError):
            prepare(junk)
    small = _picture(size=(800, 450))
    assert prepare(small) is small
    huge = Image.open(io.BytesIO(prepare(_picture(size=(6000, 3000), fmt="PNG"))))
    assert huge.format == "JPEG" and huge.size == (4096, 2048)


async def test_a_work_becomes_a_painting_with_its_credit_and_is_not_added_twice(browser):
    _met(browser)
    made = await browser.add("met", "45434")
    assert made["existing"] is False
    info = browser.library.info(made["name"])
    assert info["title"] == "Wave 45434" and info["artist"] == "Hokusai"
    assert info["credit"] == {
        "source": "Met Museum",
        "source_id": "met",
        "work": "45434",
        "rights": "open",
        "page": MET_OBJECT["objectURL"],
    }
    assert (await browser.add("met", "45434")) == {"name": made["name"], "existing": True}
    assert len(browser.library.list()) == 1
    found = await browser.search("wave", "", ["met"], 1)
    assert found["works"][0]["have"] is True
    browser.set_enabled("met", False)
    with pytest.raises(FetchError, match="switched off"):
        await browser.add("met", "1")
    for source, work in (("nope", "1"), ("met", None), ("met", "x" * 2000), ("met", "../1")):
        with pytest.raises(FetchError):
            await browser.add(source, work)


async def test_the_picture_comes_from_the_next_address_when_the_first_fails(browser):
    _met(browser)
    del browser.fetcher.pages[MET_OBJECT["primaryImage"]]
    browser.fetcher.pages[MET_OBJECT["primaryImageSmall"]] = _picture()
    assert (await browser.add("met", "45434"))["existing"] is False
    assert browser.fetcher.calls[-1] == MET_OBJECT["primaryImageSmall"]


async def test_the_daily_fetch_adds_one_a_day_and_trims_only_its_own(browser):
    ids = tuple(range(100, 112))
    _met(browser, ids)
    for page in range(1, 6):  # whichever pages are tried
        browser.fetcher.pages[
            f"https://collectionapi.metmuseum.org/public/collection/v1.1/search?q=painting&hasImages=true&isPublicDomain=true&limit=6&offset={(page - 1) * 6}&medium=Paintings"
        ] = {"total": 12, "objectIDs": list(ids)[:6]}
    mine = browser.library.add("mine.jpg", _picture())  # uploaded by hand: never touched
    (
        browser.set_enabled("aic", False),
        browser.set_enabled("cma", False),
        browser.set_enabled("commons", False),
        browser.set_enabled("nasa", False),
    )
    browser.set_daily({"enabled": True, "keep": 2, "sources": ["met"], "folder": "daily art"})
    day = datetime(2026, 12, 1, 9).astimezone()
    names = []
    # (the page is picked at random, so the search needs the same answer for each page)
    for n in range(4):
        for page in range(1, 6):
            browser.fetcher.pages[
                f"https://collectionapi.metmuseum.org/public/collection/v1.1/search?q=painting&hasImages=true&isPublicDomain=true&limit=12&offset={(page - 1) * 12}&medium=Paintings"
            ] = {"total": 12, "objectIDs": list(ids)}
        found = await browser.daily_once(day + timedelta(days=n))
        assert found and found["name"] not in names
        names.append(found["name"])
        assert await browser.daily_once(day + timedelta(days=n, hours=5)) is None  # once a day
        if n == 1:  # someone likes the first one and moves it to another folder
            browser.library.add_folder("Favourites")
            browser.library.update(names[0], folder="Favourites")
    folder = browser.library.folders()[0]
    assert folder == "daily art"
    left = browser.library.list()
    assert mine in left and names[0] in left  # not trimmed: it was moved
    assert names[1] not in left and set(names[2:]) <= set(
        left
    )  # the older one in the folder went to the trash
    browser.set_daily({"enabled": False})
    assert await browser.daily_once(day + timedelta(days=30)) is None


async def test_your_own_source_is_checked_added_asked_and_removed(browser):
    top = "https://iiif.example.org/c"
    browser.fetcher.pages |= {
        top: {
            "type": "Collection",
            "label": "Prints",
            "items": [{"type": "Manifest", "id": "https://iiif.example.org/m/1", "label": "One"}],
        },
        "https://iiif.example.org/m/1": V3,
    }
    checked = await browser.check_custom(top)
    assert checked["count"] == 1 and checked["hosts"] == ["iiif.example.org", "img.example.org"]
    for bad in (
        "http://iiif.example.org/c",
        "https://localhost/c",
        "https://192.168.1.4/c",
        "https://a.org:99/c",
        "https://u:p@a.org/c",
        "",
        None,
    ):
        with pytest.raises(FetchError):
            await browser.check_custom(bad)
    made = await browser.add_custom("", top, checked["hosts"], True)
    assert made["name"] == "Prints" and browser.describe()["sources"][-1]["unknown_ok"] is True
    found = await browser.search("one", "", [made["id"]], 1)
    assert [w["title"] for w in found["works"]] == ["One"]
    assert (await browser.search("zzz", "", [made["id"]], 1))["works"] == []
    assert browser.allow_host(made["id"], "More.Example.org") == "more.example.org"
    for bad in ("127.0.0.1", "localhost", "x y"):
        with pytest.raises(FetchError):
            browser.allow_host(made["id"], bad)
    with pytest.raises(FetchError):
        browser.allow_host("met", "more.example.org")  # only a source of your own has a list
    browser.remove_custom(made["id"])
    with pytest.raises(FetchError):
        browser.remove_custom(made["id"])
    assert all(s["builtin"] for s in browser.describe()["sources"])


# -- the routes ---------------------------------------------------------------------------


async def test_only_the_signed_in_page_may_use_the_art_routes(client, monkeypatch):
    async def no_wait(_):
        pass

    monkeypatch.setattr("frameartdash.web.asyncio.sleep", no_wait)
    routes = (("get", "/api/art/sources"), ("get", "/api/art/search"), ("get", "/api/art/thumb"),
              ("post", "/api/art/add"), ("post", "/api/art/sources/check"), ("put", "/api/art/daily"), ("post", "/api/art/daily/run"))  # fmt: skip
    keyed = bearer(client, "agent")
    for method, path in routes:
        assert (await getattr(client, method)(path)).status == 401, path
        assert (await getattr(client, method)(path, headers=keyed)).status == 401, path  # no key opens them
    await login(client)
    assert (await client.get("/api/art/sources")).status == 200
    for method, path in routes[3:]:  # a change from another site is refused
        resp = await getattr(client, method)(path, json={}, headers={"Origin": "https://evil.example.org"})
        assert resp.status == 403, path


async def test_the_thumbnail_route_is_not_a_way_to_fetch_anything(client):
    await login(client)
    fake = FakeFetcher({"https://images.metmuseum.org/a.jpg": _picture(size=(900, 600))})
    client.app[ART].fetcher = fake
    ok = await client.get("/api/art/thumb", params={"s": "met", "u": "https://images.metmuseum.org/a.jpg"})
    assert (
        ok.status == 200
        and ok.content_type == "image/jpeg"
        and ok.headers["X-Content-Type-Options"] == "nosniff"
    )
    for source, url in (("met", "https://evil.example.org/a.jpg"), ("met", "http://images.metmuseum.org/a.jpg"), ("met", "https://127.0.0.1/a.jpg"),
                        ("met", "file:///etc/passwd"), ("nope", "https://images.metmuseum.org/a.jpg"), ("", ""), ("aic", "https://images.metmuseum.org/a.jpg")):  # fmt: skip
        assert (await client.get("/api/art/thumb", params={"s": source, "u": url})).status == 404, (
            source,
            url,
        )
    assert fake.calls == ["https://images.metmuseum.org/a.jpg"]


async def test_adding_a_work_through_the_page_shows_up_in_the_paintings(client):
    await login(client)
    art = client.app[ART]
    art.fetcher = FakeFetcher({})
    _met(art)
    resp = await client.post("/api/art/add", json={"source": "met", "id": "45434"})
    assert resp.status == 201
    name = (await resp.json())["name"]
    listing = await (await client.get("/api/v1/art", headers=bearer(client, "art"))).json()
    painting = next(p for p in listing["paintings"] if p["id"] == name)
    assert painting["credit"]["source"] == "Met Museum" and painting["credit"]["page"].startswith("https://")
    assert (
        await client.post("/api/art/add", json={"source": "met", "id": "45434"})
    ).status == 200  # already there
    bad = await client.post("/api/art/add", json={"source": "met", "id": "nonsense"})
    assert bad.status == 400 and "error" in await bad.json()
    assert (await client.post("/api/art/add", data="not json")).status == 400
    check = await client.post("/api/art/sources/check", json={"url": "https://192.168.1.2/c"})
    assert check.status == 400
    found = await (
        await client.get("/api/art/search", params={"q": "wave", "sources": "met", "page": "1"})
    ).json()
    assert found["works"][0]["have"] is True


# -- what the review found ---------------------------------------------------------------


class WatchingKeeper(Keeper):
    def __init__(self):
        self.shown, self.chosen, self.kept = None, "", []

    def current(self):
        return self.shown

    def keep(self, shown):
        self.kept.append(shown)

    def selected(self):
        return self.chosen


async def test_a_new_work_leaves_the_painting_on_the_screen_alone(browser):
    _met(browser)
    browser.keeper = watch = WatchingKeeper()
    watch.shown = "on-screen.jpg"
    await browser.add("met", "45434")
    assert watch.kept == ["on-screen.jpg"]  # asked to hold it, as an upload does


async def test_the_daily_trim_never_removes_what_is_on_the_screen_or_chosen(browser):
    ids = tuple(range(100, 106))
    _met(browser, ids)
    browser.keeper = watch = WatchingKeeper()
    for source in ("aic", "cma", "commons", "nasa"):
        browser.set_enabled(source, False)
    browser.set_daily({"enabled": True, "keep": 1, "sources": ["met"]})
    day = datetime(2026, 12, 1, 9).astimezone()
    names = []
    for n in range(3):
        for page in range(1, 6):
            browser.fetcher.pages[
                f"https://collectionapi.metmuseum.org/public/collection/v1.1/search?q=painting&hasImages=true&isPublicDomain=true&limit=12&offset={(page - 1) * 12}&medium=Paintings"
            ] = {"total": 6, "objectIDs": list(ids)}
        names.append((await browser.daily_once(day + timedelta(days=n)))["name"])
        if n == 0:
            watch.shown = names[0]  # still on the screen when the next ones arrive
        if n == 1:
            watch.shown, watch.chosen = None, names[1]  # now the second is the chosen background
    left = browser.library.list()
    # The first was on the screen on day 1 and is free by day 2; the second is the chosen background.
    assert names[0] not in left and names[1] in left and names[2] in left
    watch.chosen = ""
    await browser.daily_once(day + timedelta(days=3), force=True)
    assert names[1] not in browser.library.list()  # free to go now


async def test_a_folder_that_is_gone_is_refused_before_anything_is_downloaded(browser):
    _met(browser)
    fetched = len(browser.fetcher.calls) if hasattr(browser.fetcher, "calls") else None
    with pytest.raises(FetchError, match="no longer exists"):
        await browser.add("met", "45434", "Deleted folder")
    assert browser.library.list() == []
    if fetched is not None:
        assert len(browser.fetcher.calls) == fetched


async def test_the_same_work_cannot_be_added_twice_at_once(browser):
    import asyncio

    _met(browser)
    first, second = await asyncio.gather(
        browser.add("met", "45434"), browser.add("met", "45434"), return_exceptions=True
    )
    assert len(browser.library.list()) == 1
    assert sum(isinstance(r, FetchError) for r in (first, second)) == 1


def test_a_commons_date_loses_the_wikidata_statement():
    assert sources_mod._commons_date("1868 date QS:P571,+1868-00-00T00:00:00Z/9") == "1868"
    assert (
        sources_mod._commons_date("circa 1887 date QS:P1480,+1887-00-00T00:00:00Z/9,P1480,Q57279")
        == "circa 1887"
    )
    assert sources_mod._commons_date("1908") == "1908"
    assert sources_mod._commons_date("") == ""


def test_a_png_is_held_to_the_apps_own_pixel_limit_but_a_jpeg_may_be_larger(monkeypatch):
    from frameartdash.art import browser as module

    monkeypatch.setattr(module, "MAX_PIXELS", 100 * 100)
    big = (130, 130)  # more than the limit, less than twice it
    with pytest.raises(FetchError):
        make_thumb(_picture(size=big, fmt="PNG"))
    with pytest.raises(FetchError):
        prepare(_picture(size=big, fmt="PNG"))
    assert make_thumb(_picture(size=big, fmt="JPEG"))


async def test_a_strange_page_number_is_not_a_server_error(client):
    await login(client)
    client.app[ART].fetcher = FakeFetcher({})
    for page in ("\u00b2", "9" * 5000, "-1", "1.5", ""):
        resp = await client.get("/api/art/search", params={"q": "x", "sources": "cma", "page": page})
        assert resp.status == 200, page


# -- paintings only -----------------------------------------------------------------------


class Recorder:
    """Answers every search with nothing and remembers what it was asked."""

    def __init__(self):
        self.urls = []

    async def json(self, url, hosts, limit=None, headers=None):
        self.urls.append(url)
        return {}


async def test_paintings_only_asks_each_museum_for_paintings():
    from urllib.parse import parse_qs, urlparse

    for cls in (sources_mod.Met, sources_mod.AIC, sources_mod.Cleveland):
        rec = Recorder()
        await cls(rec).search("wave", 1, 6, True)
        await cls(rec).search("wave", 1, 6, False)
        asked = parse_qs(urlparse(rec.urls[0]).query)
        plain = parse_qs(urlparse(rec.urls[1]).query)
        if cls is sources_mod.Met:
            assert asked["medium"] == ["Paintings"] and "medium" not in plain
        elif cls is sources_mod.AIC:
            assert asked["query[bool][filter][1][term][artwork_type_id]"] == ["1"]
            assert asked["query[bool][filter][0][term][is_public_domain]"] == ["true"]
            assert (
                "query[term][is_public_domain]" in plain
                and "query[bool][filter][1][term][artwork_type_id]" not in plain
            )
        else:
            assert asked["type"] == ["Painting"] and "type" not in plain


async def test_paintings_only_leaves_out_space_and_never_applies_to_a_space_search(browser):
    _met(browser)
    only = await browser.search("wave", "", [], 1, True)
    assert "nasa" not in only["sources"]
    space = await browser.search("", "space", [], 1, True)
    assert space["sources"] == ["nasa"]  # the subject decides; space pictures are not painted
    plain = await browser.search("wave", "", [], 1, False)
    assert "nasa" in plain["sources"]


def test_the_daily_fetch_asks_for_paintings_unless_told_otherwise(browser):
    assert browser.config.load()["daily"]["paintings"] is True
    assert browser.set_daily({"paintings": False})["paintings"] is False
    assert browser.set_daily({"paintings": "no"})["paintings"] is True  # only a real false turns it off


# -- a listing without thumbnails ----------------------------------------------------------


async def test_a_work_listed_without_a_thumbnail_gets_one_made_from_its_picture(browser):
    manifest = "https://iiif.example.org/m/1"
    browser.config.change(lambda c: c["custom"].append({**_own(False), "added": "2026-12-20"}))
    browser.fetcher.pages[manifest] = V3
    small = "https://img.example.org/i/1/full/!480,480/0/default.jpg"
    browser.fetcher.pages[small] = _picture(size=(900, 500))
    data = await browser.thumb("iiif-0a1b2c3d", "", f"m|{manifest}")
    assert data.startswith(b"\xff\xd8") and small in browser.fetcher.calls  # a small copy was asked for
    assert not any("3840" in call for call in browser.fetcher.calls)
    # Asked for again, it comes from memory.
    before = len(browser.fetcher.calls)
    assert await browser.thumb("iiif-0a1b2c3d", "", f"m|{manifest}") == data
    assert len(browser.fetcher.calls) == before


async def test_only_a_users_own_source_can_make_a_thumbnail_from_a_work(browser):
    _met(browser)
    with pytest.raises(FetchError):
        await browser.thumb("met", "", "45434")  # a built-in source always lists its own thumbnails
    browser.config.change(lambda c: c["custom"].append({**_own(False), "added": "x"}))
    unknown = {**V3}
    unknown.pop("rights")
    browser.fetcher.pages["https://iiif.example.org/m/1"] = unknown
    with pytest.raises(FetchError):  # the same rights rules as adding it
        await browser.thumb("iiif-0a1b2c3d", "", "m|https://iiif.example.org/m/1")
    for bad in ("", "x" * 1101):
        with pytest.raises(FetchError):
            await browser.thumb("iiif-0a1b2c3d", "", bad)


def test_the_met_paintings_filter_drops_a_vase_that_was_only_painted():
    met = sources_mod.Met(FakeFetcher({}))
    vase = {**MET_OBJECT, "classification": "Ceramics", "objectName": "Vase"}
    scroll = {**MET_OBJECT, "classification": "Paintings", "objectName": "Hanging scroll"}
    american = {**MET_OBJECT, "classification": "", "objectName": "Painting"}
    assert met._work(vase, True) is None and met._work(vase) is not None  # still addable when not filtering
    assert met._work(scroll, True) is not None and met._work(american, True) is not None


# -- from the audit ------------------------------------------------------------------------


async def test_a_source_that_answers_in_a_strange_shape_is_a_refusal_not_a_server_error(browser):
    api = "https://collectionapi.metmuseum.org/public/collection/v1/objects/45434"
    for odd in ([], "text", 0, 7, {"objectID": 45434, "isPublicDomain": True, "primaryImage": ["x"]}):
        browser.fetcher.pages[api] = odd
        with pytest.raises(FetchError, match="did not answer as expected|not open access"):
            await browser.add("met", "45434")
    assert browser.library.list() == []


def test_old_reserved_address_ranges_are_not_public():
    for address in ("::127.0.0.1", "::10.0.0.1", "192.88.99.1", "::ffff:10.0.0.1"):
        assert not is_public(address), address
    assert is_public("8.8.8.8") and is_public("2606:4700:4700::1111")


async def test_a_second_daily_fetch_while_one_runs_is_refused(browser):
    import asyncio

    release = asyncio.Event()

    async def slow(now, force):
        await release.wait()

    browser._daily_once = slow
    first = asyncio.create_task(browser.daily_once(force=True))
    await asyncio.sleep(0)
    with pytest.raises(FetchError, match="already running"):
        await browser.daily_once(force=True)
    release.set()
    await first

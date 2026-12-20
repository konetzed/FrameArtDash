# Working on FrameArtDash

Instructions for coding agents. To drive a running FrameArtDash from software, see
[docs/API.md](docs/API.md).

## Setup and checks

```bash
pip install -e ".[dev]"
ruff check .
ruff format --check .
pytest -q
```

CI runs these three checks. Tests inject fake renderers and a fake Home Assistant, so they need no
browser and no TV. `python tests/fake_ha_server.py 8124` serves that fake for trying the web UI.

## Layout

- `src/frameartdash/config.py`, settings: every option is a `Field` in `FIELDS`
- `service.py`, one cycle: render, compare, upload; `frame.py` talks to the TV
- `render.py`, headless Chromium; `compose.py`, the picture around a dashboard screenshot
- `backgrounds.py`, uploaded paintings and rotation
- `cards/`, card types (`schema.py`), stored layout (`store.py`), Home Assistant data (`data.py`) and
  the page (`html.py`)
- `art/`, the Art browser: `net.py` (the only place that downloads from outside sites), `sources.py` (built-in
  collections), `iiif.py` (sources the user adds), `store.py`, `browser.py`; `webart.py`, its routes
- `web.py`, the web UI and its API; `api_v1.py`, the API for keys; `auth.py`, `keys.py`

## Rules that keep it safe

A change must keep these true. `tests/test_security.py` checks most of them.

- Every value put into the card page is escaped, and the page keeps its content security policy: no
  script, nothing loaded from other hosts.
- A picture's type is taken from a fixed list, never copied from a response header.
- Entity ids are validated before they are used in a Home Assistant request.
- The web UI and API can select only uploaded paintings as a background.
- Nothing under `/api/v1` changes connection settings or returns secrets or keys. Error text may
  name an address, but goes through `_for_key` in `web.py` to remove anything that logs in.
- A key's scope is decided by the matched handler, not the URL. Each route states its scopes in
  `api_v1.add_routes`.
- The Home Assistant token goes only to the Home Assistant origin.
- A stored secret is never sent to a new address.
- File names from a request are looked up in the directory listing, never joined to a path.
- No key can delete a painting for good; `DELETE` under `/trash` needs the web session.
- A signed-in request that changes something must come from the app's own origin.
- The Art browser downloads only through `art/net.py`: https, approved host names only, every resolved
  address public, redirects checked by hand, sizes capped. A new source declares its `hosts` and gets no
  other way to fetch. Text from a source is escaped wherever it is shown, and a thumbnail is re-encoded,
  never passed through. Its routes (`webart.py`) have no key scope, so no API key can use them.
- Every connection to the TV takes `Service.tv_lock`. `/artmode` goes without it only for the switch,
  while its own slow picture holds it.

## Conventions

- A new scalar setting goes into `FIELDS`; structured Art browser data (switches per source, sources the user added, the daily fetch) lives in `art_sources.json`, read through `art/store.py`; a new card type into `cards/schema.py` plus a renderer in
  `cards/html.py`.
- Stored data must keep loading after an upgrade: repair or ignore a bad value, do not discard the file.
- Do not log secrets. Do not add dependencies without discussing it first.

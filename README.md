# FrameArtDash (FAD)

**Your Home Assistant as a painting on Samsung The Frame.**

![Live Home Assistant cards with frosted glass on Monet's "Impression, soleil levant"](docs/frame-cards.jpg)

<table>
  <tr>
    <td width="50%"><img src="docs/frame-minimal.jpg" alt="Minimal layout: clock and text straight on Van Gogh's Wheatfield with Crows, weather in a glass card"></td>
    <td width="50%"><img src="docs/frame-serif.jpg" alt="Light glass cards with a serif font on Caspar David Friedrich's Wanderer above the Sea of Fog"></td>
  </tr>
  <tr>
    <td align="center"><sub>Minimal: text with a shadow, straight on the painting</sub></td>
    <td align="center"><sub>Light glass, serif font, energy flow and calendar</sub></td>
  </tr>
</table>

<p align="center"><sub>Rendered by FrameArtDash in 3840×2160 with demo data. Paintings: Monet, Van Gogh, Friedrich (public domain).</sub></p>

FrameArtDash is a small Docker service for the Art Mode of a Samsung The Frame TV. It places live Home Assistant cards on a painting of your choice, or turns any dashboard into a framed 4K artwork. On a schedule it renders the picture in headless Chromium and uploads it to the TV. Only changed pictures are uploaded, and the previous one is removed afterwards, so nothing piles up on the TV.

```
 ┌──────────────┐  render   ┌──────────────┐  diff   ┌──────────────┐  push   ┌───────────────┐
 │ HA cards or  │ ────────▶ │  Chromium    │ ──────▶ │ 3840×2160    │ ──────▶ │ The Frame     │
 │ dashboard    │           │  (headless)  │         │ JPEG         │         │ Art Mode      │
 └──────────────┘           └──────────────┘         └──────────────┘         └───────────────┘
                                                                          select new → delete old
```

> [!NOTE]
> The Frame's Art Mode API is unofficial and may break with firmware updates. FrameArtDash uses
> [`samsungframetv`](https://github.com/NickWaterton/samsung-tv-ws-api) by Nick Waterton, which
> supports Frame models from 2017 to 2025. This project is not affiliated with Samsung or Home Assistant.

## Features

- **Live cards on your own picture:** place clocks, values, weather, energy flow, calendars, graphs and more anywhere on a background image. Use the drag-and-drop editor in the web UI with frosted glass over the painting. Values come straight from Home Assistant; no dashboard is needed.
- **Web UI for everything:** dashboard URL, Home Assistant token, TV IP, pairing, look, schedule and background images. The UI shows the image currently on the Frame plus the last three as thumbnails. The only container variable you need is a password.
- **Preview without the TV:** render exactly what would be uploaded (full 4K, plus the raw browser screenshot) while the TV is off. Saving settings always renders a fresh preview, and *test mode* keeps the TV out of it entirely.
- **Live dashboards:** a Home Assistant long-lived access token is injected into the browser, so no login or OAuth is needed. Header and sidebar are hidden automatically.
- **Any web page:** a generic mode with optional Basic Auth and extra HTTP headers.
- **Your paintings:** upload pictures, sort them into folders such as fine art and family photos, and rotate within the folder on the Frame. Each picture can fill the screen, cropped where you choose, be shown whole on a soft border, or sit anywhere in between with a zoom slider. Deleted pictures wait in a trash for 30 days. JPEG, PNG and WebP up to 30 MB and 8K.
- **Art browser:** search open-access collections (Met Museum, Art Institute of Chicago, Cleveland Museum of Art, Wikimedia Commons, NASA) and add works to your paintings in one click, or fetch a new one every day. You can also add any IIIF collection. See [Art browser](#art-browser).
- **Gallery look:** the sharp dashboard sits centered as a "canvas" with a drop shadow. The background is a blurred copy of the dashboard, an image you upload in the UI, or a gradient. An optional canvas texture is available.
- **Only uploads on change:** cards upload when something they show changes; a dashboard is compared with the last upload by perceptual hash. Otherwise nothing is sent, so the TV does not fade between identical images. A minimum time between uploads is optional.
- **The TV's own screen settings:** brightness, color temperature, light sensor, motion sensitivity and the screen-off timer from the web UI, with a warning if the TV's slideshow is on or its picture mode is Photo.
- **Keeps the TV tidy:** the new image is selected first and the old one deleted afterwards. The image on screen is never deleted. Orphans from crashed runs are cleaned up at startup.
- **Doesn't interrupt TV use:** the image is selected with `show=False`. Cycles are skipped when the TV is off, outside the active hours, or (optionally) when it is not in Art Mode.
- **Home Assistant integration:** `POST /refresh` with an API key for automations, `GET /healthz` for monitoring.
- **Multi-arch image:** `linux/amd64` and `linux/arm64` on GHCR.

## Web UI

Everything is configured in the browser, on three pages (On the Frame, Art for your paintings, and Settings): what is on the Frame right now, the last uploads, previews without the TV, the card editor, pairing and all settings.

![Web UI: the picture currently on the Frame, actions, last run and previously shown pictures](docs/ui-main.jpg)

![Card editor: drag and resize live cards on the background, edit them on the right](docs/ui-editor.jpg)

<table>
  <tr>
    <td width="68%"><img src="docs/ui-settings.jpg" alt="Settings with uploaded background images"></td>
    <td width="32%"><img src="docs/ui-phone.jpg" alt="The web UI on a phone"></td>
  </tr>
  <tr>
    <td align="center"><sub>Upload and choose background images</sub></td>
    <td align="center"><sub>Works on the phone, too</sub></td>
  </tr>
</table>

## Quick start

### 1. Requirements

- A Samsung The Frame TV on your LAN. Enable *Settings → General → Network → Expert Settings → Power On with Mobile* (network standby).
- A Docker host **on the same LAN** as the TV. The TV is reached directly via websocket, not via the cloud.
- For Home Assistant: a long-lived access token (*Profile → Security → Long-lived access tokens*). A dedicated, non-admin HA user for the Frame is a good idea.

### 2. `docker-compose.yml`

```yaml
services:
  frameartdash:
    image: ghcr.io/konetzed/frameartdash:latest
    container_name: frameartdash
    restart: unless-stopped
    environment:
      TZ: Europe/Berlin
      ADMIN_PASSWORD: ${FAD_PASSWORD}
    volumes:
      - ./data:/data
    ports:
      - "8080:8080"
```

```bash
docker compose up -d
```

### 3. Set it up in the web UI

Open `http://<docker-host>:8080` and sign in with `ADMIN_PASSWORD`.

1. **Source:** enter the dashboard URL (e.g. `http://homeassistant.local:8123/frame-dash/art`) and the Home Assistant token. Click **Render preview** to check the result without touching the TV.
2. **TV:** enter the IP address of the Frame and save. Turn the TV on, click **Start pairing**, and confirm **Allow** on the TV with the remote.
3. **Look:** choose the background (blur, image or gradient). Upload your own background images by drag and drop.
4. Click **Push to the Frame now**. After that, a new image is pushed every interval, but only if the dashboard has changed.

If you change the Home Assistant or dashboard address, enter the token or basic-auth password again. Stored secrets are never sent to a new address.

If `ADMIN_PASSWORD` is not set, a random password is generated on first start and stored in `/data/admin-password.txt` (readable only by the app user). It is not written to the log.

## Two ways to fill the Frame

**Cards** (*Content = cards*): pick a background image under *Look*, then arrange cards in the **Card layout** editor that appears in the web UI.
- Drag a card to move it and use the handles to resize it. Edges and center lines snap.
- On the right you pick entities (with search and live values), texts, icons and the card style: *glass*, *solid*, *outline*, or *none* (text with a shadow straight on the picture).
- Changes are saved automatically. **Render preview** shows the exact 4K picture without touching the TV.

| Card | Shows |
|---|---|
| Clock, Date | Current time and date in Home Assistant's time zone and language |
| Countdown | Days until an `input_datetime`, a date sensor, the next calendar event or a fixed date |
| Text | Headings or sentences with live values: `Outside {sensor.outdoor_temperature}` |
| Value | Icon, name and value, optionally with a 24 h sparkline |
| Big number | One value as large as the card allows |
| Status | On/off, open/closed, locked/unlocked, … highlighted when active |
| Entity list | Several values in rows |
| Bar, Gauge | A value between a minimum and a maximum |
| Graph | History of one or more sensors |
| Weather | Current conditions plus a daily forecast, with rain or snow chance where the weather entity reports it |
| Energy flow | Solar, grid, battery (with level) and home, with flow direction |
| Calendar | Upcoming events of one or more calendars |
| To-do list | Open items of a to-do list |
| People | Who is home, with their profile pictures |
| Now playing | Title, artist and cover art of a media player |
| Camera | A snapshot at render time |
| Sun | Sunrise, sunset and the sun's position |

Every card can be shown only while an entity has a given state. For example, *Now playing* can appear only while music plays, or a *Status* card only while a window is open.

**Dashboard** (*Content = dashboard*): FrameArtDash screenshots a Home Assistant dashboard (or any web page) and frames it on a blurred copy of itself, your image or a gradient.

## Settings

All settings are edited in the web UI and stored in `/data/settings.json` (keep the `data` folder private: it also holds the HA token and the TV token). Every setting can alternatively be given as an environment variable with the same name. A value saved in the UI takes precedence.

### Container environment

| Variable | Default | Description |
|---|---|---|
| `ADMIN_PASSWORD` | *(generated)* | Password for the web UI |
| `TZ` | `UTC` | Time zone, used for the active hours |
| `HTTP_PORT` | `8080` | Port of the web UI |
| `DATA_DIR` | `/data` | Settings, tokens, state, backgrounds and history |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

### Source

| Key | Default | Description |
|---|---|---|
| `LAYOUT` | `dashboard` | `cards` (live cards on your background) or `dashboard` (screenshot of a page) |
| `TARGET_URL` | | Dashboard mode: page to render, e.g. `http://ha.local:8123/frame-dash/art` |
| `HA_TOKEN` | | Home Assistant long-lived access token. Enables Home Assistant mode, required for cards. |
| `HA_URL` | origin of `TARGET_URL` | Home Assistant base URL, e.g. `http://homeassistant.local:8123` |
| `TIME_ZONE` | from Home Assistant | Time zone for clocks and dates, e.g. `Europe/Berlin` |
| `HA_THEME` | | Frontend theme to use, e.g. `frame` |
| `HA_DARK` | | `true`/`false` to force dark/light mode of the theme |
| `HA_LANGUAGE` | from Home Assistant | Language for the HA frontend and card texts (`en`, `de`) |
| `HIDE_CHROME` | `true` | Hide the Home Assistant sidebar and dashboard header |
| `WAIT_SELECTOR` | `home-assistant` in HA mode | CSS selector to wait for before taking the screenshot |
| `VIEWPORT` | `1920x1080` | Browser viewport in CSS pixels |
| `DEVICE_SCALE` | `2` | Device pixel ratio. `1920x1080` × `2` gives native 4K sharpness. |
| `WAIT_MS` | `3000` | Extra wait after loading, so charts and animations can finish |
| `EXTRA_CSS` | | CSS injected into the page |
| `BASIC_AUTH` | | `user:password` for HTTP Basic Auth (generic mode) |
| `EXTRA_HEADERS` | | JSON object of extra request headers, e.g. `{"X-Api-Key": "…"}` |
| `RENDER_TIMEOUT` | `60` | Seconds before rendering is aborted |

### TV

| Key | Default | Description |
|---|---|---|
| `FRAME_HOST` | | IP address of the Frame |
| `FRAME_PORT` | `8002` | Websocket port of the TV |
| `MATTE` | `none` | Matte for the uploaded image, e.g. `none`, `shadowbox_polar`, `modern_apricot` |
| `DRY_RUN` | `false` | Test mode: render previews on schedule, never contact the TV |
| `ONLY_IN_ARTMODE` | `false` | Only upload while the TV is in Art Mode |
| `CLEANUP_UNMANAGED` | `false` | ⚠️ Also delete **all other** uploaded `MY_*` pictures on the TV |
| `UPLOAD_TIMEOUT` | `60` | Seconds to wait for the upload to finish |

**Settings → TV** also shows the TV's own Art Mode settings under **TV screen**: brightness, color temperature, light sensor, motion sensitivity and the screen-off timer, as far as the model reports them. They are read when you open the tab and stored on the TV, not in FrameArtDash: nothing changes unless you move a control, and a change applies right away. Only the signed-in web UI can do this; API keys cannot.

### Look

| Key | Default | Description |
|---|---|---|
| `STYLE` | `blur` | Background: `blur`, `image` or `gradient` |
| `BG_IMAGE` | | Background image for `STYLE=image`: a painting uploaded in the UI. As an environment variable it may also be an absolute path |
| `BG_FIT` | `fill` | How a new painting is shown: `fill` (cropped to the screen) or `whole` (on a soft border). Each painting can be changed afterwards |
| `BG_ROTATE` | `off` | Change between the uploaded paintings: `off`, `cycle` (every refresh), `daily`, or a number with `m`, `h` or `d` such as `4h` |
| `BG_GRADIENT` | `#20242e,#0b0d12` | Top and bottom color for `STYLE=gradient` |
| `BLUR_RADIUS` | `60` | Blur strength for `STYLE=blur` |
| `BLUR_BRIGHTNESS` | `0.45` | Brightness of the blurred background (1 = unchanged) |
| `CANVAS_PADDING` | `8` | Margin around the canvas in percent of the output size |
| `CANVAS_SHADOW` | `true` | Drop shadow below the canvas |
| `CANVAS_TEXTURE` | `false` | Subtle canvas grain on the dashboard |
| `OUTPUT_SIZE` | `3840x2160` | Size of the uploaded image |
| `JPEG_QUALITY` | `90` | JPEG quality (1–100) |

### Schedule

| Key | Default | Description |
|---|---|---|
| `INTERVAL_MIN` | `10` | Minutes between cycles. Uploading a 4K JPEG takes a few seconds; below ~5 minutes makes little sense. |
| `CARDS_ON_DEMAND` | `false` | Cards layout only: show the painting alone until `POST /cards/show` asks for the cards |
| `CARDS_MINUTES` | `15` | How long the cards stay after `POST /cards/show` |
| `ACTIVE_HOURS` | `06-23` | Time window for scheduled cycles (`HH[:MM]-HH[:MM]`, may wrap midnight; `always` disables it) |
| `MIN_UPLOAD_MIN` | `0` | Minimum minutes between scheduled uploads. A change that comes sooner waits, then goes up with the latest values. Pushing by hand and `POST /refresh` do not wait. `0` = no minimum. |
| `DIFF_THRESHOLD` | `4` | Cards upload when anything they show changes. For a dashboard: minimum perceptual hash distance (0–256) that counts as a change. `0` uploads every cycle. |
| `RETRIES` | `3` | Attempts for render, upload and select, with exponential backoff |
| `DEBUG_IMAGES` | `false` | Keep the last screenshot and composed image in `/data/debug/` |

Graphs, sparklines and the sun card move with time, so a card page with one of them is uploaded again at most checks even when no reading has changed. A graph longer than a day is redrawn less often. `MIN_UPLOAD_MIN` limits how often this happens.

With `CARDS_ON_DEMAND`, the painting hangs alone. `POST /cards/show` puts the cards on it, and they leave after `CARDS_MINUTES` or on `POST /cards/hide`. Showing and leaving do not wait for `MIN_UPLOAD_MIN` or the active hours, but the TV still has to be on (and in Art Mode, with `ONLY_IN_ARTMODE`). Each switch is one upload, so it takes about as long as any other.

**When Home Assistant restarts**, the app does not draw from half-loaded values. It counts it as trouble when Home Assistant cannot be reached, says it is not running yet, or most of the entities on the cards are unavailable. The picture on the TV is kept for two checks, 3 minutes apart. From the third, the painting shows with only a small warning, and the cards return as soon as Home Assistant does. Add a **Connection warning** card in the editor to choose where the warning goes and what it says; without one it sits bottom right.

Saving settings in the UI triggers a new cycle right away. That cycle skips the change check once, so a new look reaches the TV immediately. If the TV is off or unreachable, it still renders a preview, which the UI shows under **Preview**.

## Art browser

**Art → Art browser** searches free collections and adds a work to your paintings: pick sources and a subject, search, press **Add**. The work becomes an ordinary painting, so folders, fit, rotation and **Show now** all apply, and its source stays on the painting as a credit with a link back to the collection. Only works that their source offers as public domain, CC0 or open access are listed: the Met, Chicago and Cleveland mark each work, while NASA pictures and Commons files are matched by their stated licence, so check a work's page before you share it. **Paintings only** is on by default and asks the Met, the Art Institute of Chicago and the Cleveland Museum of Art for paintings (Commons already holds paintings; NASA is left out while it is on). Each work also shows how much of it is on the screen when it fills it, and a tick box hides the poor fits. Large pictures are made smaller on the way in (more than a 4K screen can show), and a work you already added is not fetched twice.

Built in: the Met Museum, the Art Institute of Chicago, the Cleveland Museum of Art, Wikimedia Commons (its Google Art Project paintings) and NASA images. None needs a key. **Settings → Art sources** switches each on or off.

**Daily fetch.** Under the results, tick *Fetch a new work every day* to get one work a day from the current search (**Use the current search**) into a folder, keeping the newest 30 (or the number you choose). It only ever removes works it fetched itself, and only while they are still in that folder; they go to the trash like any deleted painting. **Fetch one now** tries it at once.

**Your own sources (IIIF).** Under **Settings → Art sources**, paste the address of a IIIF collection or manifest (Presentation API 2 or 3, usually ending in `.json`) and press **Check**. It shows what it found and every site it will contact; you approve that list when you add the source. A work is only fetched if the document says it is public domain or CC0. Works with no rights statement are refused unless you tick *Include works with no rights statement* for that source. IIIF has no common search, so a custom source is browsed, and the search box filters titles and artists.

**What the app will and will not fetch.** The app asks outside sites for pictures and descriptions, so these rules apply to every request the Art browser makes, built in or your own:

- https only, on the normal port, with no login in the address, and only to site names approved for that source. An address written as numbers, a name without a dot or one ending in `.local`, `.lan` or `.home` is refused.
- Every address a name resolves to must be on the public internet. A name that leads to your own network (the TV, Home Assistant, the router) is refused, and the connection is made to exactly the addresses that were checked.
- Redirects are followed by hand, at most three, and each one must stay on an approved site.
- Answers are cut off at 4 MB for descriptions and 40 MB for pictures, with a time limit. Thumbnails are made again by the app, so nothing a site sends is shown as it came.
- Only someone signed in to the web page can use it or change sources; no API key can. Nothing stored is ever sent to these sites.

The idea of a museum browser comes from [gargross/FrameArtDash](https://github.com/gargross/FrameArtDash) (MIT).

## Home Assistant setup

A dedicated dashboard for the Frame looks much better than your everyday one. Use big tiles, few details and a calm dark theme. Examples:

- [`examples/homeassistant/dashboard.yaml`](examples/homeassistant/dashboard.yaml): a sections dashboard with clock, weather, sensors and a graph
- [`examples/homeassistant/theme.yaml`](examples/homeassistant/theme.yaml): a dark "gallery" theme (HA theme `frame`, dark mode `true`)
- [`examples/homeassistant/rest_command.yaml`](examples/homeassistant/rest_command.yaml): trigger a refresh from automations

FrameArtDash hides the header and sidebar itself (*Hide header and sidebar*). If you already use [kiosk-mode](https://github.com/NemesisRE/kiosk-mode), you can switch that off and append `?kiosk` to the dashboard URL instead.

### Refresh from an automation

The web UI shows a ready-made snippet; **Copy snippet** puts it on your clipboard with the real API key filled in (the page itself only shows the last four characters of the key):

```yaml
rest_command:
  frameartdash_refresh:
    url: http://<docker-host>:8080/refresh
    method: POST
    headers:
      Authorization: "Bearer <api key from the web UI>"
```

Call `rest_command.frameartdash_refresh` when someone enters the room. A refresh ignores the active hours and the change check, but still respects the TV's power state.

## HTTP endpoints

| Endpoint | Auth | Description |
|---|---|---|
| `GET /` | password | Web UI |
| `POST /refresh` | API key | Start a cycle now (`202 Accepted`, or `409` if one is already running). Send the key as `Authorization: Bearer <key>`. |
| `POST /artmode` | API key | Switch a TV that is on (watching TV or an app) to Art Mode with a fresh picture. It draws and uploads first, and switches anyway if that takes long (`cycle` is then `started`), so allow up to two minutes. `200` when the TV is in Art Mode (`changed` is `false` if it already was), `400` with no TV address, `409` if the TV is off or in standby, not paired, the app is busy with it, a switch is already running or test mode is on, `502` on another error, `503` if it cannot be reached or is waiting for Allow, `504` if it did not confirm. `status` in the answer says which. It never turns Art Mode off or wakes a TV. |
| `POST /cards/show` | API key | With `CARDS_ON_DEMAND`: put the cards on the painting for `CARDS_MINUTES`, or `?minutes=N` (1 to 1440). Calling again restarts the time. `202` with `cards_until`, `400` for bad minutes, `409` if cards on demand is off. |
| `POST /cards/hide` | API key | Take them off again (`202`, or `409` if cards on demand is off). |
| `GET /healthz` | none | `200` while the scheduler runs |
| `/api/v1/*` | API key or password | For agents and apps, see [docs/API.md](docs/API.md) |
| `/api/*` | password | JSON API used by the web UI |

The web UI uses a session cookie and plain HTTP. Put it behind a reverse proxy with TLS if you open it beyond your LAN.
The proxy must pass the `Host` header on (or set `X-Forwarded-Host`), or saving from the browser is refused.
After 10 wrong passwords from one address, or 100 in total, sign-in pauses for up to five minutes.

## CLI

The image's entrypoint is `fad`, and `run` is the default command. The other commands are handy for debugging. They read the same `settings.json`.

| Command | Description |
|---|---|
| `fad run` | Web UI and scheduler loop |
| `fad once [--force] [--no-upload] [-o file.jpg]` | A single cycle |
| `fad pair [--force]` | Pair with the TV and store the token |
| `fad status` | Power state, current artwork, uploaded pictures and saved state |
| `fad cleanup` | Delete stale images uploaded by FrameArtDash |

## How cleanup works

`/data/state.json` records every content ID FrameArtDash uploaded, plus the one currently selected. After a new image has been uploaded **and** selected, all other recorded IDs are deleted. If a select fails, the new upload is still recorded, and it is removed in a later cycle. Pictures that you uploaded yourself are never touched unless `CLEANUP_UNMANAGED=true`.

## Troubleshooting

- **Cycle skipped: TV is off/standby.** The TV must be on (Art Mode or TV). Check network standby, and that the container can reach the TV (**Check TV** in the UI).
- **“The TV is on and took the connection but did not answer”** or **“…answered that it would not let this app in.”** The TV may be waiting for you to press Allow, or no longer accepts the saved token (the first looks like a TV showing the question, the second like a refusal). A scheduled push waits only a few seconds, so use **Start pairing** with *Request a new token*, which waits a minute.
- **`ms.channel.timeOut` / no Allow prompt.** Turn the TV on and start pairing again with *Request a new token*.
- **Login page in the image.** The Home Assistant token is invalid, or *Home Assistant URL* doesn't match the origin of the dashboard URL.
- **Header still visible.** The HA frontend layout changes from time to time. Use *Extra CSS*, or kiosk-mode with `?kiosk`.
- **Nothing gets uploaded.** Nothing on the cards changed, the minimum time between uploads is not over, or a dashboard has not changed enough (lower the change threshold). **Push to the Frame now** uploads anyway.
- **Inspect what is rendered.** Click **Render preview**, or enable *Keep debug images* and look at `/data/debug/`.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
playwright install --only-shell chromium
pytest
DATA_DIR=./data ADMIN_PASSWORD=dev fad run   # web UI on http://localhost:8080
```

The card layout is stored in `/data/cards.json`. For local development without a Home Assistant instance, `python tests/fake_ha_server.py 8124` serves demo data. Use `HA_URL=http://127.0.0.1:8124` and the token `test-token`.

## License

[MIT](LICENSE). Bundled icons and fonts are listed in [THIRD_PARTY.md](THIRD_PARTY.md).

"""Settings: edited in the web UI, persisted in ``/data/settings.json``.

Every setting has a key (``TARGET_URL`` …). Values are looked up in this order:
``settings.json`` (written by the web UI), then environment variables, then the
built-in default. Only ``ADMIN_PASSWORD``, ``HTTP_PORT``, ``DATA_DIR``,
``LOG_LEVEL`` and ``TZ`` are meant to be set as container environment.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from PIL import ImageColor

from frameartdash.backgrounds import FITS, MAX_PIXELS, BackgroundError, Backgrounds, rotation_period
from frameartdash.files import atomic_write

log = logging.getLogger(__name__)

STYLES = ("blur", "image", "gradient")
LAYOUTS = ("dashboard", "cards")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    group: str
    default: str = ""
    kind: str = "text"  # text | url | secret | number | bool | select | textarea | background
    help: str = ""
    options: tuple[str, ...] = ()
    only: str = ""  # shown only for this LAYOUT


GROUPS = ("Source", "TV", "Look", "Schedule")

FIELDS: tuple[Field, ...] = (
    # Source
    Field(
        "LAYOUT",
        "Content",
        "Source",
        "dashboard",
        kind="select",
        options=LAYOUTS,
        help="cards: live Home Assistant cards placed on your painting with the card editor. "
        "dashboard: a screenshot of a web page.",
    ),
    Field(
        "TARGET_URL",
        "Dashboard URL",
        "Source",
        kind="url",
        help="The web page to take the picture of, e.g. http://homeassistant.local:8123/frame-dash/art",
        only="dashboard",
    ),
    Field(
        "HA_TOKEN",
        "Home Assistant token",
        "Source",
        kind="secret",
        help="Lets the app read your Home Assistant values. In Home Assistant, open your profile, then"
        " Security, and create a long-lived access token.",
    ),
    Field(
        "HA_URL",
        "Home Assistant URL",
        "Source",
        kind="url",
        help="Where Home Assistant is, e.g. http://homeassistant.local:8123. Needed for cards; for a "
        "dashboard it defaults to the dashboard's address.",
    ),
    Field(
        "HA_THEME",
        "HA theme",
        "Source",
        help="Home Assistant theme to use for the picture, e.g. frame. Empty: the dashboard's usual theme.",
        only="dashboard",
    ),
    Field(
        "HA_DARK",
        "Dark mode",
        "Source",
        kind="select",
        options=("", "true", "false"),
        help="Force the theme's dark mode (true) or light mode (false) for the picture.",
        only="dashboard",
    ),
    Field(
        "HA_LANGUAGE",
        "Language",
        "Source",
        help="Language of dates and words on the picture, e.g. en or de. Empty: Home Assistant's language.",
    ),
    Field(
        "TIME_ZONE",
        "Time zone",
        "Source",
        help="Time zone for dates and times on the picture, e.g. Europe/Berlin. Empty: Home Assistant's.",
    ),
    Field(
        "HIDE_CHROME",
        "Hide header and sidebar",
        "Source",
        "true",
        kind="bool",
        only="dashboard",
        help="Leaves Home Assistant's top bar and side menu out of the picture.",
    ),
    Field(
        "WAIT_SELECTOR",
        "Wait for selector",
        "Source",
        help="The picture is taken once this part of the page (a CSS selector) has appeared. Empty: "
        "waits for the Home Assistant app when a token is set.",
        only="dashboard",
    ),
    Field(
        "VIEWPORT",
        "Viewport",
        "Source",
        "1920x1080",
        help="Size of the browser window the page is drawn in, as width x height. A smaller size makes"
        " everything on the page larger.",
        only="dashboard",
    ),
    Field(
        "DEVICE_SCALE",
        "Device scale",
        "Source",
        "2",
        kind="number",
        help="Sharpness. A 1920x1080 window at scale 2 gives a sharp 4K picture.",
        only="dashboard",
    ),
    Field(
        "WAIT_MS",
        "Extra wait (ms)",
        "Source",
        "3000",
        kind="number",
        help="Extra time after the page loads, so charts and animations can finish. 1000 = one second.",
        only="dashboard",
    ),
    Field(
        "EXTRA_CSS",
        "Extra CSS",
        "Source",
        kind="textarea",
        only="dashboard",
        help="Your own style rules, added to the page before the picture is taken, e.g. to hide a button.",
    ),
    Field(
        "BASIC_AUTH",
        "Basic auth",
        "Source",
        kind="secret",
        help="Only for a page that asks for a name and password. Written as user:password.",
        only="dashboard",
    ),
    Field(
        "EXTRA_HEADERS",
        "Extra headers",
        "Source",
        kind="textarea",
        help='Only if the page needs extra HTTP headers, written as JSON, e.g. {"X-Api-Key": "…"}',
        only="dashboard",
    ),
    Field(
        "RENDER_TIMEOUT",
        "Render timeout (s)",
        "Source",
        "60",
        kind="number",
        help="How many seconds drawing the picture may take before it counts as failed.",
    ),
    # TV
    Field(
        "FRAME_HOST",
        "TV IP address",
        "TV",
        help="The Frame's address on your network, e.g. 192.168.1.50. Look in the TV's network settings.",
    ),
    Field(
        "FRAME_PORT",
        "TV port",
        "TV",
        "8002",
        kind="number",
        help="The network port the app uses to reach the TV. Leave 8002 unless your TV needs another.",
    ),
    Field(
        "MATTE",
        "Matte",
        "TV",
        "none",
        help="A colored border the TV draws around the picture, like the mat in a picture frame. It "
        "takes up space at the edges, where cards may sit. none = no border. Otherwise type "
        "style_color, e.g. shadowbox_polar. Styles: modern, modernthin, modernwide, flexible, "
        "shadowbox, panoramic, triptych, mix, squares. Colors: black, neutral, antique, warm, "
        "polar, sand, seafoam, sage, burgandy, navy, apricot, byzantine, lavender, redorange, "
        "skyblue, turquoise. Your TV may not offer all of them.",
    ),
    Field(
        "DRY_RUN",
        "Test mode",
        "TV",
        "false",
        kind="bool",
        help="Draws pictures on schedule but never contacts the TV. For trying settings out.",
    ),
    Field(
        "ONLY_IN_ARTMODE",
        "Only while in Art Mode",
        "TV",
        "false",
        kind="bool",
        help="On: nothing is uploaded unless the TV is in Art Mode. Off: also uploads while you watch "
        "TV, without interrupting; the picture is there the next time Art Mode is on.",
    ),
    Field(
        "CLEANUP_UNMANAGED",
        "Delete all other uploaded pictures",
        "TV",
        "false",
        kind="bool",
        help="Careful: also deletes every picture in My Photos on the TV that this app did not upload,"
        " including your own.",
    ),
    Field(
        "UPLOAD_TIMEOUT",
        "Upload timeout (s)",
        "TV",
        "60",
        kind="number",
        help="How many seconds to wait for the TV to take a picture. Raise it if uploads fail on a "
        "slow network.",
    ),
    # Look
    Field(
        "STYLE",
        "Background",
        "Look",
        "blur",
        kind="select",
        options=STYLES,
        help="What is behind your cards or dashboard. image: one of your paintings. gradient: two "
        "colors. blur: a blurred copy of the dashboard (with cards, this shows the gradient).",
    ),
    Field("BG_IMAGE", "Paintings", "Look", kind="background", help="Used with background = image"),
    Field(
        "BG_ROTATE",
        "Rotate paintings",
        "Look",
        "off",
        kind="rotation",
        help="off, cycle (every refresh), daily, or a number with m, h or d such as 4h.",
    ),
    # Custom intervals live in their own key: 0.5.0 refuses to start on an unknown BG_ROTATE value,
    # but ignores unknown keys, so going back to it stays possible.
    Field("BG_ROTATE_EVERY", "Rotation interval", "Look", kind="rotation", help="Such as 30m, 4h or 2d."),
    Field("BG_FIT", "Fit for new paintings", "Look", "fill", kind="panel", help="fill or whole"),
    Field(
        "BG_GRADIENT",
        "Gradient colors",
        "Look",
        "#20242e,#0b0d12",
        help="Top and bottom color, e.g. #20242e,#0b0d12. Used for the gradient, and by cards when "
        "there is no painting.",
    ),
    Field(
        "BLUR_RADIUS",
        "Blur radius",
        "Look",
        "60",
        kind="number",
        only="dashboard",
        help="How soft the blurred background is. A higher number is blurrier.",
    ),
    Field(
        "BLUR_BRIGHTNESS",
        "Blur brightness",
        "Look",
        "0.45",
        kind="number",
        help="How bright the blurred background is. 1 = unchanged, lower is darker.",
        only="dashboard",
    ),
    Field(
        "CANVAS_PADDING",
        "Margin (%)",
        "Look",
        "8",
        kind="number",
        only="dashboard",
        help="Space around the dashboard, as a percentage of the screen.",
    ),
    Field(
        "CANVAS_SHADOW",
        "Drop shadow",
        "Look",
        "true",
        kind="bool",
        only="dashboard",
        help="A shadow under the dashboard, so it stands out from the background.",
    ),
    Field(
        "CANVAS_TEXTURE",
        "Canvas texture",
        "Look",
        "false",
        kind="bool",
        only="dashboard",
        help="A faint canvas grain over the dashboard, so it looks more like a painting.",
    ),
    Field(
        "OUTPUT_SIZE",
        "Output size",
        "Look",
        "3840x2160",
        help="Size in pixels of the picture sent to the TV. 3840x2160 for a 4K Frame; the 32-inch "
        "Frame is 1920x1080.",
    ),
    Field(
        "JPEG_QUALITY",
        "JPEG quality",
        "Look",
        "90",
        kind="number",
        help="Compression of the picture sent to the TV, up to 100. Higher is sharper and a bigger "
        "file; 90 or more keeps full color detail.",
    ),
    # Schedule
    Field(
        "INTERVAL_MIN",
        "Interval (min)",
        "Schedule",
        "10",
        kind="number",
        help="How often, in minutes, the app checks your cards or dashboard. It only uploads if "
        "something changed.",
    ),
    Field(
        "MIN_UPLOAD_MIN",
        "Minimum between uploads (min)",
        "Schedule",
        "0",
        kind="number",
        help="A change that comes sooner waits, then goes up with the latest values. 0 = no minimum. "
        "Pushing to the Frame by hand does not wait.",
    ),
    Field(
        "CARDS_ON_DEMAND",
        "Cards only when asked for",
        "Schedule",
        "false",
        kind="bool",
        help="The painting shows alone until something calls POST /cards/show, such as a Home Assistant"
        " automation. The cards leave again after the time below, or on POST /cards/hide.",
        only="cards",
    ),
    Field(
        "CARDS_MINUTES",
        "Show cards for (min)",
        "Schedule",
        "15",
        kind="number",
        help="How long the cards stay after POST /cards/show, unless the call says otherwise.",
        only="cards",
    ),
    Field(
        "ACTIVE_HOURS",
        "Active hours",
        "Schedule",
        "06-23",
        help="Hours when the app updates the TV by itself, e.g. 06-23 or 06:30-22:00, on the server's "
        "clock. always = no limit. Pushing by hand works at any time.",
    ),
    Field(
        "DIFF_THRESHOLD",
        "Change threshold",
        "Schedule",
        "4",
        kind="number",
        help="Cards upload when anything they show changes. For a dashboard this is the smallest "
        "picture change (0–256) that counts. 0 uploads every cycle.",
    ),
    Field(
        "RETRIES",
        "Retries",
        "Schedule",
        "3",
        kind="number",
        help="How many times to try drawing or uploading a picture before giving up.",
    ),
    Field(
        "DEBUG_IMAGES",
        "Keep debug images",
        "Schedule",
        "false",
        kind="bool",
        help="For troubleshooting: keeps the last screenshot and finished picture in the data folder, "
        "under debug.",
    ),
)

FIELD_MAP = {f.key: f for f in FIELDS}
DEFAULTS = {f.key: f.default for f in FIELDS}
SECRET_KEYS = frozenset(f.key for f in FIELDS if f.kind == "secret")


def _str(env: dict[str, str], name: str, default: str = "") -> str:
    value = env.get(name)
    if value is None:
        value = DEFAULTS.get(name, default)
    return str(value).strip()


def _bool(env: dict[str, str], name: str, default: bool = False) -> bool:
    raw = _str(env, name)
    if raw == "":
        return default
    value = raw.lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name}: expected a boolean, got {raw!r}")


def _int(env: dict[str, str], name: str, minimum: int | None = None, default: int = 0) -> int:
    raw = _str(env, name)
    if raw == "":
        return default
    try:
        value = int(float(raw))
    except (ValueError, OverflowError):
        raise ConfigError(f"{name}: expected an integer, got {raw!r}") from None
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name}: must be >= {minimum}, got {value}")
    return value


def _float(env: dict[str, str], name: str) -> float:
    raw = _str(env, name)
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{name}: expected a number, got {raw!r}") from None


def parse_size(value: str, name: str) -> tuple[int, int]:
    try:
        w, h = value.lower().replace(" ", "").split("x")
        size = int(w), int(h)
    except ValueError:
        raise ConfigError(f"{name}: expected WIDTHxHEIGHT, got {value!r}") from None
    if size[0] <= 0 or size[1] <= 0:
        raise ConfigError(f"{name}: dimensions must be positive, got {value!r}")
    return size


def _check_new_values(changes: dict[str, str | None]) -> None:
    """Refuse on saving what would only fail later. Loading stays as lenient as it was."""
    for name in ("OUTPUT_SIZE", "VIEWPORT"):
        if value := (changes.get(name) or "").strip():
            width, height = parse_size(value, name)
            if max(width, height) > 7680 or width * height > MAX_PIXELS:
                raise ConfigError(f"{name}: at most 8K, got {value!r}")
    for name, lowest, highest in (("DEVICE_SCALE", 0.1, 8), ("BLUR_BRIGHTNESS", 0, 10)):
        if value := (changes.get(name) or "").strip():
            number = _float({name: value}, name)
            if not lowest <= number <= highest:
                raise ConfigError(f"{name}: must be between {lowest} and {highest}, got {value!r}")
    for color in (changes.get("BG_GRADIENT") or "").split(","):
        if color.strip():
            try:
                ImageColor.getrgb(color.strip())
            except ValueError:
                raise ConfigError(
                    f"BG_GRADIENT: {color.strip()!r} is not a color. Use hex or color names, "
                    "such as #20242e,navy"
                ) from None


def parse_active_hours(value: str) -> tuple[time, time] | None:
    """Parse ``HH[:MM]-HH[:MM]``. The window may wrap midnight (``22-06``).

    An empty value or ``always`` disables the window. ``24`` is accepted as end of day.
    """
    value = value.strip().lower()
    if value in ("", "always", "*", "00-24", "0-24"):
        return None

    def parse_point(point: str) -> time:
        hh, _, mm = point.partition(":")
        hour, minute = int(hh), int(mm or 0)
        if hour == 24 and minute == 0:
            return time(23, 59, 59, 999999)
        return time(hour, minute)

    try:
        start, end = value.split("-")
        return parse_point(start), parse_point(end)
    except ValueError:
        raise ConfigError(f"ACTIVE_HOURS: expected e.g. '06-23' or '06:30-22:15', got {value!r}") from None


def in_window(window: tuple[time, time] | None, now: time) -> bool:
    if window is None:
        return True
    start, end = window
    if start <= end:
        return start <= now < end
    return now >= start or now < end


@dataclass(frozen=True)
class Settings:
    # Render
    layout: str = "dashboard"
    target_url: str = ""
    ha_token: str = ""
    ha_url: str = ""
    ha_theme: str = ""
    ha_dark: bool | None = None
    ha_language: str = ""
    time_zone: str = ""
    hide_chrome: bool = True
    wait_selector: str = ""
    viewport: tuple[int, int] = (1920, 1080)
    device_scale: float = 2.0
    wait_ms: int = 3000
    extra_css: str = ""
    basic_auth: tuple[str, str] | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)
    render_timeout: int = 60

    # Compose
    output_size: tuple[int, int] = (3840, 2160)
    style: str = "blur"
    bg_image: str = ""
    bg_rotate: str = "off"
    bg_fit: str = "fill"
    bg_gradient: tuple[str, str] = ("#20242e", "#0b0d12")
    blur_radius: int = 60
    blur_brightness: float = 0.45
    canvas_padding: float = 8.0
    canvas_shadow: bool = True
    canvas_texture: bool = False
    jpeg_quality: int = 90

    # Frame
    frame_host: str = ""
    frame_port: int = 8002
    matte: str = "none"
    only_in_artmode: bool = False
    dry_run: bool = False
    upload_timeout: int = 60
    cleanup_unmanaged: bool = False

    # Schedule / diff
    interval_min: int = 10
    min_upload_min: int = 0
    cards_on_demand: bool = False
    cards_minutes: int = 15
    active_hours: tuple[time, time] | None = None
    diff_threshold: int = 4
    retries: int = 3

    # Service (environment only)
    http_port: int = 8080
    data_dir: Path = Path("/data")
    debug_images: bool = False
    log_level: str = "INFO"

    @property
    def ha_mode(self) -> bool:
        return bool(self.ha_token)

    @property
    def configured(self) -> bool:
        if self.layout == "cards":
            return bool(self.ha_url and self.ha_token)
        return bool(self.target_url)

    @property
    def not_configured_reason(self) -> str:
        if self.layout == "cards":
            return "cards need the Home Assistant URL and token"
        return "no dashboard URL configured"

    @property
    def cards_file(self) -> Path:
        return self.data_dir / "cards.json"

    @property
    def token_file(self) -> Path:
        return self.data_dir / "tv-token.txt"

    @property
    def cards_until_file(self) -> Path:
        # Apart from state.json: a request writes it while a cycle may be saving the state.
        return self.data_dir / "cards_until.txt"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def debug_dir(self) -> Path:
        return self.data_dir / "debug"

    @property
    def backgrounds_dir(self) -> Path:
        return self.data_dir / "backgrounds"

    def current_bg_image(
        self, now: datetime | None = None, snapshot: tuple[list[str], dict] | None = None
    ) -> str:
        """The background image for this render: the selected one, or the painting whose
        turn it is when BG_ROTATE is on."""
        if self.style != "image":
            return self.bg_image
        period = rotation_period(self.bg_rotate, self.interval_min)
        if period is None:
            return self.bg_image
        now = now or datetime.now().astimezone()
        name = Backgrounds(self.backgrounds_dir).pick(period, now, *(snapshot or ()))
        return str(self.backgrounds_dir / name) if name else self.bg_image

    def screen_bg_image(self, now: datetime | None = None) -> str:
        """The file to draw for the current painting, framed as chosen for it."""
        image = self.current_bg_image(now)
        if not image:
            return ""
        return str(Backgrounds(self.backgrounds_dir).screen_file(image, self.output_size))

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        """Build settings from a flat key/value mapping (environment or merged settings)."""
        env = dict(os.environ if env is None else env)
        data_dir = Path(_str(env, "DATA_DIR", "/data"))

        target_url = _str(env, "TARGET_URL")
        target = urlsplit(target_url)
        if target_url and (target.scheme not in ("http", "https") or not target.hostname):
            raise ConfigError(f"TARGET_URL must be an http(s) URL, got {target_url!r}")

        ha_token = _str(env, "HA_TOKEN")
        ha_url = _str(env, "HA_URL")
        if not ha_url and target_url:
            parts = urlsplit(target_url)
            ha_url = f"{parts.scheme}://{parts.netloc}"
        ha_url = ha_url.rstrip("/")

        ha_dark = None if _str(env, "HA_DARK") == "" else _bool(env, "HA_DARK")

        layout = _str(env, "LAYOUT").lower() or "dashboard"
        if layout not in LAYOUTS:
            raise ConfigError(f"LAYOUT must be one of {', '.join(LAYOUTS)}, got {layout!r}")

        style = _str(env, "STYLE").lower() or "blur"
        if style not in STYLES:
            raise ConfigError(f"STYLE must be one of {', '.join(STYLES)}, got {style!r}")
        rotate = _str(env, "BG_ROTATE").lower() or "off"
        every = _str(env, "BG_ROTATE_EVERY").lower()
        if every and rotate != "off":
            rotate = every
        try:
            rotation_period(rotate, 1)
        except BackgroundError as e:
            raise ConfigError(f"BG_ROTATE: {e}") from None
        bg_fit = _str(env, "BG_FIT").lower() or "fill"
        if bg_fit not in FITS:
            raise ConfigError(f"BG_FIT must be one of {', '.join(FITS)}, got {bg_fit!r}")
        bg_image = _str(env, "BG_IMAGE")
        if bg_image and not os.path.isabs(bg_image):
            bg_image = str(data_dir / "backgrounds" / bg_image)
        if style == "image" and not bg_image:
            raise ConfigError("Background 'image' requires a background image")

        gradient = [c.strip() for c in _str(env, "BG_GRADIENT").split(",") if c.strip()]
        if len(gradient) == 1:
            gradient = gradient * 2
        if len(gradient) != 2:
            raise ConfigError("BG_GRADIENT: expected one or two colors, e.g. '#20242e,#0b0d12'")

        padding = _float(env, "CANVAS_PADDING")
        if not 0 <= padding < 50:
            raise ConfigError(f"CANVAS_PADDING must be between 0 and 50 (percent), got {padding}")

        basic_auth = None
        if raw := _str(env, "BASIC_AUTH"):
            user, sep, password = raw.partition(":")
            if not sep:
                raise ConfigError("BASIC_AUTH: expected 'user:password'")
            basic_auth = (user, password)

        extra_headers: dict[str, str] = {}
        if raw := _str(env, "EXTRA_HEADERS"):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as e:
                raise ConfigError(f"EXTRA_HEADERS: invalid JSON ({e})") from None
            if not isinstance(parsed, dict):
                raise ConfigError("EXTRA_HEADERS: expected a JSON object")
            extra_headers = {str(k): str(v) for k, v in parsed.items()}

        wait_selector = _str(env, "WAIT_SELECTOR") or ("home-assistant" if ha_token else "")

        quality = _int(env, "JPEG_QUALITY", minimum=1)
        if quality > 100:
            raise ConfigError(f"JPEG_QUALITY must be <= 100, got {quality}")

        time_zone = _str(env, "TIME_ZONE")
        if time_zone:
            try:
                ZoneInfo(time_zone)
            except Exception:  # noqa: BLE001 - any lookup error means an invalid name
                raise ConfigError(f"TIME_ZONE: unknown time zone {time_zone!r}") from None

        return cls(
            layout=layout,
            target_url=target_url,
            ha_token=ha_token,
            ha_url=ha_url,
            ha_theme=_str(env, "HA_THEME"),
            ha_dark=ha_dark,
            ha_language=_str(env, "HA_LANGUAGE"),
            time_zone=time_zone,
            hide_chrome=_bool(env, "HIDE_CHROME", True),
            wait_selector=wait_selector,
            viewport=parse_size(_str(env, "VIEWPORT"), "VIEWPORT"),
            device_scale=_float(env, "DEVICE_SCALE"),
            wait_ms=_int(env, "WAIT_MS", minimum=0),
            extra_css=_str(env, "EXTRA_CSS"),
            basic_auth=basic_auth,
            extra_headers=extra_headers,
            render_timeout=_int(env, "RENDER_TIMEOUT", minimum=5),
            output_size=parse_size(_str(env, "OUTPUT_SIZE"), "OUTPUT_SIZE"),
            style=style,
            bg_image=bg_image,
            bg_rotate=rotate,
            bg_fit=bg_fit,
            bg_gradient=(gradient[0], gradient[1]),
            blur_radius=_int(env, "BLUR_RADIUS", minimum=0),
            blur_brightness=_float(env, "BLUR_BRIGHTNESS"),
            canvas_padding=padding,
            canvas_shadow=_bool(env, "CANVAS_SHADOW", True),
            canvas_texture=_bool(env, "CANVAS_TEXTURE"),
            jpeg_quality=quality,
            frame_host=_str(env, "FRAME_HOST"),
            frame_port=_int(env, "FRAME_PORT", minimum=1),
            matte=_str(env, "MATTE") or "none",
            only_in_artmode=_bool(env, "ONLY_IN_ARTMODE"),
            dry_run=_bool(env, "DRY_RUN"),
            upload_timeout=_int(env, "UPLOAD_TIMEOUT", minimum=5),
            cleanup_unmanaged=_bool(env, "CLEANUP_UNMANAGED"),
            interval_min=_int(env, "INTERVAL_MIN", minimum=1),
            min_upload_min=_int(env, "MIN_UPLOAD_MIN", minimum=0),
            cards_on_demand=_bool(env, "CARDS_ON_DEMAND"),
            cards_minutes=_int(env, "CARDS_MINUTES", minimum=1, default=15),
            active_hours=parse_active_hours(_str(env, "ACTIVE_HOURS")),
            diff_threshold=_int(env, "DIFF_THRESHOLD", minimum=0),
            retries=_int(env, "RETRIES", minimum=1),
            http_port=_int(env, "HTTP_PORT", minimum=0, default=8080),
            data_dir=data_dir,
            debug_images=_bool(env, "DEBUG_IMAGES"),
            log_level=(_str(env, "LOG_LEVEL") or "INFO").upper(),
        )


# Hidden secrets and the settings that decide where they are sent (the first one set wins).
SECRET_DESTINATIONS = {"HA_TOKEN": ("HA_URL", "TARGET_URL"), "BASIC_AUTH": ("TARGET_URL",)}


def _destination(values: dict[str, str], keys: tuple[str, ...]) -> tuple[str, str] | None:
    for key in keys:
        url = str(values.get(key) or "").strip()
        if url:
            parts = urlsplit(url)
            # Without a host it cannot be compared, so it counts as a different address.
            return (parts.scheme.lower(), parts.netloc.lower()) if parts.netloc else ("", url)
    return None


def _check_secret_destinations(before: dict, after: dict, changes: dict) -> None:
    """A stored secret is never sent to a new address: it has to be entered again.

    Without this, anyone who can save settings could point the URL at their own server
    and receive a token they are not allowed to read.
    """
    for secret, url_keys in SECRET_DESTINATIONS.items():
        new = _destination(after, url_keys)
        if after.get(secret) and new and new != _destination(before, url_keys) and not changes.get(secret):
            label = FIELD_MAP[secret].label
            raise ConfigError(f"The address changed, so enter the {label} again (or clear it)")


class SettingsStore:
    """Reads and writes ``settings.json`` and merges it with the environment."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        self.env = dict(os.environ if env is None else env)
        self.data_dir = Path(self.env.get("DATA_DIR", "/data"))
        self.path = self.data_dir / "settings.json"

    def stored(self) -> dict[str, str]:
        try:
            raw = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as e:
            raise ConfigError(f"Could not read {self.path}: {e}") from None
        values = {k: str(v) for k, v in raw.items() if k in FIELD_MAP}
        image = values.get("BG_IMAGE", "")
        if image and not self._own_painting(image):
            log.warning("Ignoring BG_IMAGE in %s: it is not a painting in the data folder", self.path)
            del values["BG_IMAGE"]
        return values

    def _own_painting(self, value: str) -> bool:
        """A plain file name, or the full path of a file directly in the backgrounds folder."""
        name = Path(value).name
        return name not in ("", "..") and value in (name, str(self.data_dir / "backgrounds" / name))

    def merged(self, stored: dict[str, str] | None = None) -> dict[str, str]:
        return {**self.env, **(self.stored() if stored is None else stored)}

    def load(self) -> Settings:
        return Settings.from_env(self.merged())

    def effective(self) -> dict[str, str]:
        """Current raw value of every UI field (settings.json → env → default)."""
        merged = self.merged()
        return {f.key: str(merged.get(f.key, f.default)) for f in FIELDS}

    def update(self, changes: dict[str, str | None]) -> Settings:
        """Apply UI changes. ``None`` resets a key to env/default. Validates before writing."""
        stored = self.stored()
        before = self.merged(dict(stored))
        for key, value in changes.items():
            if key not in FIELD_MAP:
                raise ConfigError(f"Unknown setting {key}")
            if value is None:
                stored.pop(key, None)
            else:
                stored[key] = str(value).strip()
        image = stored.get("BG_IMAGE", "")
        if "BG_IMAGE" in changes and image and image != before.get("BG_IMAGE"):
            library = Backgrounds(self.data_dir / "backgrounds")
            if not (self._own_painting(image) and Path(image).name in library.list()):
                raise ConfigError("BG_IMAGE: choose one of the uploaded paintings")
        _check_new_values(changes)
        _check_secret_destinations(before, self.merged(stored), changes)
        settings = Settings.from_env(self.merged(stored))
        if "VIEWPORT" in changes or "DEVICE_SCALE" in changes:
            width, height = (round(side * settings.device_scale) for side in settings.viewport)
            if width * height > MAX_PIXELS:
                raise ConfigError(
                    f"VIEWPORT times DEVICE_SCALE is {width}x{height}: at most 8K can be captured"
                )
        self.data_dir.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(stored, indent=2, sort_keys=True), mode=0o600)
        return settings

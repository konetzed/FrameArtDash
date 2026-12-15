"""Thin async wrapper around the Samsung Frame art API (samsungframetv)."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager

from samsungframetv.async_art import SamsungTVAsyncArt
from samsungframetv.exceptions import ChannelTimeoutError, ConnectionFailure, UnauthorizedError

from frameartdash.config import Settings

log = logging.getLogger(__name__)

# Category of user uploaded pictures ("My Photos"); their content IDs start with MY_.
MY_PHOTOS = "MY-C0002"

# Power states reported by samsungframetv.get_power_state().
POWER_ON_STATES = ("on", "tv", "art")


# Addresses some TVs put in conn_info that mean "this TV", not a host to connect to.
_UNSPECIFIED = ("", "0.0.0.0", "::", "127.0.0.1", "localhost")


class _FrameArt(SamsungTVAsyncArt):
    """SamsungTVAsyncArt that connects transfers to the TV itself when it names no usable address.

    Some Frames answer an upload with conn_info {"ip": "0.0.0.0", "port": ...}; connecting to
    0.0.0.0 fails with ECONNREFUSED, so use the TV's own host for the transfer socket instead.
    """

    async def _open_d2d_connection(self, conn_info, secured=None):
        ip = str(conn_info.get("ip") or "").strip()
        if ip in _UNSPECIFIED:
            log.debug("TV named %r for the transfer socket, using %s", ip, self.host)
            conn_info = {**conn_info, "ip": self.host}
        return await super()._open_d2d_connection(conn_info, secured)


class FrameError(RuntimeError):
    pass


class FrameUnreachable(FrameError):
    """The TV did not answer, typically because it is switched off."""


class FrameNotAllowed(FrameUnreachable):
    """The TV is on but did not let the app in, typically because it waits for Allow."""


class FrameNotPaired(FrameUnreachable):
    """There is no token for the TV yet, so it was not contacted."""


# The TV's encrypted port, which needs a token. Connecting without one asks for Allow on the TV.
SECURE_PORT = 8002
NOT_PAIRED = (
    "Not paired with the TV yet. Turn the TV on, open the TV tab under Settings, press “Start pairing” "
    "and then press Allow on the TV."
)

# Seconds the TV has to answer when a connection is opened.
OPEN_TIMEOUT = 10

_FIX = (
    "Press Allow if the TV shows the question. If this keeps happening, open the TV tab under Settings, "
    "tick “Request a new token”, press “Start pairing” and then press Allow on the TV."
)
# The TV took the connection and then said nothing. That is how it looks while it shows the Allow
# question, which it does when it no longer accepts the saved token (after a long power-off, say).
NOT_ANSWERED = (
    "The TV is on and took the connection but did not answer, as if it were waiting for Allow. " + _FIX
)
# The TV answered that it would not open the channel: no token, one it does not accept, or Allow refused.
NOT_LET_IN = "The TV is on and answered that it would not let this app in. " + _FIX
REFUSED = (
    "The TV refused this app. Allow FrameArtDash in the TV's device connection settings, or remove it "
    "there and use “Start pairing” on the TV tab."
)


def _not_let_in(error: Exception) -> str | None:
    """Why the TV took the connection but would not open the channel, as a message; None if it did not."""
    if isinstance(error, ChannelTimeoutError):
        return NOT_LET_IN
    # The library has no class of its own for a TV that stays silent; test_frame pins the wording.
    if isinstance(error, ConnectionFailure) and "did not answer within" in str(error):
        return NOT_ANSWERED
    return None


class Frame:
    def __init__(self, settings: Settings) -> None:
        if not settings.frame_host:
            raise FrameError("FRAME_HOST is not set")
        self.settings = settings
        self._tv: SamsungTVAsyncArt | None = None

    async def open(self) -> None:
        self.settings.token_file.parent.mkdir(parents=True, exist_ok=True)
        # The constructor checks the token synchronously, keep it off the event loop.
        self._tv = await asyncio.to_thread(
            _FrameArt,
            host=self.settings.frame_host,
            port=self.settings.frame_port,
            token_file=str(self.settings.token_file),
            timeout=OPEN_TIMEOUT,
            name="FrameArtDash",
        )
        await self._tv.start_listening()

    async def is_on(self) -> bool:
        """Asks the TV's status page, which needs no permission. False if that does not answer."""
        try:
            info = await asyncio.wait_for(self.tv._get_device_info(), 5)
        except Exception as e:  # noqa: BLE001 - "cannot tell" is an answer here
            log.debug("Could not ask the TV whether it is on: %s", e)
            return False
        return bool(info) and info.get("device", {}).get("PowerState", "on") == "on"

    async def close(self) -> None:
        if self._tv is not None:
            try:
                await self._tv.close()
            except Exception as e:  # noqa: BLE001 - closing must never raise
                log.debug("Error closing Frame connection: %s", e)
            self._tv = None

    @property
    def tv(self) -> SamsungTVAsyncArt:
        if self._tv is None:
            raise FrameError("Frame connection is not open")
        return self._tv

    async def power_state(self) -> str:
        """One of 'off', 'standby', 'tv', 'art' or 'on'."""
        return await self.tv.get_power_state()

    async def art_mode(self) -> bool:
        """True when the TV reports that Art Mode is on."""
        return str(await self.tv.get_artmode()).lower() == "on"

    async def enter_art_mode(self, timeout: float) -> bool:
        """Ask the TV to switch to Art Mode; True once it reports the switch. It cannot wake a TV
        that is off, and one that is still booting may ignore the request."""
        return bool(await self.tv.set_artmode("on", timeout=timeout))

    async def upload(self, jpeg: bytes) -> str:
        content_id = await self.tv.upload(
            jpeg,
            file_type="JPEG",
            matte=self.settings.matte,
            portrait_matte=self.settings.matte,
            timeout=self.settings.upload_timeout,
        )
        if not content_id:
            raise FrameError("upload finished without a content id")
        return content_id

    async def select(self, content_id: str, show: bool = False) -> None:
        """Make content_id the current art. show=True also puts it on screen right away; some
        Frames keep displaying the previous picture in Art Mode until then."""
        await self.tv.select_image(content_id, show=show)

    async def delete(self, content_ids: list[str]) -> None:
        if content_ids:
            await self.tv.delete_list(content_ids)

    async def my_photos(self) -> list[str]:
        items = await self.tv.available(MY_PHOTOS)
        return [item["content_id"] for item in items if item.get("content_id", "").startswith("MY_")]

    async def current(self) -> str | None:
        data = await self.tv.get_current()
        return data.get("content_id")

    async def screen(self) -> dict:
        """The TV's own Art Mode settings. What this model does not report is left out."""
        failures: list[Exception] = []

        async def ask(request):
            try:
                return await request()
            except Exception as e:  # noqa: BLE001 - older TVs do not know every request
                log.debug("TV setting not read: %s", e)
                failures.append(e)
                return None

        out = _screen_settings(await ask(self.tv.get_artmode_settings))
        slideshow = await ask(self.tv.get_slideshow_status)
        if isinstance(slideshow, dict) and "value" in slideshow:
            out["slideshow"] = str(slideshow["value"]).lower() != "off"
        if not out:
            raise failures[0] if failures else FrameError("the TV reported no settings")
        # Asked last: a failed read answers "art" too, so it says nothing about the TV by itself.
        mode = await ask(self.tv.get_art_picture_mode)
        if mode is not None:
            out["picture_mode"] = "photo" if str(mode) == "1" else "art"
        return out

    async def set_screen(self, name: str, value) -> None:
        """Change one TV setting, of those ``check_screen_value`` allows."""
        check_screen_value(name, value)  # here too: the name picks the request that is sent
        if name == "slideshow":
            await self.tv.set_slideshow_status(0)
        elif name == "picture_mode":
            await self.tv.set_art_picture_mode(SamsungTVAsyncArt.ART_PICTURE_MODE_ART)
        elif name == "light_sensor":
            await self.tv.set_brightness_sensor_setting(value)
        else:
            await getattr(self.tv, f"set_{name}")(value)


SCREEN_NUMBERS = ("brightness", "color_temperature", "motion_sensitivity")


def check_screen_value(name: str, value) -> None:
    """Raises ValueError unless this is a change to the TV that the app offers."""
    if name in SCREEN_NUMBERS:
        ok = type(value) is int and -100 <= value <= 100  # the TV refuses what is out of its range
    elif name == "motion_timer":
        ok = isinstance(value, str) and (value == "off" or (value.isdecimal() and len(value) <= 4))
    elif name == "light_sensor":
        ok = isinstance(value, bool)
    elif name == "slideshow":
        ok = value is False  # only off: the app's own rotation changes the paintings
    elif name == "picture_mode":
        ok = value == "art"
    else:
        raise ValueError("unknown TV setting")
    if not ok:
        raise ValueError(f"not a valid value for {name}")


def _screen_settings(items) -> dict:
    """``get_artmode_settings`` items in the shape the web page uses."""
    out: dict = {}
    for item in items if isinstance(items, list) else []:
        try:
            name, value = item["item"], item["value"]
            if name in SCREEN_NUMBERS:
                out[name] = {"value": int(value), "min": int(item["min"]), "max": int(item["max"])}
            elif name == "motion_timer":
                options = item["valid_values"]
                if isinstance(options, str):
                    options = json.loads(options)
                out[name] = {"value": str(value), "options": [str(o) for o in options]}
            elif name == "brightness_sensor_setting":
                out["light_sensor"] = str(value).lower() == "on"
        except (KeyError, TypeError, ValueError):
            log.debug("Unexpected TV setting: %r", item)
    return out


def paired(settings: Settings) -> bool:
    """Whether a token is saved. An empty file, as a full disk can leave, is none."""
    try:
        return settings.token_file.stat().st_size > 0
    except OSError:
        return False


@asynccontextmanager
async def connect(settings: Settings):
    frame = Frame(settings)
    if settings.frame_port == SECURE_PORT and not paired(settings):
        raise FrameNotPaired(NOT_PAIRED)  # only "Start pairing" may put that question on the TV
    try:
        try:
            await frame.open()
        except UnauthorizedError as e:
            raise FrameError(REFUSED) from e
        except (OSError, TimeoutError, ConnectionFailure) as e:
            if (why := _not_let_in(e)) and await frame.is_on():
                # Only what the library's two messages say, never the TV's reply, which can hold a token.
                log.warning("The TV is on but did not let the app in (%s)", type(e).__name__)
                raise FrameNotAllowed(why) from e
            raise FrameUnreachable(f"{settings.frame_host} not reachable ({e})") from e
        yield frame
    finally:
        await frame.close()


async def pair(settings: Settings, force: bool = False) -> bool:
    """Request a token; the user has to press Allow on the TV."""
    settings.token_file.parent.mkdir(parents=True, exist_ok=True)
    tv = await asyncio.to_thread(
        SamsungTVAsyncArt,
        host=settings.frame_host,
        port=settings.frame_port,
        token_file=str(settings.token_file),
        name="FrameArtDash",
    )
    try:
        token = await tv.pair(force=force)
    finally:
        await tv.close()
    return bool(token)

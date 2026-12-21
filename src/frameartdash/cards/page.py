"""Assemble the card page: Home Assistant data, background and layout."""

from __future__ import annotations

import asyncio
import base64
import mimetypes
from datetime import datetime
from pathlib import Path

from frameartdash.backgrounds import Backgrounds
from frameartdash.cards.data import CardData, collect, ha_trouble
from frameartdash.cards.html import build_page
from frameartdash.cards.i18n import Locale
from frameartdash.cards.store import normalize_card
from frameartdash.config import Settings
from frameartdash.ha import HAClient, HAError, HATrouble, resolve

# Where the warning goes when the layout has no card for it: small, bottom right.
DEFAULT_WARNING = {"type": "ha_warning", "id": "ha-warning", "x": 74, "y": 89, "w": 24, "h": 8}


def background_css(settings: Settings, inline: bool) -> str:
    image = settings.current_bg_image()
    if settings.style == "image" and image:
        path = Path(image)
        library = Backgrounds(settings.backgrounds_dir)
        if not inline and path.parent == settings.backgrounds_dir:
            # The framing is in the address so the editor loads the new picture when it changes.
            info = library.info(path.name)
            return f"url('/api/backgrounds/{path.name}?zoom={info['zoom']}&crop={info['crop']}')"
        try:
            path = library.screen_file(path, settings.output_size)
            data = path.read_bytes()
        except OSError:
            pass
        else:
            mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
            return f"url('data:{mime};base64,{base64.b64encode(data).decode()}')"
    top, bottom = settings.bg_gradient
    return f"linear-gradient(170deg, {top}, {bottom})"


async def build(
    settings: Settings, layout: dict, inline: bool, edit: bool = False, client=HAClient, check: bool = False
) -> tuple[str, str | None]:
    """Returns (html, time zone). With ``check``, raises HATrouble if Home Assistant cannot be
    trusted to fill the cards."""
    tz, lang = await resolve(settings)
    ha_state = None
    if check and not layout["cards"]:  # the painting alone needs nothing from Home Assistant
        data = CardData(now=datetime.now().astimezone(), locale=Locale(lang))
    else:
        try:
            async with client(settings.ha_url, settings.ha_token) as ha:
                if check:
                    ha_state = (await ha.config()).get("state")
                data = await collect(ha, layout, tz, lang)
        except (HAError, TimeoutError) as e:
            if not check:
                raise
            raise HATrouble(str(e) or "Home Assistant did not answer in time") from e
    background = await asyncio.to_thread(background_css, settings, inline)  # may frame a painting
    page = build_page(layout, data, background, inline, edit), tz
    if check and (found := ha_trouble(ha_state, layout, data)):
        kind, reason = found
        raise HATrouble(reason, page, kind)
    return page


async def build_warning(settings: Settings, layout: dict, inline: bool) -> tuple[str, str | None]:
    """The painting with only the connection warning. Needs nothing from Home Assistant."""
    tz, lang = await resolve(settings, ask_ha=False)  # it is drawn because Home Assistant is not answering
    data = CardData(now=datetime.now().astimezone(), locale=Locale(lang), ha_down=True)
    cards = [c for c in layout["cards"] if c["type"] == "ha_warning"] or [normalize_card(DEFAULT_WARNING)]
    cards = [{**c, "options": {**c["options"], "show_if_entity": ""}} for c in cards]
    alone = {**layout, "cards": cards, "style": {**layout["style"], "dim": 0}}
    background = await asyncio.to_thread(background_css, settings, inline)
    return build_page(alone, data, background, inline), tz

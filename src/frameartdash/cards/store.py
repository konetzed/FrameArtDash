"""The card layout, persisted in ``/data/cards.json``."""

from __future__ import annotations

import json
import logging
import math
import re
import secrets
from pathlib import Path

from frameartdash.cards.schema import COMMON, STYLE, TYPES, defaults, style_defaults
from frameartdash.files import atomic_write

log = logging.getLogger(__name__)


class LayoutError(ValueError):
    pass


# Colors end up inside CSS, where anything else (url(...), extra rules) has no business.
_COLOR = re.compile(r"#[0-9a-fA-F]{3,8}|var\(--accent\)|[a-zA-Z]{1,30}|")


# Entity ids become part of Home Assistant request paths, so nothing else may pass as one.
_ENTITY = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
MAX_CARDS = 100
MAX_ITEMS = 100  # entries in an entity list
MAX_TEXT = 10_000
MAX_NUMBER = 1e12
# Numbers that decide how much work a card is.
NUMBER_LIMITS = {
    "decimals": (0, 6),
    "hours": (0, 24 * 7),
    "days": (0, 366),
    "forecast_days": (0, 31),
    "max_events": (0, 200),
    "max_items": (0, 200),
}


def _clamp(value, lo: float, hi: float, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return round(min(max(number, lo), hi), 2) if math.isfinite(number) else default


def _reject(strict: bool, message: str, fallback):
    """A save says what is wrong; a stored layout is repaired so one bad value cannot empty it."""
    if strict:
        raise LayoutError(message)
    return fallback


def _entity(opt, value, strict: bool) -> str:
    text = str(value).strip()
    if not text or _ENTITY.fullmatch(text):
        return text
    return _reject(strict, f"{opt.label}: {text[:60]!r} is not an entity id", "")


def _coerce(opt, value, strict: bool = True):
    if opt.kind == "bool":
        return value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
    if opt.kind == "number":
        if value in ("", None):
            return ""
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            number = math.nan
        if not math.isfinite(number):
            return _reject(strict, f"{opt.label}: expected a number, got {str(value)[:40]!r}", opt.default)
        lo, hi = NUMBER_LIMITS.get(opt.key, (-MAX_NUMBER, MAX_NUMBER))
        number = min(max(number, lo), hi)
        return int(number) if number == int(number) else number
    if opt.kind == "entities":
        if isinstance(value, str):
            value = [v.strip() for v in value.replace("\n", ",").split(",")]
        items = [item for v in value or [] if (item := _entity(opt, v, strict))]
        if len(items) > MAX_ITEMS:
            return _reject(strict, f"{opt.label}: at most {MAX_ITEMS} entities", items[:MAX_ITEMS])
        return items
    if opt.kind == "entity":
        return "" if value is None else _entity(opt, value, strict)
    if opt.kind == "select" and opt.options and str(value) not in opt.options:
        return opt.default
    if opt.kind == "color":
        text = "" if value is None else str(value).strip()
        return text if _COLOR.fullmatch(text) else opt.default
    text = "" if value is None else str(value)
    if len(text) > MAX_TEXT:
        return _reject(strict, f"{opt.label}: at most {MAX_TEXT} characters", text[:MAX_TEXT])
    return text


def normalize_card(raw: dict, strict: bool = True) -> dict:
    card_type = raw.get("type")
    if card_type not in TYPES:
        raise LayoutError(f"Unknown card type {card_type!r}")
    t = TYPES[card_type]
    options = defaults(card_type)
    given = raw.get("options") or {}
    for opt in (*t.options, *COMMON):
        # Defaults are coerced too, so an unset option looks the same before and after a save.
        value = given[opt.key] if opt.key in given else options[opt.key]
        options[opt.key] = _coerce(opt, value, strict)
    w = _clamp(raw.get("w"), 2, 100, t.size[0])
    h = _clamp(raw.get("h"), 2, 100, t.size[1])
    return {
        "id": str(raw.get("id") or secrets.token_hex(4))[:16],
        "type": card_type,
        "x": _clamp(raw.get("x"), 0, 100 - w, (100 - w) / 2),
        "y": _clamp(raw.get("y"), 0, 100 - h, (100 - h) / 2),
        "w": w,
        "h": h,
        "options": options,
    }


def normalize(raw: dict, strict: bool = True) -> dict:
    style = style_defaults()
    for opt in STYLE:
        if opt.key in (raw.get("style") or {}):
            style[opt.key] = _coerce(opt, raw["style"][opt.key], strict)
    given = list(raw.get("cards") or [])
    if len(given) > MAX_CARDS:
        given = _reject(strict, f"At most {MAX_CARDS} cards", given[:MAX_CARDS])
    cards = [normalize_card(c, strict) for c in given]
    if len({c["id"] for c in cards}) != len(cards):
        raise LayoutError("Card ids must be unique")
    return {"version": 1, "style": style, "cards": cards}


class LayoutStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text())
            if not isinstance(raw, dict):
                raise LayoutError("expected a JSON object")
            return normalize(raw, strict=False)
        except FileNotFoundError:
            return normalize({})
        except (ValueError, TypeError, AttributeError, KeyError) as e:  # LayoutError is a ValueError
            log.warning("Ignoring unreadable %s, the layout is empty: %s", self.path, e)
            return normalize({})

    def save(self, raw: dict) -> dict:
        layout = normalize(raw)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(layout, indent=2, ensure_ascii=False))
        return layout

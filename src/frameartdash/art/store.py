"""What the art browser remembers: which sources are on, the ones the user added, and the daily fetch.

One file, ``art_sources.json`` in the data folder. It holds no secrets: no source needs a key. Whatever
is read from it is checked again, so a damaged or edited file cannot put a bad address to use.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path

from frameartdash.art.net import valid_host
from frameartdash.art.sources import clean_text, https_only
from frameartdash.files import atomic_write

log = logging.getLogger(__name__)

MAX_CUSTOM = 12
MAX_HOSTS = 12
CUSTOM_ID = re.compile(r"iiif-[0-9a-f]{8}")
DAILY = {
    "enabled": False,
    "folder": "Daily art",
    "query": "",
    "subject": "",
    "sources": [],
    "keep": 30,
    "paintings": True,
}
SEEN_LIMIT = 500


def _custom(raw: object) -> list[dict]:
    found, ids = [], set()
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        ident, url = entry.get("id"), https_only(entry.get("url"))
        hosts = [h for h in (valid_host(h) for h in entry.get("hosts") or [] if isinstance(h, str)) if h]
        if not (isinstance(ident, str) and CUSTOM_ID.fullmatch(ident) and ident not in ids and url and hosts):
            continue
        ids.add(ident)
        found.append(
            {
                "id": ident,
                "name": clean_text(entry.get("name"), 60) or "IIIF source",
                "url": url,
                "hosts": sorted(set(hosts))[:MAX_HOSTS],
                "unknown_ok": entry.get("unknown_ok") is True,
                "added": clean_text(entry.get("added"), 40),
            }
        )
    return found[:MAX_CUSTOM]


def _daily(raw: object) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    keep = raw.get("keep")
    return {
        "enabled": raw.get("enabled") is True,
        "folder": clean_text(raw.get("folder"), 40) or DAILY["folder"],
        "query": clean_text(raw.get("query"), 80),
        "subject": clean_text(raw.get("subject"), 20),
        "sources": [s for s in raw["sources"] if isinstance(s, str) and len(s) < 20][:20]
        if isinstance(raw.get("sources"), list)
        else [],
        "paintings": raw.get("paintings") is not False,
        "keep": keep
        if isinstance(keep, int) and not isinstance(keep, bool) and 1 <= keep <= 365
        else DAILY["keep"],
    }


def _strings(raw: object, limit: int) -> list[str]:
    return [s[:1200] for s in raw if isinstance(s, str)][-limit:] if isinstance(raw, list) else []


def normalize(raw: object) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    enabled = raw.get("enabled")
    return {
        "enabled": {k: v for k, v in enabled.items() if isinstance(v, bool)}
        if isinstance(enabled, dict)
        else {},
        "custom": _custom(raw.get("custom")),
        "daily": _daily(raw.get("daily")),
        "daily_seen": _strings(raw.get("daily_seen"), SEEN_LIMIT),
        "daily_files": _strings(raw.get("daily_files"), 400),
        "daily_last": clean_text(raw.get("daily_last"), 10),
    }


class ArtConfig:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> dict:
        try:
            return normalize(json.loads(self.path.read_text()))
        except FileNotFoundError:
            return normalize({})
        except (OSError, ValueError) as e:
            log.warning("Ignoring unreadable %s: %s", self.path, e)
            return normalize({})

    def change(self, edit) -> dict:
        """Apply ``edit`` to the stored values and save them. ``edit`` may raise to refuse."""
        with self._lock:
            data = self.load()
            edit(data)
            data = normalize(data)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(self.path, json.dumps(data, indent=2, ensure_ascii=False))
            return data

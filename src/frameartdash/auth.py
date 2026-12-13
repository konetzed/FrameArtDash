"""Web UI login (signed session cookie) and API key for automations."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from collections import deque
from pathlib import Path

from frameartdash.files import atomic_write

log = logging.getLogger(__name__)

COOKIE = "fad_session"
SESSION_DAYS = 30


def _bytes(text: str) -> bytes:
    """Header text may hold undecodable bytes; comparing or hashing it must not raise."""
    return text.encode("utf-8", "surrogateescape")


class LoginThrottle:
    """Failed sign-ins in the last few minutes, per address and altogether."""

    WINDOW = 300
    PER_ADDRESS = 10
    OVERALL = 100

    def __init__(self, clock=time.monotonic) -> None:
        self.clock = clock
        self._failures: deque[tuple[float, str]] = deque()

    def blocked(self, address: str) -> bool:
        cutoff = self.clock() - self.WINDOW
        while self._failures and self._failures[0][0] <= cutoff:
            self._failures.popleft()
        if len(self._failures) >= self.OVERALL:
            return True
        return sum(a == address for _, a in self._failures) >= self.PER_ADDRESS

    def failed(self, address: str) -> None:
        self._failures.append((self.clock(), address))

    def succeeded(self, address: str) -> None:
        self._failures = deque(f for f in self._failures if f[1] != address)


def _read_or_create(path: Path, factory) -> str:
    try:
        value = path.read_text().strip()
        if value:
            return value
    except FileNotFoundError:
        pass
    value = factory()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, value + "\n", mode=0o600)
    return value


class Auth:
    def __init__(self, data_dir: Path, password: str | None) -> None:
        self.data_dir = data_dir
        if password:
            self.password = password
        else:
            self.password = _read_or_create(
                data_dir / "admin-password.txt", lambda: secrets.token_urlsafe(12)
            )
            # Never log the value: the log is also shown in the web UI and kept by Docker.
            log.warning(
                "ADMIN_PASSWORD is not set. A web UI password was generated, read it from %s",
                data_dir / "admin-password.txt",
            )
        self._secret = _read_or_create(data_dir / ".session-secret", lambda: secrets.token_hex(32)).encode()
        self._api_key_file = data_dir / "api-key.txt"
        self.api_key = _read_or_create(self._api_key_file, lambda: secrets.token_urlsafe(24))

    @property
    def api_key_hint(self) -> str:
        """What the status page may show: enough to tell keys apart, not enough to use one."""
        return "•" * 8 + self.api_key[-4:]

    def check_password(self, password: str) -> bool:
        return hmac.compare_digest(_bytes(password), _bytes(self.password))

    def check_api_key(self, key: str | None) -> bool:
        return bool(key) and hmac.compare_digest(_bytes(key), _bytes(self.api_key))

    def rotate_api_key(self) -> str:
        self.api_key = secrets.token_urlsafe(24)
        atomic_write(self._api_key_file, self.api_key + "\n", mode=0o600)
        return self.api_key

    def _sign(self, payload: str) -> str:
        # The password is part of the key so changing ADMIN_PASSWORD logs everyone out.
        key = self._secret + self.password.encode()
        return hmac.new(key, _bytes(payload), hashlib.sha256).hexdigest()

    def new_session(self) -> str:
        expires = str(int(time.time()) + SESSION_DAYS * 86400)
        return f"{expires}.{self._sign(expires)}"

    def check_session(self, value: str | None) -> bool:
        if not value or "." not in value:
            return False
        expires, sig = value.split(".", 1)
        if not hmac.compare_digest(_bytes(sig), _bytes(self._sign(expires))):
            return False
        try:
            return int(expires) > time.time()
        except ValueError:
            return False

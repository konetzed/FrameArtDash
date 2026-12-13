"""Writing files so that a reader, or a crash, never leaves half of one."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def atomic_write(path: Path, data: str | bytes, mode: int | None = None) -> None:
    """Replace ``path`` with ``data``.

    Give ``mode`` for a private file; without it the file follows the umask like any other.
    """
    if isinstance(data, str):
        data = data.encode()
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    # Private from the first moment if a mode is given; otherwise the umask decides.
    handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

"""Bounded, fingerprint-checked reads shared by chat history and review restoration."""

import hashlib
import os
from pathlib import Path
import stat

#: Where copied attachments live. Mirrors the original path from
#: ``chat_panel.py`` — keeping it identical means any on-disk files
#: from previous app versions are still found.
ATTACH_DIR = Path.home() / ".local" / "share" / "polyglot-ai" / "attachments"


MAX_IMAGE_BYTES = 10 * 1024 * 1024


def image_bytes(record, directory=None, *, limit=MAX_IMAGE_BYTES):
    """Read only an ordinary file directly in the application attachment directory."""
    directory = ATTACH_DIR if directory is None else directory
    path = Path(record["path"])
    try:
        if (
            not path.is_absolute()
            or path.parent != directory
            or directory.is_symlink()
            or path.is_symlink()
            or not path.is_file()
            or path.resolve(strict=True).parent != directory.resolve(strict=True)
        ):
            return None
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        with os.fdopen(os.open(path, flags), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
                return None
            raw = handle.read(limit + 1)
        if len(raw) != info.st_size or record.get("size", 0) not in (0, len(raw)):
            return None
        if "sha256" in record and hashlib.sha256(raw).hexdigest() != record["sha256"]:
            return None
        return raw
    except (OSError, RuntimeError, ValueError):
        return None

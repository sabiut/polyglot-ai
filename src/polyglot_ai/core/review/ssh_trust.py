"""Session-only approval of explicit OpenSSH configuration files."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

# Values contain digests only. Trust never travels with Git or a conversation.
_approved: dict[str, str] = {}


@dataclass(frozen=True)
class Request:
    checkout: str
    files: tuple[str, ...]
    digest: str


def approve(request: Request) -> None:
    """Approve exactly the snapshot displayed by the local confirmation dialog."""
    _approved[request.checkout] = request.digest


def trusted(request: Request) -> bool:
    return _approved.get(request.checkout) == request.digest


def absolute(path: str) -> bool:
    if os.name == "nt":
        return bool(re.match(r"^[A-Za-z]:/", path))
    return path.startswith("/")


@dataclass
class Snapshot:
    request: Request
    # Each Include is a reference to another pinned file, never a live path.
    contents: list[list[bytes | int]]

    @contextmanager
    def materialize(self):
        """Keep Include boundaries and give ssh only the bytes the user approved."""
        with tempfile.TemporaryDirectory(prefix="polyglot-ssh-") as folder:
            paths = [Path(folder, str(i)) for i in range(len(self.contents))]
            if any(c in paths[0].as_posix() for c in '"\\\n\r%$*?[]'):
                raise ValueError("Unsupported temporary directory")
            for path, lines in zip(paths, self.contents):
                with path.open("wb") as out:
                    for line in lines:
                        if isinstance(line, int):
                            line = f'Include "{paths[line].as_posix()}"\n'.encode()
                        out.write(line)
            yield paths[0].as_posix()


def snapshot(checkout: str, config: str) -> Snapshot:
    """Read a bounded tree of literal absolute Includes without invoking OpenSSH."""
    contents: list[list[bytes | int]] = []
    identities = []
    remaining = 1024 * 1024

    def read(name: str, depth: int) -> int:
        nonlocal remaining
        if depth > 12 or len(contents) >= 64 or not absolute(name):
            raise ValueError("Unsupported SSH include")
        path = Path(name)
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("Expected a regular SSH config file")
        with path.open("rb") as stream:
            data = stream.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0 or b"\0" in data:
            raise ValueError("Invalid SSH config")
        index = len(contents)
        lines = []
        contents.append(lines)
        identities.append((name, str(path.resolve(strict=True)), hashlib.sha256(data).hexdigest()))
        for line in data.split(b"\n"):
            text = line.strip()
            if text and not text.startswith(b"#"):
                key = re.match(rb"([a-zA-Z0-9]+)(?:[ \t=]|$)", text)
                if not key or b"\r" in text:
                    raise ValueError("Ambiguous SSH directive")
                if key[1].lower() == b"include":
                    # No shell expansion, globs, relative paths or ambiguous quoting.
                    match = re.fullmatch(
                        rb'(?i:include)(?:[ \t]*=[ \t]*|[ \t]+)(?:"([^"]+)"|([^ \t"]+))(?:[ \t]+#.*)?',
                        text,
                    )
                    if not match:
                        raise ValueError("Unsupported SSH include")
                    child = os.fsdecode(match[1] or match[2])
                    if any(c in child for c in "\\*?[]$%{}'"):
                        raise ValueError("Dynamic SSH include")
                    lines.append(read(child, depth + 1))
                    continue
            lines.append(line + b"\n")
        return index

    read(config, 0)
    digest = hashlib.sha256(json.dumps(identities).encode()).hexdigest()
    return Snapshot(Request(checkout, tuple(item[0] for item in identities), digest), contents)

#!/usr/bin/env python3
"""Delete old versions from the Cloudsmith package repository.

Every release pushes the same .deb to four distributions and the same
.rpm to three, about 2 GB in all, and Cloudsmith's free open-source
hosting allows 50 GB. Nothing was ever removed, so after some sixty
releases the repository filled up and Cloudsmith began refusing uploads.

This keeps the newest ``--keep`` releases of each package and deletes
the rest. Older releases stay downloadable from the GitHub release
page; they are only dropped from ``apt`` / ``dnf``.

    cloudsmith_prune.py OWNER/REPO --keep 5 --incoming v0.18.32

``--incoming`` is the release about to be pushed. It counts as one of
the kept releases, so running this *before* the push frees its space
and leaves exactly ``--keep`` releases afterwards. ``--dry-run`` lists
what would go without deleting anything.

Standard library only: the release job runs it straight after
``setup-python``. The API key is read from ``CLOUDSMITH_API_KEY``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable

API = "https://api.cloudsmith.io/v1"
_PAGE_SIZE = 250
_RETRIES = 5


def release_of(version: str) -> str:
    """The app release a package version belongs to.

    ``0.18.31`` (.deb) and ``0.18.31-1.fc45`` (.rpm) are the same
    release; a ``v`` from a git tag is dropped too.
    """
    version = version.strip()
    if version[:1] in ("v", "V"):
        version = version[1:]
    return version.split("-", 1)[0]


def sort_key(release: str) -> tuple:
    """Order releases numerically: 0.18.9 < 0.18.10 < 0.19.0.

    A pre-release such as ``0.19.0rc1`` sorts just below ``0.19.0``.
    """
    numbers: list[int] = []
    suffix = ""
    for part in release.split("."):
        match = re.match(r"(\d+)(.*)", part)
        if not match:
            suffix += part
            continue
        numbers.append(int(match.group(1)))
        suffix += match.group(2)
    return (tuple(numbers), 0 if suffix else 1, suffix)


def plan(
    packages: list[dict], keep: int, incoming: str | None = None
) -> tuple[dict[str, list[str]], list[dict]]:
    """Decide what stays and what goes.

    Returns ``(kept, doomed)``: the releases kept per package name,
    newest first, and the package records to delete. Each package name
    is pruned on its own, so a second package in the repository is not
    wiped out by the first one's newer version numbers.
    """
    if keep < 1:
        raise ValueError("--keep must be at least 1")
    incoming_release = release_of(incoming) if incoming else None

    by_name: dict[str, list[dict]] = {}
    for package in packages:
        by_name.setdefault(package["name"], []).append(package)

    kept: dict[str, list[str]] = {}
    doomed: list[dict] = []
    for name, group in by_name.items():
        releases = {release_of(p["version"]) for p in group}
        if incoming_release:
            releases.add(incoming_release)
        newest = sorted(releases, key=sort_key, reverse=True)[:keep]
        # A release being (re)published is never pruned, even when it
        # is older than the newest ``keep``: someone asked for it.
        if incoming_release and incoming_release not in newest:
            newest.append(incoming_release)
        kept[name] = newest
        doomed.extend(p for p in group if release_of(p["version"]) not in newest)
    return kept, doomed


def _request(method: str, url: str, api_key: str | None) -> tuple[int, bytes, dict]:
    """One HTTP call. Returns (status, body, headers); never raises on 4xx/5xx."""
    headers = {"Accept": "application/json", "User-Agent": "polyglot-ai-release"}
    if api_key:
        headers["X-Api-Key"] = api_key
    request = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


Requester = Callable[[str, str, "str | None"], "tuple[int, bytes, dict]"]


def _call(method: str, url: str, api_key: str | None, request: Requester) -> tuple[int, bytes]:
    """``request`` with patience for rate limits and passing server errors."""
    status, body = 0, b""
    for attempt in range(_RETRIES):
        status, body, headers = request(method, url, api_key)
        if status != 429 and status < 500:
            break
        wait = headers.get("Retry-After") or headers.get("retry-after") or ""
        time.sleep(min(float(wait) if wait.isdigit() else 2.0 * (attempt + 1), 60.0))
    return status, body


def _detail(body: bytes) -> str:
    try:
        return str(json.loads(body).get("detail", "")) or body.decode(errors="replace")[:200]
    except (ValueError, AttributeError):
        return body.decode(errors="replace")[:200]


def list_packages(repo: str, api_key: str | None, request: Requester = _request) -> list[dict]:
    """Every package in ``OWNER/REPO``."""
    packages: list[dict] = []
    page = 1
    while True:
        url = f"{API}/packages/{repo}/?page_size={_PAGE_SIZE}&page={page}"
        status, body = _call("GET", url, api_key, request)
        if status == 404 and page > 1:
            break  # one past the last page
        if status != 200:
            raise RuntimeError(f"listing {repo} failed: HTTP {status} {_detail(body)}")
        batch = json.loads(body)
        packages.extend(batch)
        if len(batch) < _PAGE_SIZE:
            break
        page += 1
    return packages


def delete_packages(
    repo: str, doomed: list[dict], api_key: str | None, request: Requester = _request
) -> list[str]:
    """Delete each package; returns one message per failure.

    Stops at the first "not allowed" answer: if the key may not delete
    one package it may not delete the next two hundred either.
    """
    failures: list[str] = []
    for package in doomed:
        url = f"{API}/packages/{repo}/{package['slug_perm']}/"
        status, body = _call("DELETE", url, api_key, request)
        label = f"{package.get('filename') or package['name']} ({_where(package)})"
        if status in (200, 202, 204, 404):  # 404: already gone
            print(f"  deleted {label}")
            continue
        failures.append(f"{label}: HTTP {status} {_detail(body)}")
        if status in (401, 403):
            failures.append("stopped: this API key is not allowed to delete packages")
            break
    return failures


def _where(package: dict) -> str:
    distro = (package.get("distro") or {}).get("slug") or "?"
    release = (package.get("distro_version") or {}).get("slug") or "?"
    return f"{distro}/{release}"


def _gigabytes(packages: list[dict]) -> float:
    return sum(p.get("size") or 0 for p in packages) / 1e9


def main(argv: list[str] | None = None, request: Requester = _request) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("repo", help="Cloudsmith repository as OWNER/REPO")
    parser.add_argument("--keep", type=int, default=5, help="releases to keep (default 5)")
    parser.add_argument("--incoming", help="release about to be published, e.g. v0.18.32")
    parser.add_argument("--dry-run", action="store_true", help="list, don't delete")
    args = parser.parse_args(argv)
    api_key = os.environ.get("CLOUDSMITH_API_KEY") or None

    try:
        packages = list_packages(args.repo, api_key, request)
        kept, doomed = plan(packages, args.keep, args.incoming)
    except (RuntimeError, ValueError) as exc:
        print(f"::error::{exc}")
        return 1

    print(f"{args.repo}: {len(packages)} packages, {_gigabytes(packages):.1f} GB")
    for name, releases in kept.items():
        print(f"  keeping {name}: {', '.join(releases)}")
    if not doomed:
        print("Nothing to prune.")
        return 0

    gone = sorted({release_of(p["version"]) for p in doomed}, key=sort_key)
    verb = "Would delete" if args.dry_run else "Deleting"
    print(
        f"{verb} {len(doomed)} packages ({_gigabytes(doomed):.1f} GB) "
        f"from {len(gone)} releases: {gone[0]} … {gone[-1]}"
    )
    if args.dry_run:
        return 0
    if not api_key:
        print("::error::CLOUDSMITH_API_KEY is not set; nothing deleted")
        return 1

    failures = delete_packages(args.repo, doomed, api_key, request)
    for failure in failures:
        print(f"::warning::{failure}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

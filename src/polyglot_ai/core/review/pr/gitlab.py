"""Read GitLab merge requests through glab. Use immutable diff refs for snapshots."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

from ..loop_ship import _env
from .github import GitHubError, _text
from .models import PullRequest

_LINK = re.compile(
    r"https://([A-Za-z0-9.-]+)/((?:[\w.-]+/)+)([\w.-]+)/-/merge_requests/([1-9]\d{0,8})(?:[/?#]\S*)?",
    re.ASCII,
)


def parse_link(url: str):
    match = _LINK.fullmatch(url)
    if not match or any(p in (".", "..") for p in url.split("/")):
        return None
    return match[1].lower(), match[2].rstrip("/"), match[3], int(match[4])


def environment(env):
    # Use the CLI's host-specific login, never forward an ambient CI token.
    return {
        k: v
        for k, v in env.items()
        if k
        not in {
            "GITLAB_TOKEN",
            "GITLAB_ACCESS_TOKEN",
            "OAUTH_TOKEN",
            "CI_JOB_TOKEN",
            "GITLAB_HOST",
            "GITLAB_API_HOST",
        }
    } | {"GLAB_PROMPT_DISABLED": "1"}


def merge_token(host):
    """Use only a host-specific credential, never a project setting."""
    try:
        result = subprocess.run(
            ["glab", "config", "get", "token", "--host", host],
            cwd=Path.home(),
            env=environment(_env()),
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
        )
        token = result.stdout.decode().strip()
        if result.returncode == 0 and token and not any(c.isspace() for c in token):
            return token
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    raise GitHubError("Cannot confirm GitLab login. Merge on GitLab instead.")


def _api(host, path, cwd=None, *, token="", put=None, post=None):
    body = post if post is not None else put
    cli = shutil.which("glab")
    if not cli:
        raise GitHubError(
            "GitLab reviews need the GitLab CLI. Install glab and run glab auth login."
        )
    try:
        result = subprocess.run(
            [
                cli,
                "api",
                "--hostname",
                host,
                *(
                    [
                        "--method",
                        "POST" if post is not None else "PUT",
                        # Not every glab version labels a raw body itself.
                        "--header",
                        "Content-Type: application/json",
                        "--input",
                        "-",
                    ]
                    if body is not None
                    else []
                ),
                path,
            ],
            cwd=cwd or Path.home(),
            env=environment(_env()) | ({"GITLAB_TOKEN": token} if token else {}),
            capture_output=True,
            **(
                {"input": json.dumps(body).encode()}
                if body is not None
                else {"stdin": subprocess.DEVNULL}
            ),
            timeout=60,
        )
        if result.returncode:
            raise GitHubError(
                "GitLab could not read this merge request. Check glab auth status and project access."
            )
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise GitHubError("GitLab could not be reached or returned unreadable data.") from error


def _location(what, project):
    if link := parse_link(what):
        return link
    if not project or not re.fullmatch(r"![1-9]\d{0,8}", what):
        raise GitHubError("Use a GitLab merge request link or !number in a GitLab project.")
    remote = _api_for_project(project)
    return (*remote, int(what[1:]))


def _api_for_project(project):
    from ..loop_ship import read_facts, repository

    url = repository(read_facts(project).remote_url)
    link = parse_link(f"https://{url}/-/merge_requests/1")
    if not link:
        raise GitHubError("Open a GitLab project with a remote or paste the merge request URL.")
    return link[:3]


def project_path(owner, repo):
    return "projects/" + quote(f"{owner}/{repo}", safe="")


def _path(owner, repo):
    return project_path(owner, repo) + "/merge_requests"


def _checks(data):
    pipeline = data.get("head_pipeline") or data.get("pipeline") or {}
    if not pipeline:
        return [{"name": "GitLab pipeline", "result": "unavailable"}]
    status = pipeline.get("status")
    result = {
        "success": "passed",
        "failed": "failed",
        "canceled": "failed",
        "skipped": "skipped",
        "running": "running",
        "pending": "running",
        "created": "running",
        "preparing": "running",
        "waiting_for_resource": "running",
        "scheduled": "running",
    }.get(status, "unavailable")
    if not data.get("sha") or not pipeline.get("sha"):
        result = "unavailable"
    elif pipeline["sha"] != data["sha"]:
        result = "outdated"
    return [{"name": "GitLab pipeline", "result": result}]


def _same(one, other):
    """GitLab ignores case in a project's address, and answers with its own spelling."""
    return [str(part).casefold() for part in one] == [str(part).casefold() for part in other]


def _read(host, owner, repo, number):
    path = f"{_path(owner, repo)}/{number}"
    data = _api(host, path)
    refs = data.get("diff_refs") or {}
    link = parse_link(data.get("web_url") or "")
    if (
        not link
        or not _same(link, (host, owner, repo, number))
        or not refs.get("head_sha")
        or not refs.get("base_sha")
        or data.get("sha") != refs["head_sha"]
    ):
        raise GitHubError(
            "GitLab is still preparing this revision, or the merge request moved. Try again."
        )
    pr = PullRequest(*link, data["web_url"], provider="gitlab")
    pr.title, pr.body = _text(data.get("title")), _text(data.get("description"))
    pr.author = (data.get("author") or {}).get("username", "")
    pr.head, pr.merge_base = refs["head_sha"], refs["base_sha"]
    pr.base, pr.branch = data["target_branch"], data["source_branch"]
    pr.draft = bool(data.get("draft"))
    pr.state = "open" if data.get("state") == "opened" else str(data.get("state"))
    pr.fork = not data.get("source_project_id") or data.get("source_project_id") != data.get(
        "target_project_id"
    )
    count = str(data.get("changes_count") or "").rstrip("+")
    pr.files = int(count) if count.isdecimal() else 0
    pr.checks = _checks(data)
    return pr


def describe(what, project):
    pr = _read(*_location(what, project))
    notes = _api(pr.host, f"{_path(pr.owner, pr.repo)}/{pr.number}/notes?per_page=100&sort=desc")
    comments = [n for n in notes if not n.get("system")]
    for note in reversed(comments[:60]):
        pos = note.get("position") or {}
        pr.discussion.append(
            dict(
                author=(note.get("author") or {}).get("username", ""),
                where=pos.get("new_path") or pos.get("old_path") or "",
                text=_text(note.get("body"))[:800],
            )
        )
    pr.unread = max(0, len(comments) - 60)
    return pr


def freshness(pr):
    try:
        current = _read(*_location(pr.url, None))
        if (current.head, current.merge_base, current.base) != (pr.head, pr.merge_base, pr.base):
            return "stale", "The merge request changed. Review again."
        pr.checks = current.checks
        return (
            "current",
            "" if current.state == pr.state else f"The merge request is now {current.state}.",
        )
    except (GitHubError, ValueError, TypeError, KeyError, AttributeError):
        return "unknown", "Couldn't verify the GitLab revision."


def list_open(project: Path, *, repository=""):
    if repository:
        link = parse_link(f"https://{repository}/-/merge_requests/1")
        if not link:
            raise GitHubError("Cannot identify the destination repository.")
        host, owner, repo = link[:3]
    else:
        host, owner, repo = _api_for_project(project)
    rows = _api(host, _path(owner, repo) + "?state=opened&per_page=30")
    return [
        dict(
            number=row["iid"],
            url=row["web_url"],
            title=_text(row["title"]),
            author=row["author"]["username"],
            draft=bool(row.get("draft")),
            base=row["target_branch"],
            files=row.get("changes_count") or "—",
            checks=(_checks(row) or [{"result": "unknown"}])[0]["result"],
        )
        for row in rows
        if (link := parse_link(row.get("web_url", "")))
        and _same(link, (host, owner, repo, row.get("iid")))
    ]


def branch_request(remote_url, branch, provider="automatic"):
    """Only an exact same-project source can identify an MR from a local branch."""
    from .publication import is_gitlab, repository

    link = parse_link(f"https://{repository(remote_url)}/-/merge_requests/1")

    if not link or not is_gitlab(link[0], provider):
        return None
    host, owner, repo, _ = link
    try:
        rows = _api(
            host, _path(owner, repo) + "?state=opened&source_branch=" + quote(branch, safe="")
        )
        matches = [
            (r["iid"], r["web_url"])
            for r in rows
            if r["source_branch"] == branch
            and r["state"] == "opened"
            and r["source_project_id"]
            and r["source_project_id"] == r["target_project_id"]
            and _same(parse_link(r["web_url"]) or (), (host, owner, repo, r["iid"]))
        ]
    except (GitHubError, KeyError, TypeError):
        return None
    return matches[0] if len(matches) == 1 else None

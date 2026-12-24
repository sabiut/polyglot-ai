"""What GitHub says about a pull request, through the GitHub CLI. Only submit_review writes.

Only this module may call ``gh``. It works with ``gh`` 2.46, which has no
``baseRefOid`` on ``pr view`` and no ``--json`` on ``pr checks``.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

from polyglot_ai.core.review.loop_ship import _env
from polyglot_ai.core.review.pr.models import PullRequest
from polyglot_ai.core.security import redact_secrets_in_content

_TIMEOUT = 60
_FIELDS = (
    "number,url,title,body,author,state,isDraft,isCrossRepository,baseRefName,headRefName,"
    "headRefOid,changedFiles,additions,deletions,comments,reviews,statusCheckRollup"
)
_LINK = re.compile(
    r"https://([A-Za-z0-9.-]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)(?:[/?#]\S*)?"
)
_MAX_COMMENT = 800
_MAX_DISCUSSION = 60


class GitHubError(Exception):
    """GitHub couldn't be asked; the message says why, in words for the user."""


def parse_link(text: str) -> tuple[str, str, str, int] | None:
    """``(host, owner, repo, number)`` of a pull request's link."""
    match = _LINK.fullmatch((text or "").strip())
    return (match[1].lower(), match[2], match[3], int(match[4])) if match else None


def _gh(args: list[str], cwd: Path | None, *, payload: bytes | None = None, token: str = "") -> str:
    gh = shutil.which("gh")
    if not gh:
        raise GitHubError(
            "Reviewing pull requests needs the GitHub CLI. Install `gh` from https://cli.github.com, "
            "then sign in with `gh auth login`."
        )
    env = _env()
    if token:
        # Each gh invocation is independent. Keep verification and submission on
        # the same credential even if the user switches accounts in another window.
        env.pop("GH_DEBUG", None)
        env.update(GH_TOKEN=token, GH_ENTERPRISE_TOKEN=token)
    try:
        result = subprocess.run(
            [gh, *args],
            cwd=cwd or Path.home(),
            capture_output=True,
            stdin=subprocess.DEVNULL if payload is None else None,
            input=payload,
            timeout=_TIMEOUT,
            env=env,
        )
    except subprocess.TimeoutExpired as error:
        raise GitHubError("GitHub didn't answer in time. Try again.") from error
    except OSError as error:
        raise GitHubError(f"The GitHub CLI couldn't be started: {error}") from error
    if result.returncode:
        if payload is not None:
            if re.search(rb"HTTP (400|401|403|404|422)\b", result.stderr):
                raise ReviewRejected(
                    "GitHub refused the review. Check permissions and line locations."
                )
            raise GitHubError("Could not confirm delivery to GitHub.")
        if token or args[:2] == ["auth", "token"]:
            raise GitHubError("Could not verify the GitHub account. Check gh auth status.")
        raise GitHubError(_explain(result.stderr.decode("utf-8", "replace").strip()))
    return result.stdout.decode("utf-8", "replace")


def _explain(message: str) -> str:
    low = message.lower()
    if "gh auth login" in low or "authentication" in low or "http 401" in low:
        return "The GitHub CLI isn't signed in. Run `gh auth login` in a terminal, then try again."
    if "could not resolve to a pullrequest" in low or "no pull requests found" in low:
        return "There is no pull request with that number in this repository."
    if "could not resolve to a repository" in low or "http 404" in low:
        return "GitHub can't find that, or your account has no access to it."
    if "none of the git remotes" in low or "no git remotes" in low or "not a git repository" in low:
        return "This project isn't linked to a GitHub repository. Paste the pull request's link."
    return "GitHub said: " + redact_secrets_in_content(message)[:300]


def _json(args: list[str], cwd: Path | None = None):
    text = _gh(args, cwd)
    try:
        return json.loads(text)
    except ValueError as error:
        raise GitHubError("GitHub's answer couldn't be read.") from error


def _api(pr: PullRequest, path: str):
    return _json(["api", "--hostname", pr.host, f"repos/{pr.owner}/{pr.repo}/{path}"])


def _login(person) -> str:
    return str((person or {}).get("login") or "someone")


def _text(value) -> str:
    return redact_secrets_in_content(str(value or "")).strip()


def _checks(rollup) -> list[dict]:
    """One result per check.

    A rerun replaces the run before it. Two runs of the same name, as when a
    workflow runs for the push and for the pull request, count as the worse.
    """
    runs: dict[str, dict[tuple, tuple[str, str]]] = {}
    priority = ("failed", "running", "passed", "skipped", "cancelled")

    def started(item: dict) -> str:
        at = str(item.get("startedAt") or "")
        return "9999" if at.startswith("0001") else at  # it is still to start

    for index, item in enumerate(rollup or []):
        name = item.get("name") or item.get("context") or "check"
        if item.get("workflowName"):
            name = f"{item['workflowName']} / {name}"
        if "context" in item and "state" in item:
            result = {"SUCCESS": "passed", "PENDING": "running", "EXPECTED": "running"}.get(
                item["state"], "failed"
            )
        elif item.get("status") != "COMPLETED":
            result = "running"
        else:
            result = {
                "SUCCESS": "passed",
                "SKIPPED": "skipped",
                "NEUTRAL": "skipped",
                "CANCELLED": "cancelled",
            }.get(item.get("conclusion") or "", "failed")
        if result == "cancelled" and not item.get("workflowName"):
            # Only a newer run of the same workflow makes a cancelled one moot.
            # Elsewhere, a check of the same name may be another provider's.
            result = "failed"
        # A workflow run can contain several jobs with the same display name.
        # Only replace an identifiable check with a strictly later observation.
        url = str(item.get("detailsUrl") or "")
        job = re.fullmatch(r"https?://[^/]+/[^/]+/[^/]+/actions/runs/\d+/job/\d+/?", url)
        at = started(item)
        group = runs.setdefault(name, {})
        if at and (item.get("id") or job):
            key = ("check", item.get("__typename"), item.get("id"), url)
            if key in group:
                previous_at, previous_result = group[key]
                if at < previous_at or (
                    at == previous_at and priority.index(previous_result) <= priority.index(result)
                ):
                    continue
        else:
            key = ("unknown", index)
        group[key] = (at, result)
    found = []
    for name, results in runs.items():
        kept = [r for _, r in results.values() if r != "cancelled"] or ["failed"]
        worst = next(r for r in priority if r in kept)
        found.append({"name": name, "result": worst})
    return found


def _discussion(data: dict, line_comments: list) -> tuple[list[dict], int]:
    """The latest of what was said, and how much was left out."""
    general = [
        {"author": _login(c.get("author")), "where": "", "text": _text(c.get("body"))}
        for c in [*(data.get("comments") or []), *(data.get("reviews") or [])]
    ]
    on_lines = [
        {
            "author": _login(c.get("user")),
            "where": f"{c.get('path')}:{c.get('line') or c.get('original_line') or ''}".rstrip(":"),
            "text": _text(c.get("body")),
        }
        for c in line_comments
    ]
    general, on_lines = (
        [{**c, "text": c["text"][:_MAX_COMMENT]} for c in group if c["text"]]
        for group in (general, on_lines)
    )
    # Neither kind may crowd out the other.
    half = _MAX_DISCUSSION // 2
    most = max(half, _MAX_DISCUSSION - len(on_lines))
    kept = general[-most:]
    kept += on_lines[-(_MAX_DISCUSSION - len(kept)) :]
    return kept, len(general) + len(on_lines) - len(kept)


def _merge_base(pr: PullRequest, target: str) -> str:
    # per_page: only the merge base is wanted, not the commits and files.
    found = _api(pr, f"compare/{quote(target, safe='/')}...{pr.head}?per_page=1&page=2")
    sha = str((found.get("merge_base_commit") or {}).get("sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise GitHubError("GitHub couldn't say where this pull request branched off.")
    return sha


def _target(raw: dict) -> str:
    # A merged pull request is part of its target branch by now, so the
    # branch would make the difference empty; and a closed one's branch may
    # be gone. GitHub keeps the commit it was last compared with.
    return raw["base"]["ref"] if raw.get("state") == "open" else raw["base"]["sha"]


def describe(what: str, project: Path | None) -> PullRequest:
    """The pull request ``what`` names: a number in the project, or a link."""
    link = parse_link(what)
    if link:
        host, owner, repo, number = link
        where = ["-R", f"{host}/{owner}/{repo}"]
    elif project is None:
        raise GitHubError("Open a project first, or paste the pull request's link.")
    else:
        number, where = int(what.lstrip("#")), []
    data = _json(["pr", "view", str(number), *where, "--json", _FIELDS], project)
    found = parse_link(str(data.get("url") or ""))
    if not found:
        raise GitHubError("GitHub's answer couldn't be read.")
    host, owner, repo, number = found
    pr = PullRequest(host, owner, repo, number, data["url"])
    pr.title, pr.body = _text(data.get("title")), _text(data.get("body"))
    pr.author = _login(data.get("author"))
    pr.state = str(data.get("state") or "open").lower()
    pr.draft, pr.fork = bool(data.get("isDraft")), bool(data.get("isCrossRepository"))
    pr.base, pr.branch = str(data["baseRefName"]), str(data["headRefName"])
    pr.head = str(data["headRefOid"])
    pr.files = int(data.get("changedFiles") or 0)
    pr.additions = int(data.get("additions") or 0)
    pr.deletions = int(data.get("deletions") or 0)
    pr.checks = _checks(data.get("statusCheckRollup"))
    newest = _api(pr, f"pulls/{number}/comments?per_page=100&sort=created&direction=desc")
    pr.discussion, pr.unread = _discussion(data, newest[::-1])
    pr.merge_base = _merge_base(pr, _target(_api(pr, f"pulls/{number}")))
    return pr


def freshness(pr: PullRequest) -> tuple[str, str]:
    """``(current | stale | unknown, what changed)`` since the review began."""
    try:
        raw = _api(pr, f"pulls/{pr.number}")
        head = str(raw["head"]["sha"])
        if head != pr.head:
            return "stale", f"It has new commits: it is now at `{head[:7]}`."
        if raw["base"]["ref"] != pr.base:
            return "stale", f"It now targets `{raw['base']['ref']}` instead of `{pr.base}`."
        # Once merged, its branch-off point says nothing about the changes.
        if raw.get("state") == "open" and _merge_base(pr, raw["base"]["ref"]) != pr.merge_base:
            return "stale", f"It was updated from `{pr.base}`, so its changes are counted anew."
        state = "merged" if raw.get("merged") else str(raw.get("state"))
        # CI can be rerun without changing a single commit. Bind the rollup to
        # the same head and target even if a push lands during the comparison.
        live = _json(
            [
                "pr",
                "view",
                str(pr.number),
                "-R",
                f"{pr.host}/{pr.owner}/{pr.repo}",
                "--json",
                "headRefOid,baseRefName,statusCheckRollup",
            ]
        )
        if live["headRefOid"] != pr.head or live["baseRefName"] != pr.base:
            return "stale", "The head or target changed while refreshing GitHub checks."
        rollup = live["statusCheckRollup"]
        if not isinstance(rollup, list) or not all(isinstance(row, dict) for row in rollup):
            return "unknown", "GitHub check results were unavailable."
        pr.checks = _checks(rollup)
        return "current", "" if state == pr.state else f"It has been {state} since."
    except (GitHubError, KeyError, TypeError) as error:
        why = str(error) if isinstance(error, GitHubError) else "GitHub's answer couldn't be read."
        return "unknown", why


def list_open(project: Path, limit: int = 30, *, repository="") -> list[dict]:
    """The project's open pull requests: number, url, title, author, base, draft, files, checks."""
    rows = _json(
        [
            "pr",
            "list",
            *(["--repo", repository] if repository else []),
            "--state",
            "open",
            "--limit",
            str(limit),
            "--json",
            "number,url,title,author,baseRefName,isDraft,changedFiles,statusCheckRollup",
        ],
        project,
    )
    found = []
    for row in rows:
        results = [c["result"] for c in _checks(row.get("statusCheckRollup"))]
        checks = (
            "failed"
            if "failed" in results
            else "running"
            if "running" in results
            else "passed"
            if "passed" in results
            else "none"
        )
        found.append(
            {
                "number": int(row["number"]),
                "url": str(row.get("url") or ""),
                "title": _text(row.get("title")),
                "author": _login(row.get("author")),
                "base": str(row.get("baseRefName") or ""),
                "draft": bool(row.get("isDraft")),
                "files": int(row.get("changedFiles") or 0),
                "checks": checks,
            }
        )
    return found


class ReviewRejected(GitHubError):
    """A definitive refusal, as distinct from a lost response."""


def posting_token(host: str, login: str) -> str:
    """Return a transient credential only after checking the preview identity."""
    token = _gh(["auth", "token", "--hostname", host], None).strip()
    if not token or any(c.isspace() for c in token):
        raise GitHubError("Could not verify the GitHub account.")
    try:
        actor = json.loads(_gh(["api", "--hostname", host, "user"], None, token=token))["login"]
    except (TypeError, KeyError, ValueError):
        raise GitHubError("Could not verify the GitHub account.") from None
    if actor != login:
        raise GitHubError("The GitHub account changed. Preview again.")
    return token


def submit_review(pr: PullRequest, payload: dict, *, token: str) -> int:
    """Send only the exact review the user confirmed, never via shell arguments."""
    raw = _gh(
        [
            "api",
            "--hostname",
            pr.host,
            "--method",
            "POST",
            f"repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/reviews",
            "--input",
            "-",
        ],
        None,
        payload=json.dumps(payload, ensure_ascii=False).encode(),
        token=token,
    )
    try:
        return int(json.loads(raw)["id"])
    except (KeyError, TypeError, ValueError) as error:
        raise GitHubError("GitHub returned no receipt.") from error

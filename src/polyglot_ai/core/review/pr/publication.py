"""Remote facts for one confirmation. No credentials or commit subjects enter chat."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, replace
from urllib.parse import urlencode

from .. import loop_ship as ship
from . import github, gitlab, workspace
from .models import PullRequest

Error = ship.ShipError


class EmptyRemote(Error):
    """Nothing was pushed yet, so there is no branch to open a request against."""


repository = ship.repository


def effective_method(methods, preferred, manual=""):
    return next((m for m in (manual, preferred) if m in methods), methods[0] if methods else "")


def git_only_host(repo, provider="automatic"):
    """Known Git hosts with no supported request API in automatic mode."""
    return provider == "automatic" and repo.split("/")[0].casefold() in (
        "bitbucket.org",
        "codeberg.org",
    )


def is_gitlab(repo, provider="automatic"):
    """Resolve local remotes. Explicit request URLs always identify their own provider."""
    if provider in ("github", "gitlab"):
        return provider == "gitlab"
    return "gitlab" in repo.split("/")[0].lower()


def advertised(root, remote, facts, *, push=True):
    """Read the actual push endpoint, which can differ from the fetch endpoint."""
    try:
        with ship.network_env(root, remote, push=push, expected=facts) as (env, alias):
            result = subprocess.run(
                [
                    shutil.which("git") or "git",
                    "ls-remote",
                    "--symref",
                    alias,
                    "HEAD",
                    "refs/heads/*",
                ],
                cwd=root,
                env=env,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=25,
                check=True,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Error(
            "Cannot verify the remote branches. Check connectivity and Git access, then refresh."
        ) from exc
    default = ""
    tips = {}
    for line in os.fsdecode(result.stdout).splitlines():
        value, _, ref = line.partition("\t")
        if ref == "HEAD" and value.startswith("ref: refs/heads/"):
            default = value.removeprefix("ref: refs/heads/")
        elif ref.startswith("refs/heads/") and re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", value):
            tips[ref[11:]] = value
    return default, tips


def outgoing(root, head, base):
    if not head or head == base:
        return ()
    try:
        text = ship._git(root, "log", "--format=%H %s", head, *(["^" + base] if base else []), "--")
    except Error as exc:
        raise Error("Fetch the remote history before previewing the outgoing commits.") from exc
    return tuple(text.splitlines())


@dataclass(frozen=True)
class Request:
    url: str
    head: str
    source: str
    branch: str
    account: str
    target: str
    scope: dict | None = None

    @property
    def identity(self):
        return hashlib.sha256(
            repr(
                (self.url, self.head, self.source, self.branch, self.account, self.target)
            ).encode()
        ).hexdigest()

    @property
    def pair(self):
        return (int(self.url.rstrip("/").rsplit("/", 1)[1]), self.url)


def bind(url, head, source, branch, scope=None):
    """Use the same author, source, open-state and default-branch checks as Fix these."""
    try:
        gh = github.parse_link(url)
        link = gh or gitlab.parse_link(url)
        if not link or link[0].lower() != source.split("/")[0].lower():
            raise ValueError()
        pr = PullRequest(
            *link, url, provider="github" if gh else "gitlab", head=head, branch=branch
        )
        if scope and scope["url"] != url:
            raise ValueError()
        live, login, target = workspace._live_source(pr, details=True, scope=scope)
        if not target or not head or live.casefold() != source.casefold():
            raise ValueError()
        return Request(url, head, source, branch, login, target, scope)
    except (
        github.GitHubError,
        ValueError,
        AttributeError,
        KeyError,
        TypeError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        raise Error(
            "Push unavailable. Verify the open request, account, source, target and commit."
        ) from exc


def discover(source, target, branch, tip, lab):
    if not source or not target or not tip:
        return None
    host, owner, repo = target.rsplit("/", 2)
    try:
        if lab:
            host, path = target.split("/", 1)
            endpoint = gitlab.project_path(*path.rsplit("/", 1))
            rows = gitlab._api(
                host,
                endpoint
                + "/merge_requests?"
                + urlencode(dict(state="opened", source_branch=branch, per_page=100)),
            )
            if len(rows) >= 100:
                raise ValueError()
            source_id = (
                gitlab._api(host, gitlab.project_path(*source.split("/", 1)[1].rsplit("/", 1)))[
                    "id"
                ]
                if rows
                else None
            )
            matches = [
                r["web_url"]
                for r in rows
                if r["source_project_id"] == source_id and r["source_branch"] == branch
            ]
        else:
            query = urlencode(
                dict(state="open", head=source.split("/")[1] + ":" + branch, per_page=100)
            )
            rows = github._json(["api", "--hostname", host, f"repos/{owner}/{repo}/pulls?{query}"])
            matches = [
                r["html_url"]
                for r in rows
                if r["head"]["ref"] == branch
                and r["head"]["repo"]["full_name"].casefold() == source.split("/", 1)[1].casefold()
            ]
        if not matches:
            return None
        if len(matches) != 1 or not matches[0].casefold().startswith(
            "https://" + target.casefold() + "/"
        ):
            raise ValueError()
        return bind(matches[0], tip, source, branch)
    except (github.GitHubError, TypeError, KeyError, ValueError, AttributeError) as exc:
        raise Error(
            "Cannot uniquely verify the request for this branch. Check the host and refresh."
        ) from exc


@dataclass(frozen=True)
class Fork:
    account: str
    source_id: int
    target_id: int
    organization: bool = False


def verify_fork(source, target, lab):
    """Check actual parentage and current source write access on the hosting service."""
    try:
        host, path = source.split("/", 1)
        target_host, parent = target.split("/", 1)
        if host != target_host or source.casefold() == target.casefold():
            raise ValueError()
        if lab:
            actor = gitlab._api(host, "user")["username"]
            data = gitlab._api(host, gitlab.project_path(*path.rsplit("/", 1)))
            upstream = gitlab._api(host, gitlab.project_path(*parent.rsplit("/", 1)))
            permissions = data["permissions"]
            access = max(
                (permissions.get(k) or {}).get("access_level", 0)
                for k in ("project_access", "group_access")
            )
            allowed = access >= 30 and data["forked_from_project"]["id"] == upstream["id"]
            key = "path_with_namespace"
            org = False
        else:

            def get(route):
                return github._json(["api", "--hostname", host, route])

            actor = get("user")["login"]
            data = get("repos/" + path)
            upstream = get("repos/" + parent)
            key = "full_name"
            allowed = (
                data["fork"] is True
                and data["permissions"]["push"] is True
                and upstream["id"] in {(data.get(k) or {}).get("id") for k in ("parent", "source")}
            )
            org = data["owner"]["type"] == "Organization"
        if upstream[key].casefold() != parent.casefold():
            raise Error(
                "Upstream was renamed or transferred. Check its new path on the host and update the upstream remote before continuing."
            )
        if (
            not actor
            or not allowed
            or data.get("archived")
            or not upstream["id"]
            or not data["id"]
            or data["id"] == upstream["id"]
            or data[key].casefold() != path.casefold()
        ):
            raise ValueError()
        return Fork(actor, data["id"], upstream["id"], org)
    except (github.GitHubError, KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        raise Error(
            "Cannot verify the fork relationship and write access. Check the CLI login and remotes."
        ) from exc


@dataclass(frozen=True)
class Preview:
    source: str
    target: str
    default: str
    base: str
    tips: dict
    commits: tuple
    request: Request | None = None
    lab: bool = False
    source_default: str = ""
    mode: str | None = None
    fork: Fork | None = None
    unknown: bool = False
    request_commits: tuple = ()
    divergence: str = ""
    range_warning: str = ""
    target_tip: str = ""
    actor: str = ""
    manual: bool = False
    discovery_checked: bool = False

    @property
    def account(self):
        return (
            self.request.account if self.request else self.fork.account if self.fork else self.actor
        )

    def matches_recovery(self, other, branch):
        """Only the published ref and target are relevant to reconnecting a request."""

        def identity(preview):
            return (
                preview.source,
                preview.target,
                preview.lab,
                preview.fork,
                preview.mode,
                preview.account,
                preview.source_default,
                preview.default,
                preview.base,
                preview.tips.get(branch),
                preview.request,
                preview.target_tip,
                preview.unknown,
                preview.manual,
            )

        return identity(self) == identity(other)

    def allows_push(self, branch, policy):
        return policy.direct or bool(self.source_default and branch != self.source_default)

    def routes(self, facts):
        if self.request:
            return [ship.PUSH_PR, ship.COMMIT]
        if self.unknown:
            return [ship.COMMIT, ship.COMMIT_PUSH]
        if self.mode == ship.FORK and facts.branch == self.source_default:
            return [ship.BRANCH_PR, ship.COMMIT]
        routes = ship.routes(
            replace(facts, default=self.default, default_known=bool(self.default)), self.mode
        )[0]
        return [r for r in routes if self.target or r != ship.COMMIT_PR]

    def validate(self, root, facts, branch, *, new=False, bound=False):
        if self.fork and verify_fork(self.source, self.target, self.lab) != self.fork:
            raise Error("Fork identity or account changed. Preview again.")
        if not bound:
            default, tips = advertised(root, facts.remote, facts)
            if (
                default != self.source_default
                or tips.get(branch) != self.tips.get(branch)
                or (new and branch in tips)
            ):
                raise Error(
                    "Remote branch changed or already exists. Refresh the publication preview."
                )
            if facts.fork:
                default, tips = advertised(root, "upstream", facts, push=False)
            if (
                not new
                and not self.request
                and self.tips.get(branch)
                and branch != self.source_default
                and not self.unknown
                and self.lab
                and not shutil.which("glab")
            ):
                raise Error("GitLab CLI unavailable. Refresh before pushing.")
            if (
                not new
                and not self.request
                and not self.manual
                and self.source
                and (shutil.which("glab") if self.lab else facts.gh)
            ):
                if discover(self.source, self.target, branch, self.tips.get(branch), self.lab):
                    raise Error("A request has opened since preview. Refresh before pushing.")
            if self.request:
                if not self.target_tip or tips.get(self.request.target) != self.target_tip:
                    raise Error("The request target revision changed. Refresh before pushing.")
            elif default != self.default or tips.get(default, "") != self.base:
                raise Error("The target branch changed. Refresh before publishing.")
        if self.request:
            r = self.request
            if bound and request_tip(r) != self.target_tip:
                raise Error(
                    "Push unavailable. The original request target moved. Refresh before pushing."
                )
            if bind(r.url, r.head, r.source, r.branch, r.scope) != r:
                raise Error(
                    "Push unavailable. The request account or target changed. Review again."
                )


def request_tip(request):
    from urllib.parse import quote

    try:
        host, owner, name, _ = github.parse_link(request.url) or gitlab.parse_link(request.url)
        ref = quote(request.target, safe="")
        if gitlab.parse_link(request.url):
            tip = gitlab._api(
                host, gitlab.project_path(owner, name) + "/repository/branches/" + ref
            )["commit"]["id"]
        else:
            tip = github._json(["api", "--hostname", host, f"repos/{owner}/{name}/branches/{ref}"])[
                "commit"
            ]["sha"]
        if not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", tip):
            raise ValueError()
        return tip
    except (github.GitHubError, KeyError, TypeError, ValueError) as exc:
        raise Error("Push unavailable. Cannot verify the request target revision.") from exc


def current_actor(host, lab):
    try:
        actor = (
            gitlab._api(host, "user")["username"]
            if lab
            else github._json(["api", "--hostname", host, "user"])["login"]
        )
        if not isinstance(actor, str) or not actor:
            raise ValueError()
        return actor
    except (github.GitHubError, KeyError, TypeError, ValueError) as exc:
        raise Error("Cannot verify the publishing account. Check the CLI login.") from exc


def preview(root, facts, mode, binding=None, url="", scope=None, *, provider="automatic"):
    if binding:
        if not url:
            raise Error("No saved request link. Review again before pushing.")
        if not scope:
            raise Error("Original review scope unavailable. Review again before pushing.")
        req = bind(url, binding["head"], binding["remote"], binding["branch"], scope)
        target = url.split("/-/merge_requests/")[0].split("/pull/")[0].removeprefix("https://")
        lab = bool(gitlab.parse_link(url))
        fork = (
            verify_fork(req.source, target, lab)
            if req.source.casefold() != target.casefold()
            else None
        )
        warning = ""
        try:
            prior = outgoing(root, facts.head, scope["merge_base"])
        except Error:
            prior = ()
            warning = (
                "Earlier request commits unavailable locally. Inspect the full request on the host."
            )
        return Preview(
            req.source,
            target,
            req.target,
            req.head,
            {req.branch: req.head},
            outgoing(root, facts.head, req.head),
            req,
            lab,
            mode=mode,
            fork=fork,
            request_commits=prior,
            range_warning=warning,
            target_tip=request_tip(req),
        )
    if facts.push_problem or not facts.remote:
        raise Error(facts.push_problem or "No push remote.")
    source = repository(facts.remote_url)
    target = repository(facts.target_url)
    if facts.fork and (
        not source
        or not target
        or source.casefold() == target.casefold()
        or source.split("/")[0] != target.split("/")[0]
    ):
        raise Error("Verify a distinct fork and upstream repository on the same host.")
    default, tips = advertised(root, facts.remote, facts)
    base, targets = (
        advertised(root, "upstream", facts, push=False) if facts.fork else (default, tips)
    )
    if mode != ship.SOLO and not (targets if facts.fork else tips):
        raise EmptyRemote(
            ("The upstream repository" if facts.fork else "The remote repository")
            + " is empty, so there is no branch to open a request against. Push its first "
            "branch, or choose Loop → After approval → Commit to the default branch."
        )
    if mode != ship.SOLO and (not default or not base):
        raise Error("Remote default branch unconfirmed. Refresh before publishing.")
    tip = tips.get(facts.branch, "")
    lab = is_gitlab(target, provider)
    # Automatic mode requires positive provider identification. An installed
    # CLI alone cannot establish that a custom host is GitHub Enterprise.
    host = source.split("/")[0]
    verified_actor = ""
    if source and provider == "automatic" and not lab and host != "github.com":
        if not git_only_host(source, provider) and facts.gh:
            try:
                verified_actor = current_actor(host, False)
            except Error:
                pass
        if not verified_actor:
            if facts.fork:
                raise Error(
                    "Cannot verify the fork provider. Select GitHub or GitLab in repository policy."
                )
            source = target = ""
    fork = verify_fork(source, target, lab) if facts.fork else None
    request = None
    cli = bool(source and target and (shutil.which("glab") if lab else facts.gh))
    feature = bool(tip and facts.branch != default)
    checked = feature and cli
    unknown = feature and not checked
    if checked:
        request = discover(source, target, facts.branch, tip, lab)
    if tip and facts.head and tip != facts.head:
        try:
            ship._git(root, "merge-base", "--is-ancestor", tip, facts.head)
        except Error as exc:
            raise Error(
                "The remote branch is ahead or diverged. Fetch and review it before publishing."
            ) from exc
    base_tip = targets.get(base, "")
    commits = outgoing(root, facts.head, tip or base_tip)
    target_tip = targets.get(request.target) if request else base_tip
    if request and not target_tip:
        raise Error(
            "The original request changed or its target is unavailable. Refresh before publishing."
        )
    actor = ""
    if source and cli and not fork and not request:
        try:
            actor = verified_actor or current_actor(host, lab)
        except Error:
            # Verified Git transport is sufficient for a new ref or a direct default
            # push. Existing feature branches still require provider discovery.
            if tip and facts.branch != default:
                raise
            cli = False
    request_commits = outgoing(root, facts.head, target_tip) if target_tip else ()
    divergence = ""
    if fork and base_tip and tips.get(default):
        divergence = fork_distance(root, tips[default], base_tip)
    return Preview(
        source,
        target,
        base,
        base_tip,
        tips,
        commits,
        request,
        lab,
        default,
        mode,
        fork,
        unknown,
        request_commits,
        divergence,
        target_tip=target_tip or "",
        actor=actor,
        manual=bool(source and not cli),
        discovery_checked=checked,
    )


def fork_distance(root, source, target):
    if source == target:
        return "Fork default is synchronized with upstream."
    try:
        ahead, behind = map(
            int,
            ship._git(root, "rev-list", "--left-right", "--count", source + "..." + target).split(),
        )
    except (ValueError, Error):
        return "Fetch both default branches to compare fork history."
    note = (
        " Histories diverged. Reconcile them manually before syncing." if ahead and behind else ""
    )
    return f"Fork default · {ahead} ahead · {behind} behind upstream." + note


def destination(url):
    link = github.parse_link(url) or gitlab.parse_link(url)
    return "/".join(link[:3]) if link else ""


def checkout_id(facts):
    return hashlib.sha256(os.fsencode(facts.git_dir)).hexdigest()


def create(root, p, branch, title, body, *, draft=False, expected="", preflight=None):
    """Submit once to the explicit target. Do not retry ambiguous creation responses."""
    if not p.source or not p.target:
        raise Error("Request destination unverified.")
    if p.fork and verify_fork(p.source, p.target, p.lab) != p.fork:
        raise Error("Fork identity changed. The branch was pushed, but no request was opened.")
    if not p.account:
        raise Error("No confirmed publishing account. Refresh before creating the request.")
    host = p.source.split("/")[0]
    try:
        if p.lab:
            token = gitlab.merge_token(host)
            if gitlab._api(host, "user", token=token)["username"] != p.account:
                raise Error("GitLab account changed. Refresh and confirm again.")
        else:
            token = github.posting_token(host, p.account)
    except (github.GitHubError, KeyError, TypeError) as exc:
        raise Error("Could not verify the confirmed account. Check CLI login.") from exc
    if p.lab:
        host, path = p.source.split("/", 1)
        target = p.target.split("/", 1)[1]
        try:
            source_path = gitlab.project_path(*path.rsplit("/", 1))
            target_id = gitlab._api(host, gitlab.project_path(*target.rsplit("/", 1)), token=token)[
                "id"
            ]
            if p.fork and target_id != p.fork.target_id:
                raise ValueError()
            if preflight:
                preflight()
            result = gitlab._api(
                host,
                source_path + "/merge_requests",
                token=token,
                post=dict(
                    source_branch=branch,
                    target_branch=p.default,
                    target_project_id=target_id,
                    title=(
                        "Draft: " + title
                        if draft and not title.lower().startswith("draft:")
                        else title
                    ),
                    description=body,
                ),
            )
            url = result["web_url"]
            if (
                not gitlab.parse_link(url)
                or result["author"]["username"] != p.account
                or (expected and result.get("sha") != expected)
                or (
                    p.fork
                    and (result["source_project_id"], result["target_project_id"])
                    != (p.fork.source_id, p.fork.target_id)
                )
                or result["source_branch"] != branch
                or result["target_branch"] != p.default
            ):
                raise ValueError()
        except (github.GitHubError, KeyError, ValueError, TypeError) as exc:
            raise Error(
                "GitLab creation unconfirmed. Check existing merge requests before opening another."
            ) from exc
    elif p.fork and p.fork.organization:
        host, path = p.target.split("/", 1)
        _, owner, repo = p.source.split("/")
        try:
            payload = dict(
                title=title, body=body, base=p.default, head=f"{owner}:{branch}", head_repo=repo
            )
            if draft:
                payload["draft"] = True
            if preflight:
                preflight()
            result = json.loads(
                github._gh(
                    [
                        "api",
                        "--hostname",
                        host,
                        "--method",
                        "POST",
                        f"repos/{path}/pulls",
                        "--input",
                        "-",
                    ],
                    None,
                    payload=json.dumps(payload).encode(),
                    token=token,
                )
            )
            url = result["html_url"]
            if (
                not github.parse_link(url)
                or result["user"]["login"] != p.account
                or (expected and result["head"].get("sha") != expected)
                or result["head"]["repo"]["id"] != p.fork.source_id
                or result["base"]["repo"]["id"] != p.fork.target_id
                or result["head"]["ref"] != branch
                or result["base"]["ref"] != p.default
            ):
                raise ValueError()
        except (github.GitHubError, KeyError, ValueError, TypeError, AttributeError) as exc:
            raise Error(
                "GitHub creation unconfirmed. Check the upstream requests before retrying."
            ) from exc
    else:
        head = branch if p.source == p.target else p.source.split("/")[1] + ":" + branch
        if preflight:
            preflight()
        url = ship.create_pr(
            root,
            p.default,
            head,
            title,
            body,
            repository=p.target,
            token=token,
            **({"draft": True} if draft else {}),
        )
        if not github.parse_link(url):
            raise Error("GitHub creation unconfirmed. Check the host before retrying.")
    if not url.casefold().startswith("https://" + p.target.casefold() + "/"):
        raise Error("Unexpected request destination. Verify the result on the host.")
    return url


@dataclass(frozen=True)
class Policy:
    direct: bool = False
    local: bool = True
    ci: bool = False
    approval: bool = False
    latest: bool = False
    partial: bool = False
    method: str = "repository"
    cleanup: bool = True
    groups: str = ""
    prefix: str = ""
    include_body: bool = True

    def relaxed_from(self, old):
        """Treat any replacement of a required reviewer set as a potential relaxation."""
        changes = []
        for field, label in (
            ("ci", "Remote CI"),
            ("local", "Local checks"),
            ("latest", "Latest revision approval"),
        ):
            if getattr(old, field) and not getattr(self, field):
                changes.append(label)
        if (old.approval or old.latest) and not (self.approval or self.latest):
            changes.append("Independent human approval")
        if self.partial and not old.partial:
            changes.append("Complete review coverage")
        if not set(old.groups.splitlines()).issubset(self.groups.splitlines()):
            changes.append("Existing reviewer groups")
        return changes

    def missing_groups(self, status):
        approved = {
            name.casefold() for name in (status.current_by if self.latest else status.approved_by)
        }
        return [
            line
            for line in self.groups.splitlines()
            if line.strip()
            and not approved.intersection(
                x.strip().removeprefix("@").casefold() for x in line.split(":", 1)[-1].split(",")
            )
        ]

    @classmethod
    def for_mode(cls, mode, stored):
        from dataclasses import asdict

        defaults = cls(
            direct=mode == ship.SOLO,
            partial=mode == ship.SOLO,
            ci=mode == ship.TEAM,
            latest=mode == ship.TEAM,
        )
        if not isinstance(stored, dict):
            return defaults
        values = asdict(defaults)
        for key in values:
            if type(stored.get(key)) is bool and key != "method":
                values[key] = stored[key]
        if stored.get("method") in (
            "merge",
            "squash",
            "rebase",
            "project default",
            "preserve commits",
        ):
            values["method"] = stored["method"]
        for name in ("groups", "prefix"):
            if isinstance(stored.get(name), str):
                values[name] = stored[name]
        values["direct"] &= mode == ship.SOLO
        return cls(**values)

    def remote_checks(self, status):
        """Each row contains the requirement and its blocker, empty when satisfied."""
        checks = []
        revision_problem = ""
        if (
            self.latest
            and gitlab.parse_link(getattr(status, "url", ""))
            and not status.current_approvals
        ):
            names = ", ".join(status.approved_by)
            info = f"Independent approvals recorded · {names}. " if names else ""
            message = "GitLab cannot verify the approved commit. Finish on GitLab or change the latest-revision rule."
            if self.groups:
                missing = replace(self, latest=False).missing_groups(status)
                message += " Reviewer groups also require verified revisions."
                if missing:
                    message += " No recorded approval from · " + " / ".join(missing)
                else:
                    message += " All groups have recorded approvals."
            revision_problem = info + message
        if self.latest:
            checks.append(
                (
                    "Latest revision approval",
                    revision_problem
                    or (
                        ""
                        if getattr(status, "current_approvals", 0)
                        else "Project requires a human approval verified on this exact revision."
                    ),
                )
            )
        if self.groups:
            missing = set(self.missing_groups(status))
            for group in self.groups.splitlines():
                if group.strip():
                    checks.append(
                        (
                            "Reviewer group · " + group,
                            "Approval needed from one member of each group · " + group
                            if group in missing
                            else "",
                        )
                    )
        if self.ci:
            checks.append(
                (
                    "Remote CI",
                    ""
                    if status.ci in ("success", "passed")
                    else "Project requires passing remote CI.",
                )
            )
        if self.approval:
            checks.append(
                (
                    "Independent human approval",
                    "" if status.approvals else "Project requires an independent human approval.",
                )
            )
        return checks

    def remote_problem(self, status):
        return next((error for _, error in self.remote_checks(status) if error), "")


def verified_create(root, facts, p, branch, head, title, body, draft=False):
    """Check the published ref before creation and the provider's revision afterwards."""

    def check():
        ship.verify_checkout(root, facts, branch, head)
        default, tips = advertised(root, facts.remote, facts)
        if tips.get(branch) != head or default != p.source_default:
            raise Error(
                "Published branch changed. Review the remote revision before opening a request."
            )
        if facts.fork:
            default, tips = advertised(root, "upstream", facts, push=False)
        if default != p.default or tips.get(default, "") != p.base:
            raise Error("Request target changed. Refresh before opening a request.")

    url = create(root, p, branch, title, body, draft=draft, expected=head, preflight=check)
    try:
        request = bind(url, head, p.source, branch)
        if request.account != p.account or request.target != p.default:
            raise Error("Target changed.")
        check()
    except Error as exc:
        raise Error(
            "A request may have opened on a different revision. Inspect it on the host and review again."
        ) from exc
    return url

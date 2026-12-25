"""Provider-owned merge decisions. No Git checkout, policy overrides or automatic retries."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from . import github, gitlab
from .github import GitHubError


@dataclass(frozen=True)
class Status:
    url: str
    account: str
    identity: str
    state: str
    source: str
    head: str
    target: str
    base: str
    ci: str
    reviews: str
    methods: tuple[str, ...]
    blockers: tuple[str, ...]
    queued: bool
    can_queue: bool
    project_method: str = ""
    approvals: int = 0
    required: int | None = None
    unresolved: int | None = None
    checks: str = ""
    merge_commit: str = ""
    current_approvals: int = 0
    older_approvals: int = 0
    details: tuple[str, ...] = ()
    draft: bool = False
    author: str = ""
    title: str = ""
    reviewer_ids: tuple[int, ...] | None = None
    reviewer_names: tuple[str, ...] = ()
    approved_by: tuple[str, ...] = ()
    current_by: tuple[str, ...] = ()
    squash_setting: bool | None = None
    source_repo: str = ""

    def method_description(self, method):
        if method != "project default":
            return method
        if self.squash_setting is None:
            return "project default (GitLab decides whether to squash)"
        return "project default (" + ("squash" if self.squash_setting else "preserve commits") + ")"

    @property
    def ready(self):
        return not self.blockers and self.state == "open" and bool(self.methods) and not self.queued

    @property
    def pending(self):
        return self.state == "open" and (
            self.queued
            or self.ci in ("pending", "running", "expected")
            or any("calculating" in b for b in self.blockers)
        )


# Opinionated reviews keep an approval when its author comments later. On a public
# repository anyone can approve, so only people with write access count.
_QUERY = """query($owner:String!, $name:String!, $number:Int!){
 viewer{login}
 repository(owner:$owner,name:$name){
 viewerPermission viewerDefaultMergeMethod squashMergeAllowed mergeCommitAllowed rebaseMergeAllowed
 pullRequest(number:$number){
 author{login} mergeCommit{oid} isMergeQueueEnabled isInMergeQueue
 reviewRequests(first:100){nodes{requestedReviewer{... on User{login} ... on Team{slug}}} pageInfo{hasNextPage}}
 timelineItems(last:10,itemTypes:[REVIEW_DISMISSED_EVENT]){nodes{... on ReviewDismissedEvent{dismissalMessage review{author{login}}}}}
 latestReviews:latestOpinionatedReviews(first:100,writersOnly:true){pageInfo{hasNextPage endCursor} nodes{state commit{oid} author{login __typename}}}
 headRepository{nameWithOwner}
 id url state isDraft headRefOid baseRefOid headRefName baseRefName mergeable mergeStateStatus
 reviewDecision viewerCanEnableAutoMerge autoMergeRequest{enabledAt}
 reviewThreads(first:100){nodes{isResolved} pageInfo{hasNextPage}}
 commits(last:1){nodes{commit{oid statusCheckRollup{state contexts(first:100){totalCount nodes{... on CheckRun{name conclusion status} ... on StatusContext{context state}}}}}}}
 }}}"""


def _graphql(host, query, variables, token):
    response = json.loads(
        github._gh(
            ["api", "--hostname", host, "graphql", "--input", "-"],
            None,
            payload=json.dumps(dict(query=query, variables=variables)).encode(),
            token=token,
        )
    )
    if response.get("errors"):
        raise GitHubError("GitHub could not confirm this operation.")
    return response["data"]


_MORE_REVIEWS = """query($id:ID!,$after:String!){
 node(id:$id){... on PullRequest{id headRefOid baseRefOid
 latestReviews:latestOpinionatedReviews(first:100,after:$after,writersOnly:true){pageInfo{hasNextPage endCursor}
 nodes{state commit{oid} author{login __typename}}}}}}"""


class IncompleteReviews(GitHubError):
    pass


def _latest_reviews(host, pr, token):
    page = pr
    seen = set()
    reviews = []
    while True:
        try:
            if any(page[k] != pr[k] for k in ("id", "headRefOid", "baseRefOid")):
                raise ValueError()
            batch = page["latestReviews"]
            info = batch["pageInfo"]
            if not isinstance(batch["nodes"], list) or not all(
                isinstance(x, dict) for x in batch["nodes"]
            ):
                raise ValueError()
            reviews.extend(batch["nodes"])
            if info["hasNextPage"] is False:
                return reviews
            cursor = info["endCursor"]
            if (
                info["hasNextPage"] is not True
                or not isinstance(cursor, str)
                or not cursor
                or cursor in seen
                or len(seen) >= 99
            ):
                raise ValueError()
            seen.add(cursor)
            page = _graphql(host, _MORE_REVIEWS, {"id": pr["id"], "after": cursor}, token)["node"]
        except (KeyError, TypeError, ValueError, GitHubError) as exc:
            raise IncompleteReviews(
                "Could not verify all GitHub reviewer approvals. Refresh request status."
            ) from exc


def _github(url, link, token):
    host, owner, name, number = link
    data = _graphql(host, _QUERY, dict(owner=owner, name=name, number=number), token)
    repo = data["repository"]
    pr = repo["pullRequest"]
    if github.parse_link(pr["url"]) != link:
        raise GitHubError("The request moved. Review it again.")
    reasons = []
    if repo["viewerPermission"] not in ("WRITE", "MAINTAIN", "ADMIN"):
        reasons.append("Write permission required")
    if pr.get("isInMergeQueue"):
        reasons.append("Already in the GitHub merge queue. Follow progress on GitHub.")
    elif pr.get("isMergeQueueEnabled"):
        reasons.append(
            "The target uses a merge queue. Join it on GitHub so checks run against queued changes."
        )
    if pr["isDraft"] is not False:
        reasons.append("Draft request")
    if pr["mergeable"] != "MERGEABLE":
        reasons.append(
            "Merge conflicts"
            if pr["mergeable"] == "CONFLICTING"
            else "Host calculating mergeability"
        )
    decision = pr["reviewDecision"]
    if decision not in (None, "APPROVED"):
        reasons.append(
            "Resolve requested changes"
            if decision == "CHANGES_REQUESTED"
            else "Required reviews outstanding"
        )
    threads = pr["reviewThreads"]
    if threads["pageInfo"]["hasNextPage"] is not False or any(
        t["isResolved"] is not True for t in threads["nodes"]
    ):
        reasons.append("Unresolved or incompletely loaded discussions")
    commit = pr["commits"]["nodes"][0]["commit"]
    if commit["oid"] != pr["headRefOid"]:
        reasons.append("Checks belong to another revision")
    rollup = commit["statusCheckRollup"]
    ci = rollup["state"].lower() if rollup is not None else "none reported"
    gate = pr["mergeStateStatus"]
    waiting = ci in ("pending", "expected")
    if gate != "CLEAN" and not (waiting and gate in ("BLOCKED", "UNSTABLE")):
        reasons.append(
            "Host calculating readiness"
            if gate == "UNKNOWN"
            else f"Host policy or branch status · {gate}"
        )
    if ci != "success" and (rollup is not None or gate != "CLEAN") and not waiting:
        reasons.append("Checks are unsuccessful or unconfirmed")
    methods = [
        m
        for m, k in (
            ("squash", "squashMergeAllowed"),
            ("merge", "mergeCommitAllowed"),
            ("rebase", "rebaseMergeAllowed"),
        )
        if repo[k] is True
    ]
    methods.sort(key=lambda m: m.upper() != repo["viewerDefaultMergeMethod"])
    reviews = _latest_reviews(host, pr, token)
    approvals = {
        r["author"]["login"]
        for r in reviews
        if r.get("state") == "APPROVED"
        and (r.get("author") or {}).get("__typename") == "User"
        and (pr.get("author") or {}).get("login")
        and r["author"]["login"] != (pr.get("author") or {}).get("login")
    }
    current = set()
    older = set()
    for review in reviews:
        login = (review.get("author") or {}).get("login")
        oid = (review.get("commit") or {}).get("oid")
        if login in approvals and review.get("state") == "APPROVED" and oid:
            (current if oid == pr["headRefOid"] else older).add(login)
    requests = pr.get("reviewRequests") or {}
    requested = tuple(
        "Review requested · " + (person.get("login") or person.get("slug") or "See GitHub")
        for entry in requests.get("nodes", [])
        if (person := entry.get("requestedReviewer"))
    )
    if (requests.get("pageInfo") or {}).get("hasNextPage"):
        requested += ("More reviewer requests on GitHub",)
    for event in (pr.get("timelineItems") or {}).get("nodes", []):
        if not event:
            continue
        reviewer = ((event.get("review") or {}).get("author") or {}).get("login", "unknown")
        reason = " ".join(
            (event.get("dismissalMessage") or "No reason supplied by GitHub").split()
        )[:240]
        requested += (f"Dismissed review · {reviewer} · {reason}",)
    contexts = (rollup or {}).get("contexts") or {}
    counts = ""
    if contexts and len(contexts["nodes"]) == contexts["totalCount"]:
        passed = sum(
            (c.get("conclusion") or c.get("state")) == "SUCCESS" for c in contexts["nodes"]
        )
        counts = f"{passed}/{contexts['totalCount']} successful"
    return Status(
        url,
        data["viewer"]["login"],
        pr["id"],
        pr["state"].lower(),
        pr["headRefName"],
        pr["headRefOid"],
        pr["baseRefName"],
        pr["baseRefOid"],
        ci,
        decision.lower().replace("_", " ") if decision else "no requirement reported",
        tuple(methods),
        tuple(reasons),
        pr["autoMergeRequest"] is not None,
        waiting and pr["viewerCanEnableAutoMerge"] is True,
        source_repo=(
            host + "/" + path
            if (path := (pr.get("headRepository") or {}).get("nameWithOwner"))
            else ""
        ),
        approvals=len(approvals),
        approved_by=tuple(sorted(approvals)),
        current_by=tuple(sorted(current)),
        current_approvals=len(current),
        older_approvals=len(older - current),
        author=(pr.get("author") or {}).get("login", ""),
        draft=pr["isDraft"],
        details=requested
        + tuple(
            f"{c.get('name') or c.get('context') or 'Check'} · {c.get('conclusion') or c.get('status') or c.get('state')}"
            for c in contexts.get("nodes", [])
            if (c.get("conclusion") or c.get("state")) != "SUCCESS"
        )
        + (
            ("More checks on GitHub",)
            if contexts.get("totalCount", 0) > len(contexts.get("nodes", []))
            else ()
        ),
        checks=counts,
        unresolved=sum(t["isResolved"] is not True for t in threads["nodes"])
        if not threads["pageInfo"]["hasNextPage"]
        else None,
        merge_commit=(pr.get("mergeCommit") or {}).get("oid") or "",
    )


def _independent_approvals(mr, approvals, get):
    return len(_approvers(mr, approvals, get))


def _approvers(mr, approvals, get):
    author = (mr.get("author") or {}).get("username")
    if not author:
        return ()
    people = set()
    for entry in approvals.get("approved_by", []):
        user = entry["user"]
        name = user.get("username")
        if not name or name == author:
            continue
        # Some GitLab versions return basic users without the bot flag.
        if "bot" not in user and isinstance(user.get("id"), int):
            try:
                profile = get(f"users/{user['id']}")
            except GitHubError:
                continue
            if profile.get("username") != name or profile.get("id") != user["id"]:
                continue
            user = profile
        if user.get("bot") is False:
            people.add(name)
    return tuple(sorted(people))


def reviewer_list(mr):
    rows = mr.get("reviewers")
    if not isinstance(rows, list) or not all(
        isinstance(r, dict)
        and type(r.get("id")) is int
        and r["id"] > 0
        and isinstance(r.get("username"), str)
        and r["username"]
        for r in rows
    ):
        return None, ()
    return tuple(r["id"] for r in rows), tuple(r["username"] for r in rows)


def _gitlab(url, link, token):
    from urllib.parse import quote

    host, owner, name, number = link

    def get(path):
        return gitlab._api(host, path, token=token)

    path = gitlab.project_path(owner, name)
    endpoint = f"{path}/merge_requests/{number}"
    user = get("user")
    mr = get(endpoint)
    project = get(path)
    if gitlab.parse_link(mr["web_url"]) != link or mr["target_project_id"] != project["id"]:
        raise GitHubError("The request moved. Review it again.")
    target = mr["target_branch"]
    base = get(f"{path}/repository/branches/{quote(target, safe='')}")["commit"]["id"]
    approvals = get(endpoint + "/approvals")
    approved = approvals.get("approved") is True and approvals.get("approvals_left", 0) == 0
    # Community Edition has no approval rules. There "approved" only says whether
    # someone approved, and the response has no count of required approvals.
    unruled = (
        "user_has_approved" in approvals
        and isinstance(approvals.get("approved_by"), list)
        and not any(k in approvals for k in ("approvals_required", "approvals_left"))
    )
    reasons = []
    if not approved and not unruled:
        reasons.append("Required approvals outstanding or unavailable")
    if mr["user"]["can_merge"] is not True:
        reasons.append("Merge permission required")
    if mr["draft"] is not False or mr["has_conflicts"] is not False:
        reasons.append("Draft or merge conflicts")
    if mr["blocking_discussions_resolved"] is not True:
        reasons.append("Unresolved discussions")
    gate = mr["detailed_merge_status"]
    ci = gitlab._checks(mr)[0]["result"]
    waiting = ci == "running" and gate == "ci_still_running"
    if gate != "mergeable" and not waiting:
        reasons.append(
            "Host calculating readiness"
            if gate in ("checking", "preparing", "unchecked")
            else f"Host policy or branch status · {gate}"
        )
    if not mr.get("head_pipeline") and not mr.get("pipeline") and gate == "mergeable":
        # GitLab omits pipeline fields when the current account lacks visibility.
        # Absence requires independent confirmation for this exact head.
        pipelines = (
            get(f"{path}/pipelines?sha={mr['sha']}&per_page=1") if "head_pipeline" in mr else None
        )
        source_id = mr.get("source_project_id", project["id"])
        if pipelines == [] and source_id != project["id"]:
            pipelines = get(f"projects/{int(source_id)}/pipelines?sha={mr['sha']}&per_page=1")
        if pipelines == [] and "head_pipeline" in mr and mr["head_pipeline"] is None:
            ci = "none reported"
        else:
            ci = "unavailable"
            reasons.append("Cannot verify pipeline visibility for this revision")
    elif ci != "passed" and not waiting:
        reasons.append("Pipeline unsuccessful or unconfirmed")
    methods = {
        "always": ("squash",),
        "never": ("preserve commits",),
        "default_on": ("project default", "squash", "preserve commits"),
        "default_off": ("project default", "squash", "preserve commits"),
    }.get(project["squash_option"], ())
    source_repo = ""
    source_id = mr.get("source_project_id")
    if source_id and source_id == project["id"]:
        source_repo = f"{host}/{owner}/{name}"
    elif type(source_id) is int and source_id > 0:
        try:
            source_project = get(f"projects/{source_id}")
            if source_project.get("id") == source_id and source_project.get("path_with_namespace"):
                source_repo = host + "/" + source_project["path_with_namespace"]
        except GitHubError:
            pass
    reviewers, names = reviewer_list(mr)
    people = _approvers(mr, approvals, get)
    return Status(
        url,
        user["username"],
        str(mr["id"]),
        {"opened": "open"}.get(mr["state"], mr["state"]),
        mr["source_branch"],
        mr["sha"],
        target,
        base,
        ci,
        "satisfied" if approved else "no requirement reported" if unruled else "unconfirmed",
        methods,
        tuple(reasons),
        mr["merge_when_pipeline_succeeds"] is True,
        waiting,
        project.get("merge_method", ""),
        squash_setting=mr.get("squash") if isinstance(mr.get("squash"), bool) else None,
        approvals=len(people),
        approved_by=people,
        required=approvals.get("approvals_required"),
        author=(mr.get("author") or {}).get("username", ""),
        draft=mr["draft"],
        title=mr.get("title", ""),
        source_repo=source_repo,
        reviewer_ids=reviewers,
        reviewer_names=names,
        details=(
            (f"Approvals outstanding · {approvals['approvals_left']}",)
            if approvals.get("approvals_left")
            else ()
        )
        + tuple(
            f"{rule.get('name', 'Approval rule')} · {rule['approvals_left']} outstanding"
            for rule in approvals.get("rules", [])
            if rule.get("approvals_left")
        )
        + ((f"Pipeline · {ci}",) if ci not in ("passed", "none reported") else ()),
        unresolved=0 if mr["blocking_discussions_resolved"] is True else None,
        merge_commit=mr.get("merge_commit_sha") or mr.get("squash_commit_sha") or "",
    )


def read(url, expected, *, token=""):
    from dataclasses import replace

    if not isinstance(url, str):
        raise GitHubError("Invalid request address.")
    link = github.parse_link(url) or gitlab.parse_link(url)
    if not link or not link[0][0].isalnum() or any(p in (".", "..") for p in link[1:3]):
        raise GitHubError("Invalid request address.")
    try:
        s = (_github if github.parse_link(url) else _gitlab)(url, link, token)
        reasons = list(s.blockers)
        if s.state != "open":
            reasons.append(f"Request {s.state}")
        if s.head != expected:
            reasons.append("Head changed. Review again")
        if not all((s.source, s.target, s.account, s.identity, s.methods)) or not all(
            re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", v) for v in (s.head, s.base)
        ):
            reasons.append("Incomplete request metadata")
        queue = s.can_queue and not reasons and not s.queued
        if s.queued:
            reasons.append("Auto-merge enabled on host")
        if s.ci in ("pending", "expected", "running"):
            reasons.append("Waiting for CI")
        return replace(s, blockers=tuple(reasons), can_queue=queue)
    except IncompleteReviews:
        raise
    except (KeyError, ValueError, IndexError, AttributeError, TypeError, GitHubError) as exc:
        raise GitHubError(
            "Cannot verify request status. Check CLI login, access and host support."
        ) from exc


def eligibility(status, local_blocked):
    """Policy and host eligibility, independent of temporary UI locks."""
    return (
        bool(status and status.ready and not local_blocked),
        bool(status and status.can_queue and not local_blocked),
    )


def submit(snapshot: Status, method: str, *, auto=False):
    """Called once after explicit confirmation. Repeat reads using the same login as the write."""
    if method not in snapshot.methods or not (snapshot.can_queue if auto else snapshot.ready):
        raise GitHubError("This merge action is unavailable.")
    url = snapshot.url
    gh = github.parse_link(url)
    host, owner, name, number = gh or gitlab.parse_link(url)
    token = github.posting_token(host, snapshot.account) if gh else gitlab.merge_token(host)
    if read(url, snapshot.head, token=token) != snapshot:
        raise GitHubError("Request or account changed. Refresh and confirm again.")
    try:
        if gh:
            action = "enablePullRequestAutoMerge" if auto else "mergePullRequest"
            typ = action[0].upper() + action[1:] + "Input!"
            query = f"mutation($input:{typ}){{{action}(input:$input){{pullRequest{{id merged autoMergeRequest{{enabledAt}}}}}}}}"
            payload = dict(
                pullRequestId=snapshot.identity,
                expectedHeadOid=snapshot.head,
                mergeMethod=method.upper(),
            )
            pr = _graphql(host, query, {"input": payload}, token)[action]["pullRequest"]
            if pr["id"] == snapshot.identity:
                if pr["merged"] is True:
                    return "merged"
                if auto and pr["autoMergeRequest"]:
                    return "auto_merge"
        else:
            path = f"{gitlab._path(owner, name)}/{number}/merge"
            payload = dict(sha=snapshot.head, auto_merge=auto)
            if auto:
                # The only name GitLab knew before 17.11.
                payload["merge_when_pipeline_succeeds"] = True
            if method != "project default":
                payload["squash"] = method == "squash"
            mr = gitlab._api(host, path, token=token, put=payload)
            if str(mr["id"]) == snapshot.identity and mr["sha"] == snapshot.head:
                if mr["state"] == "merged":
                    return "merged"
                if auto and mr["merge_when_pipeline_succeeds"] is True:
                    return "auto_merge"
    except (GitHubError, ValueError, TypeError, KeyError, AttributeError):
        pass
    raise GitHubError("Merge outcome unconfirmed. Refresh on the host before trying again.")


def reviewer_names(text, author):
    unique = {}
    for part in text.split(","):
        name = part.strip().removeprefix("@")
        unique.setdefault(name.casefold(), name)
    names = tuple(unique.values())
    if not 1 <= len(names) <= 15 or any(
        not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", n)
        or n.casefold() == author.casefold()
        for n in names
    ):
        raise GitHubError("Enter up to 15 comma-separated usernames, excluding the author.")
    return names


def manage(snapshot, names=()):
    """One confirmed host action. Never repeat a write on an ambiguous response."""
    if (
        snapshot.state != "open"
        or not snapshot.author
        or snapshot.account != snapshot.author
        or (not names and not snapshot.draft)
    ):
        raise GitHubError("This action requires your own open request.")
    gh = github.parse_link(snapshot.url)
    host, owner, repo, num = gh or gitlab.parse_link(snapshot.url)
    token = github.posting_token(host, snapshot.account) if gh else gitlab.merge_token(host)
    if names and not gh and snapshot.reviewer_ids is None:
        raise GitHubError("Current GitLab reviewers unavailable. Refresh before adding reviewers.")
    ids = set(snapshot.reviewer_ids or ())
    if names:
        names = reviewer_names(",".join(names), snapshot.author)
        if not gh:
            for name in names:
                rows = gitlab._api(host, "users?username=" + name, token=token)
                if len(rows) != 1 or rows[0].get("username") != name or not rows[0].get("id"):
                    raise GitHubError("Could not verify a reviewer username.")
                ids.add(rows[0]["id"])
    if read(snapshot.url, snapshot.head, token=token) != snapshot:
        raise GitHubError("Request or account changed. Refresh before continuing.")
    try:
        if gh and names:
            result = json.loads(
                github._gh(
                    [
                        "api",
                        "--hostname",
                        host,
                        "--method",
                        "POST",
                        f"repos/{owner}/{repo}/pulls/{num}/requested_reviewers",
                        "--input",
                        "-",
                    ],
                    None,
                    payload=json.dumps(dict(reviewers=names)).encode(),
                    token=token,
                )
            )
            if result["head"]["sha"] == snapshot.head and {n.casefold() for n in names} <= {
                r["login"].casefold() for r in result["requested_reviewers"]
            }:
                return
        elif gh:
            result = _graphql(
                host,
                "mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{id headRefOid isDraft}}}",
                dict(id=snapshot.identity),
                token,
            )["markPullRequestReadyForReview"]["pullRequest"]
            if (
                result["id"] == snapshot.identity
                and result["headRefOid"] == snapshot.head
                and result["isDraft"] is False
            ):
                return
        else:
            body = (
                dict(reviewer_ids=sorted(ids))
                if names
                else dict(
                    title=re.sub(r"(?i)^\s*(?:draft:|\[draft\]|\(draft\))\s*", "", snapshot.title)
                )
            )
            result = gitlab._api(host, f"{gitlab._path(owner, repo)}/{num}", token=token, put=body)
            if result["sha"] == snapshot.head and str(result["id"]) == snapshot.identity:
                if (names and ids == {r["id"] for r in result["reviewers"]}) or (
                    not names and result["draft"] is False
                ):
                    return
    except (GitHubError, KeyError, ValueError, TypeError):
        pass
    raise GitHubError("Outcome unconfirmed. Inspect the request on the host before trying again.")


def codeowners_url(snapshot):
    """Resolve the first ownership file on the exact target commit. No file contents enter chat."""
    from urllib.parse import quote

    gh = github.parse_link(snapshot.url)
    host, owner, repo, _ = gh or gitlab.parse_link(snapshot.url)
    if not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", snapshot.base):
        raise GitHubError("Missing target revision.")
    paths = (
        (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
        if gh
        else ("CODEOWNERS", "docs/CODEOWNERS", ".gitlab/CODEOWNERS")
    )
    base = f"https://{host}/{owner}/{repo}"
    if gh:
        variables = {"owner": owner, "name": repo}
        fields = []
        for i, path in enumerate(paths):
            fields.append(f'file{i}:object(expression:"{snapshot.base}:{path}"){{__typename}}')
        repo_data = _graphql(
            host,
            "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"
            + " ".join(fields)
            + "}}",
            variables,
            "",
        )["repository"]
        for i, path in enumerate(paths):
            if (repo_data.get(f"file{i}") or {}).get("__typename") == "Blob":
                return f"{base}/blob/{snapshot.base}/{path}"
    else:
        endpoint = (
            gitlab.project_path(owner, repo) + "/repository/tree?per_page=100&ref=" + snapshot.base
        )
        directories = {""}
        for path in paths:
            directory = path.rpartition("/")[0]
            if directory not in directories:
                continue
            page = 1
            while True:
                rows = gitlab._api(
                    host, endpoint + "&path=" + quote(directory, safe="") + "&page=" + str(page)
                )
                for item in rows:
                    if item["path"] == path and item["type"] == "blob":
                        return f"{base}/-/blob/{snapshot.base}/{path}"
                    if item["type"] == "tree":
                        directories.add(item["path"])
                if len(rows) < 100:
                    break
                if page >= 10:
                    raise GitHubError("Directory listing incomplete. Check on GitLab.")
                page += 1
    raise GitHubError("No CODEOWNERS file found on the target revision.")

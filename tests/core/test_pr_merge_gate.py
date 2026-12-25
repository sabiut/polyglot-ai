"""Remote merges use only explicit, fresh and SHA-bound user decisions."""

import pytest
from polyglot_ai.core.review.pr import merge_gate as gate

HEAD = "a" * 40
BASE = "b" * 40
URL = "https://github.com/acme/demo/pull/42"
MR = "https://gitlab.com/acme/sub/demo/-/merge_requests/42"


@pytest.fixture
def gh(monkeypatch):
    pr = dict(
        id="node",
        url=URL,
        state="OPEN",
        isDraft=False,
        headRefName="topic",
        baseRefName="main",
        headRefOid=HEAD,
        baseRefOid=BASE,
        mergeable="MERGEABLE",
        mergeStateStatus="CLEAN",
        reviewDecision="APPROVED",
        viewerCanEnableAutoMerge=True,
        autoMergeRequest=None,
        reviewThreads=dict(nodes=[], pageInfo=dict(hasNextPage=False)),
        commits=dict(nodes=[dict(commit=dict(oid=HEAD, statusCheckRollup=dict(state="SUCCESS")))]),
    )
    repo = dict(
        viewerPermission="WRITE",
        viewerDefaultMergeMethod="REBASE",
        mergeCommitAllowed=False,
        rebaseMergeAllowed=True,
        squashMergeAllowed=True,
        pullRequest=pr,
    )
    writes = []

    def graphql(host, query, variables, token):
        if query.startswith("query"):
            pr.setdefault("latestReviews", dict(nodes=[])).setdefault(
                "pageInfo", dict(hasNextPage=False)
            )
            return dict(viewer=dict(login="alice"), repository=repo)
        assert token == "pinned"
        writes.append(variables["input"])
        auto = "enablePullRequestAutoMerge" in query
        action = "enablePullRequestAutoMerge" if auto else "mergePullRequest"
        return {
            action: dict(
                pullRequest=dict(
                    id="node",
                    merged=not auto,
                    autoMergeRequest={"enabledAt": "now"} if auto else None,
                )
            )
        }

    monkeypatch.setattr(gate, "_graphql", graphql)
    monkeypatch.setattr(gate.github, "posting_token", lambda *_: "pinned")
    return repo, pr, writes


@pytest.mark.parametrize(
    "edits",
    [
        {"state": "CLOSED"},
        {"state": "MERGED"},
        {"isDraft": True},
        {"mergeable": "CONFLICTING"},
        {"mergeStateStatus": "BEHIND"},
        {"reviewDecision": "CHANGES_REQUESTED"},
        {"reviewDecision": "REVIEW_REQUIRED"},
        {"headRefOid": BASE},
        {"autoMergeRequest": {"enabledAt": "now"}},
        {"reviewThreads": dict(nodes=[], pageInfo=dict(hasNextPage=True))},
        {"reviewThreads": dict(nodes=[dict(isResolved=False)], pageInfo=dict(hasNextPage=False))},
    ],
)
def test_host_gates_block_both_actions(gh, edits):
    _, pr, writes = gh
    pr.update(edits)
    s = gate.read(URL, HEAD)
    assert not s.ready and not s.can_queue
    with pytest.raises(gate.GitHubError):
        gate.submit(s, "squash")
    assert not writes


@pytest.mark.parametrize(
    "field,value",
    [
        ("baseRefOid", "d" * 40),
        ("baseRefName", "production"),
        ("id", "different"),
        ("headRefOid", BASE),
    ],
)
def test_change_during_confirmation_prevents_submission(gh, field, value):
    _, pr, writes = gh
    preview = gate.read(URL, HEAD)
    pr[field] = value
    with pytest.raises(gate.GitHubError, match="changed"):
        gate.submit(preview, "squash")
    assert not writes


def test_allowed_methods_permissions_and_sha(gh):
    repo, pr, writes = gh
    repo["viewerPermission"] = "READ"
    assert not gate.read(URL, HEAD).ready
    repo["viewerPermission"] = "WRITE"
    s = gate.read(URL, HEAD)
    assert s.ready and s.methods == ("rebase", "squash")
    with pytest.raises(gate.GitHubError):
        gate.submit(s, "merge")
    assert gate.submit(s, "rebase") == "merged"
    assert writes == [dict(pullRequestId="node", expectedHeadOid=HEAD, mergeMethod="REBASE")]


def test_queue_only_on_pending_ci_with_provider_permission(gh):
    _, pr, writes = gh
    rollup = pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
    rollup["state"] = "FAILURE"
    s = gate.read(URL, HEAD)
    assert not s.ready and not s.can_queue
    rollup["state"] = "PENDING"
    pr["mergeStateStatus"] = "BLOCKED"
    s = gate.read(URL, HEAD)
    assert s.pending and not s.ready and s.can_queue
    assert gate.submit(s, "squash", auto=True) == "auto_merge"
    assert writes[0]["expectedHeadOid"] == HEAD
    pr["viewerCanEnableAutoMerge"] = False
    assert not gate.read(URL, HEAD).can_queue


def test_gitlab_requires_matching_pipeline_and_account(monkeypatch):
    mr = dict(
        id=55,
        web_url=MR,
        target_project_id=23,
        source_branch="topic",
        target_branch="main",
        user=dict(can_merge=True),
        state="opened",
        sha=HEAD,
        draft=False,
        has_conflicts=False,
        blocking_discussions_resolved=True,
        detailed_merge_status="mergeable",
        head_pipeline=dict(sha=BASE, status="success"),
        merge_when_pipeline_succeeds=False,
    )
    user = {"username": "alice"}
    data = {
        "user": user,
        "demo": dict(id=23, squash_option="always"),
        "main": dict(commit=dict(id=BASE)),
        "approvals": dict(approved=True),
        "42": mr,
    }
    writes = []

    def api(host, path, *, token, put=None):
        if put:
            assert token == "pinned"
            writes.append((path, put))
            return dict(mr, state="merged")
        return data[path.split("/")[-1].split("%2F")[-1]]

    monkeypatch.setattr(gate.gitlab, "_api", api)
    monkeypatch.setattr(gate.gitlab, "merge_token", lambda *_: "pinned")
    assert not gate.read(MR, HEAD).ready
    mr["head_pipeline"]["sha"] = HEAD
    s = gate.read(MR, HEAD)
    assert s.ready and s.methods == ("squash",)
    user["username"] = "bob"
    with pytest.raises(gate.GitHubError, match="changed"):
        gate.submit(s, "squash")
    user["username"] = "alice"
    assert gate.submit(s, "squash") == "merged"
    assert writes == [
        (
            "projects/acme%2Fsub%2Fdemo/merge_requests/42/merge",
            dict(sha=HEAD, squash=True, auto_merge=False),
        )
    ]

    mr.pop("head_pipeline")
    assert not gate.read(MR, HEAD).ready
    mr["head_pipeline"] = None
    key = f"pipelines?sha={HEAD}&per_page=1"
    data[key] = [{"sha": HEAD}]
    assert not gate.read(MR, HEAD).ready
    data[key] = []
    assert gate.read(MR, HEAD).ready


def test_gitlab_branch_matching_excludes_forks_and_ambiguity(monkeypatch):
    rows = [
        dict(
            iid=42,
            web_url=MR,
            state="opened",
            source_project_id=3,
            target_project_id=3,
            source_branch="topic",
        )
    ]
    monkeypatch.setattr(gate.gitlab, "_api", lambda *_: rows)

    def lookup():
        return gate.gitlab.branch_request("gitlab.com:acme/sub/demo.git", "topic")

    assert lookup() == (42, MR)
    rows.append(dict(rows[0]))
    assert lookup() is None
    rows.pop()
    rows[0]["source_project_id"] = 4
    assert lookup() is None


def test_unconfirmed_response_never_retries(gh, monkeypatch):
    read = gate._graphql
    attempts = []

    def request(host, query, variables, token):
        if query.startswith("mutation"):
            attempts.append(query)
            raise gate.GitHubError("timeout")
        return read(host, query, variables, token)

    monkeypatch.setattr(gate, "_graphql", request)
    with pytest.raises(gate.GitHubError, match="unconfirmed"):
        gate.submit(gate.read(URL, HEAD), "squash")
    assert len(attempts) == 1


def test_absent_ci_requires_clean_host_state(gh):
    _, pr, _ = gh
    pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
    pr["reviewDecision"] = None
    s = gate.read(URL, HEAD)
    assert s.ready and s.ci == "none reported"
    pr["mergeStateStatus"] = "BLOCKED"
    assert not gate.read(URL, HEAD).ready


def test_incomplete_graphql_data_is_never_a_green_light(gh):
    _, pr, _ = gh
    del pr["reviewThreads"]
    with pytest.raises(gate.GitHubError):
        gate.read(URL, HEAD)


def test_approval_counts_only_unique_humans_other_than_author(gh):
    _, pr, _ = gh
    pr["author"] = dict(login="author")
    pr["latestReviews"] = dict(
        nodes=[
            dict(state="APPROVED", author=dict(login=name, __typename=kind))
            for name, kind in [("author", "User"), ("sam", "User"), ("sam", "User"), ("bot", "Bot")]
        ]
    )
    pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"] = dict(
        totalCount=2, nodes=[dict(conclusion="SUCCESS"), dict(state="SUCCESS")]
    )
    s = gate.read(URL, HEAD)
    assert (s.approvals, s.checks, s.unresolved) == (1, "2/2 successful", 0)
    pr["author"] = None
    assert gate.read(URL, HEAD).approvals == 0


def test_gitlab_basic_approval_needs_confirmed_human_identity():
    people = dict(
        approved_by=[
            dict(user=dict(username="alice", id=2)),
            dict(user=dict(username="sam", bot=False)),
        ]
    )
    mr = dict(author=dict(username="sam"))
    profile = dict(username="alice", id=2, bot=False)
    assert gate._independent_approvals(mr, people, lambda path: profile) == 1
    profile["bot"] = True
    assert gate._independent_approvals(mr, people, lambda path: profile) == 0


def test_team_latest_approval_and_host_queue(gh):
    from polyglot_ai.core.review.pr.publication import Policy

    _, pr, _ = gh
    review = dict(
        state="APPROVED", commit=dict(oid=BASE), author=dict(login="bob", __typename="User")
    )
    pr.update(author=dict(login="alice"), latestReviews=dict(nodes=[review]))
    s = gate.read(URL, HEAD)
    assert s.approvals == s.older_approvals == 1 and s.current_approvals == 0
    assert Policy.for_mode("team", {}).remote_problem(s)
    review["commit"]["oid"] = HEAD
    assert not Policy.for_mode("team", {}).remote_problem(gate.read(URL, HEAD))
    pr["isMergeQueueEnabled"] = True
    s = gate.read(URL, HEAD)
    assert not s.ready and not s.can_queue and "merge queue" in str(s.blockers)


def test_request_reviewers_rechecks_before_notifying(gh, monkeypatch):
    import json

    _, pr, _ = gh
    pr["author"] = dict(login="alice")
    s = gate.read(URL, HEAD)
    writes = []

    def send(args, cwd, *, payload, token):
        assert token == "pinned"
        writes.append(json.loads(payload))
        return json.dumps(dict(head=dict(sha=HEAD), requested_reviewers=[dict(login="sam")]))

    monkeypatch.setattr(gate.github, "_gh", send)
    gate.manage(s, ("sam",))
    pr["headRefOid"] = BASE
    with pytest.raises(gate.GitHubError):
        gate.manage(s, ("sam",))
    assert writes == [dict(reviewers=["sam"])]
    with pytest.raises(gate.GitHubError):
        gate.reviewer_names("@alice", "alice")


def test_github_mark_ready_rechecks_result(gh, monkeypatch):
    _, pr, _ = gh
    pr.update(author=dict(login="alice"), isDraft=True)
    snapshot = gate.read(URL, HEAD)
    original = gate._graphql

    def send(host, query, variables, token):
        if query.startswith("query"):
            return original(host, query, variables, token)
        assert variables == dict(id="node") and token == "pinned"
        return dict(
            markPullRequestReadyForReview=dict(
                pullRequest=dict(id="node", headRefOid=HEAD, isDraft=False)
            )
        )

    monkeypatch.setattr(gate, "_graphql", send)
    gate.manage(snapshot)


@pytest.mark.parametrize("ready", [True, False])
def test_gitlab_ready_and_additive_reviewer_list(monkeypatch, ready):
    snapshot = gate.Status(
        MR,
        "owner",
        "42",
        "open",
        "topic",
        HEAD,
        "main",
        BASE,
        "passed",
        "approved",
        ("squash",),
        (),
        False,
        False,
        author="owner",
        draft=ready,
        title="Draft: Build board",
        reviewer_ids=(3,),
    )
    monkeypatch.setattr(gate.gitlab, "merge_token", lambda *_: "token")
    monkeypatch.setattr(gate, "read", lambda *_, **kw: snapshot)
    writes = []

    def api(host, path, *, put=None, token):
        assert token == "token"
        if put is None:
            assert path == "users?username=bob"
            return [dict(id=8, username="bob")]
        writes.append(put)
        return dict(id=42, sha=HEAD, draft=False, reviewers=[dict(id=3), dict(id=8)])

    monkeypatch.setattr(gate.gitlab, "_api", api)
    gate.manage(snapshot, () if ready else ("bob",))
    assert writes == [dict(title="Build board") if ready else dict(reviewer_ids=[3, 8])]


def test_remote_details_distinguish_review_requests_and_failed_checks(gh):
    _, pr, _ = gh
    pr["reviewRequests"] = dict(
        nodes=[dict(requestedReviewer=dict(login="kim")), dict(requestedReviewer=dict(slug="ops"))]
    )
    pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = dict(
        state="FAILURE",
        contexts=dict(totalCount=1, nodes=[dict(name="integration", conclusion="FAILURE")]),
    )
    status = gate.read(URL, HEAD)
    assert status.details == (
        "Review requested · kim",
        "Review requested · ops",
        "integration · FAILURE",
    )
    assert not status.ready and not status.approvals


@pytest.mark.parametrize("rows", [None, {}, [{}], [{"id": 4}], [{"id": None, "username": "bob"}]])
def test_gitlab_missing_reviewer_list_cannot_replace_anyone(rows, monkeypatch):
    assert gate.reviewer_list({"reviewers": rows}) == (None, ())
    assert gate.reviewer_list({"reviewers": []}) == ((), ())
    s = gate.Status(
        MR,
        "sam",
        "42",
        "open",
        "topic",
        HEAD,
        "main",
        BASE,
        "passed",
        "approved",
        (),
        (),
        False,
        False,
        author="sam",
    )
    monkeypatch.setattr(gate.gitlab, "merge_token", lambda *_: "token")
    monkeypatch.setattr(gate.gitlab, "_api", lambda *_a, **kw: pytest.fail("unexpected API call"))
    with pytest.raises(gate.GitHubError, match="unavailable"):
        gate.manage(s, ("bob",))


def test_reviewer_groups_and_dismissal_explanations(gh):
    from polyglot_ai.core.review.pr.publication import Policy

    _, pr, _ = gh
    pr.update(
        author=dict(login="me"),
        latestReviews=dict(
            nodes=[
                dict(
                    state="APPROVED",
                    commit=dict(oid=HEAD),
                    author=dict(login="alice", __typename="User"),
                )
            ]
        ),
        timelineItems=dict(
            nodes=[dict(review=dict(author=dict(login="bob")), dismissalMessage="Changes landed")]
        ),
    )
    s = gate.read(URL, HEAD)
    assert "Changes landed" in str(s.details)
    policy = Policy(latest=True, groups="sam, alice\nbob, jo")
    assert policy.missing_groups(s) == ["bob, jo"]
    assert "bob, jo" in policy.remote_problem(s)
    pr["latestReviews"]["nodes"].append(
        dict(state="APPROVED", commit=dict(oid=HEAD), author=dict(login="jo", __typename="User"))
    )
    assert not policy.remote_problem(gate.read(URL, HEAD))


def test_codeowners_link_uses_target_revision(gh, monkeypatch):
    s = gate.read(URL, HEAD)

    def graphql(host, query, variables, token):
        assert BASE + ":.github/CODEOWNERS" in query
        return {"repository": {"file0": {"__typename": "Blob"}}}

    monkeypatch.setattr(gate, "_graphql", graphql)
    assert gate.codeowners_url(s) == f"https://github.com/acme/demo/blob/{BASE}/.github/CODEOWNERS"


@pytest.mark.parametrize("case", ["ok", "repeated", "missing", "head", "base", "id", "failed"])
def test_all_github_approval_pages_are_bound_to_request(gh, monkeypatch, case):
    from polyglot_ai.core.review.pr.publication import Policy

    _, pr, writes = gh
    pr["author"] = dict(login="owner")
    pr["latestReviews"] = dict(nodes=[], pageInfo=dict(hasNextPage=True, endCursor="next"))
    original = gate._graphql

    def read_page(host, query, variables, token):
        if "after" not in variables:
            assert "endCursor" in query
            return original(host, query, variables, token)
        assert token == "session" and variables == dict(id="node", after="next")
        if case == "failed":
            raise gate.GitHubError("offline")
        nodes = [
            dict(
                state="APPROVED", commit=dict(oid=HEAD), author=dict(login=name, __typename="User")
            )
            for name in ("sam", "sam", "owner")
        ]
        page = dict(
            id="node",
            headRefOid=HEAD,
            baseRefOid=BASE,
            latestReviews=dict(nodes=nodes, pageInfo=dict(hasNextPage=False)),
        )
        if case == "repeated":
            page["latestReviews"]["pageInfo"] = pr["latestReviews"]["pageInfo"]
        if case == "missing":
            del page["latestReviews"]["pageInfo"]
        if case in ("head", "base", "id"):
            page[{"head": "headRefOid", "base": "baseRefOid", "id": "id"}[case]] = "different"
        return dict(node=page)

    monkeypatch.setattr(gate, "_graphql", read_page)
    if case == "ok":
        status = gate.read(URL, HEAD, token="session")
        assert status.current_by == ("sam",)
        assert not Policy(latest=True, groups="QA: sam").remote_problem(status)
    else:
        with pytest.raises(gate.GitHubError, match="all GitHub reviewer approvals"):
            gate.read(URL, HEAD, token="session")
    assert not writes


@pytest.mark.parametrize(
    "method,expected", [("project default", None), ("squash", True), ("preserve commits", False)]
)
@pytest.mark.parametrize("default", ["default_on", "default_off"])
def test_gitlab_squash_is_only_overridden_explicitly(monkeypatch, method, expected, default):
    mr = dict(
        id=55,
        web_url=MR,
        target_project_id=23,
        source_branch="topic",
        target_branch="main",
        user=dict(can_merge=True),
        state="opened",
        sha=HEAD,
        draft=False,
        has_conflicts=False,
        blocking_discussions_resolved=True,
        detailed_merge_status="mergeable",
        head_pipeline=dict(sha=HEAD, status="success"),
        merge_when_pipeline_succeeds=False,
        squash=default == "default_on",
    )
    writes = []

    def api(host, path, *, token, put=None):
        if put:
            writes.append(put)
            return dict(mr, state="merged")
        return {
            "user": {"username": "alice"},
            "demo": dict(id=23, squash_option=default),
            "main": dict(commit=dict(id=BASE)),
            "approvals": dict(approved=True),
            "42": mr,
        }[path.split("/")[-1].split("%2F")[-1]]

    monkeypatch.setattr(gate.gitlab, "_api", api)
    monkeypatch.setattr(gate.gitlab, "merge_token", lambda *_: "pinned")
    status = gate.read(MR, HEAD)
    assert status.methods[0] == "project default"
    assert ("squash" if mr["squash"] else "preserve commits") in status.method_description(
        "project default"
    )
    mr["squash"] = not mr["squash"]
    with pytest.raises(gate.GitHubError, match="changed"):
        gate.submit(status, method)
    mr["squash"] = not mr["squash"]
    assert gate.submit(status, method) == "merged"
    assert len(writes) == 1
    if expected is None:
        assert "squash" not in writes[0]
    else:
        assert writes[0]["squash"] is expected


@pytest.mark.parametrize("query", [gate._QUERY, gate._MORE_REVIEWS])
def test_only_people_with_write_access_approve_and_a_later_comment_keeps_it(query):
    # GitHub's latestReviews has strangers' approvals, and loses one to a later comment.
    asked = query.split("latestReviews:")
    assert len(asked) == 2 and asked[1].startswith("latestOpinionatedReviews(first:100")
    assert "writersOnly:true" in asked[1].split(")")[0]


def _gitlab(monkeypatch, approvals, **mr):
    from polyglot_ai.core.review.pr import gitlab

    data = {
        "user": dict(username="alice"),
        "demo": dict(id=23, squash_option="always"),
        "main": dict(commit=dict(id=BASE)),
        "approvals": approvals,
        "42": dict(
            id=42,
            web_url=MR,
            target_project_id=23,
            target_branch="main",
            source_branch="topic",
            sha=HEAD,
            state="opened",
            draft=False,
            user=dict(can_merge=True),
            has_conflicts=False,
            blocking_discussions_resolved=True,
            detailed_merge_status="mergeable",
            head_pipeline=dict(sha=HEAD, status="success"),
            merge_when_pipeline_succeeds=False,
        )
        | mr,
    }
    writes = []

    def api(host, path, *, token="", put=None):
        if put:
            writes.append(put)
            return dict(data["42"], merge_when_pipeline_succeeds=True)
        return data[path.split("/")[-1].split("%2F")[-1]]

    monkeypatch.setattr(gitlab, "_api", api)
    monkeypatch.setattr(gitlab, "merge_token", lambda *_: "pinned")
    return writes


@pytest.mark.parametrize(
    ("approvals", "ready"),
    [
        # Community Edition: nobody approved, and no rule can ask for it.
        (
            dict(user_has_approved=False, user_can_approve=True, approved=False, approved_by=[]),
            True,
        ),
        # Other editions always say how many are needed.
        (
            dict(
                user_has_approved=False,
                approved=False,
                approved_by=[],
                approvals_required=1,
                approvals_left=1,
            ),
            False,
        ),
        (dict(approved=False), False),
        ({}, False),
    ],
)
def test_gitlab_without_approval_rules_doesnt_wait_for_one(monkeypatch, approvals, ready):
    _gitlab(monkeypatch, approvals)
    status = gate.read(MR, HEAD)
    assert status.ready is ready and status.approvals == 0
    assert status.reviews == ("no requirement reported" if ready else "unconfirmed")


def test_gitlab_community_still_obeys_the_host(monkeypatch):
    _gitlab(
        monkeypatch,
        dict(user_has_approved=False, approved=False, approved_by=[]),
        detailed_merge_status="not_approved",
    )
    assert not gate.read(MR, HEAD).ready


def test_auto_merge_also_uses_the_name_older_gitlab_knows(monkeypatch):
    writes = _gitlab(
        monkeypatch,
        dict(approved=True),
        detailed_merge_status="ci_still_running",
        head_pipeline=dict(sha=HEAD, status="running"),
    )
    status = gate.read(MR, HEAD)
    assert gate.submit(status, "squash", auto=True) == "auto_merge"
    assert writes == [
        dict(sha=HEAD, auto_merge=True, merge_when_pipeline_succeeds=True, squash=True)
    ]


def test_verified_github_fork_identity(gh):
    _, pr, _ = gh
    pr["headRepository"] = {"nameWithOwner": "alice/demo"}
    assert gate.read(URL, HEAD).source_repo == "github.com/alice/demo"
    pr["headRepository"] = None
    assert gate.read(URL, HEAD).source_repo == ""


def test_verified_gitlab_fork_identity(monkeypatch):
    _gitlab(
        monkeypatch, dict(approved=True, approvals_left=0, approved_by=[]), source_project_id=71
    )
    original = gate.gitlab._api

    def api(host, path, **kw):
        if path == "projects/71":
            return dict(id=71, path_with_namespace="alice/demo")
        return original(host, path, **kw)

    monkeypatch.setattr(gate.gitlab, "_api", api)
    assert gate.read(MR, HEAD).source_repo == "gitlab.com/alice/demo"

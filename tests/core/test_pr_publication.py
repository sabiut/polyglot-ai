"""Publication snapshots use the source remote and the intended request target."""

from types import SimpleNamespace
import pytest
from polyglot_ai.core.review import loop_ship as ship
from polyglot_ai.core.review.pr import publication as pub
from polyglot_ai.core.review.pr.models import PullRequest, PrReview, State
from polyglot_ai.ui.panels.chat_merge import Card

HEAD = "a" * 40
URL = "https://github.com/org/app/pull/7"


def facts(host="github.com"):
    return ship.GitFacts(
        repo=True,
        branch="topic",
        remote="origin",
        remote_url=f"{host}:me/app.git",
        target_url=f"https://{host}/org/app.git",
        head=HEAD,
        gh=True,
        fork=True,
    )


@pytest.mark.parametrize(
    "change", ["account", "source", "target", "branch", "sha", "closed", "merged", "default"]
)
def test_discovered_pr_requires_same_source_account_and_target(monkeypatch, tmp_path, change):
    raw = dict(
        user={"login": "sam"},
        head=dict(sha=HEAD, ref="topic", repo=dict(full_name="me/app", default_branch="main")),
        base=dict(ref="stable"),
        state="open",
        merged=False,
        html_url=URL,
    )
    actor = {"login": "sam"}

    def api(args):
        if args[-1] == "user":
            return actor
        assert "repos/org/app/pulls?" in args[-1] and "me%3Atopic" in args[-1]
        return [raw]

    monkeypatch.setattr(pub.github, "_json", api)
    monkeypatch.setattr(pub.github, "_api", lambda *_: raw)
    monkeypatch.setattr(
        pub,
        "advertised",
        lambda root, remote, facts, **kw: (
            ("main", {"main": HEAD, "topic": HEAD})
            if remote == "origin"
            else ("stable", {"stable": HEAD})
        ),
    )
    monkeypatch.setattr(pub, "verify_fork", lambda *_: pub.Fork("sam", 1, 2))
    f = facts()
    p = pub.preview(tmp_path, f, ship.FORK)
    assert p.request.pair == (7, URL) and p.routes(f) == [ship.PUSH_PR, ship.COMMIT]
    p.validate(tmp_path, f, "topic")
    if change == "account":
        actor["login"] = raw["user"]["login"] = "other"
    if change == "source":
        raw["head"]["repo"]["full_name"] = "org/app"
    if change == "target":
        raw["base"]["ref"] = "release"
    if change == "branch":
        raw["head"]["ref"] = "other"
    if change == "sha":
        raw["head"]["sha"] = "c" * 40
    if change == "closed":
        raw["state"] = "closed"
    if change == "merged":
        raw["merged"] = True
    if change == "default":
        raw["head"]["repo"]["default_branch"] = "topic"
    with pytest.raises(ship.ShipError, match="Push unavailable"):
        p.validate(tmp_path, f, "topic")


def test_fork_creation_targets_upstream_explicitly(monkeypatch, tmp_path):
    monkeypatch.setattr(
        pub,
        "advertised",
        lambda root, remote, facts, **kw: (
            ("main", {"main": HEAD}) if remote == "origin" else ("stable", {"stable": HEAD})
        ),
    )
    monkeypatch.setattr(pub, "verify_fork", lambda *_: pub.Fork("sam", 1, 2))
    f = facts()
    p = pub.preview(tmp_path, f, ship.FORK)
    calls = []
    monkeypatch.setattr(pub.github, "posting_token", lambda *_: "pinned")
    monkeypatch.setattr(ship, "create_pr", lambda *args, **kw: calls.append((args, kw)) or URL)
    assert pub.create(tmp_path, p, "topic", "T", "body") == URL
    assert calls == [
        (
            (tmp_path, "stable", "me:topic", "T", "body"),
            dict(repository="github.com/org/app", token="pinned"),
        )
    ]


def test_gitlab_creation_uses_source_and_target_ids(monkeypatch, tmp_path):
    url = "https://gitlab.com/team/org/app/-/merge_requests/12"
    posts = []

    monkeypatch.setattr(pub.gitlab, "merge_token", lambda *_: "pinned")

    def api(host, path, *, post=None, token=""):
        assert token == "pinned"
        if path == "user":
            return {"username": "me"}
        if not post:
            assert path == "projects/team%2Forg%2Fapp"
            return {"id": 42}
        posts.append((path, post))
        return dict(
            source_branch="topic", target_branch="main", web_url=url, author={"username": "me"}
        )

    monkeypatch.setattr(pub.gitlab, "_api", api)
    view = pub.Preview(
        "gitlab.com/me/app", "gitlab.com/team/org/app", "main", HEAD, {}, (), lab=True, actor="me"
    )
    assert pub.create(tmp_path, view, "topic", "Title", "Description") == url
    assert posts == [
        (
            "projects/me%2Fapp/merge_requests",
            dict(
                source_branch="topic",
                target_branch="main",
                target_project_id=42,
                title="Title",
                description="Description",
            ),
        )
    ]


@pytest.mark.parametrize("gap", ["unseen", "partly", "hidden", "challenge"])
def test_incomplete_review_blocks_merge_and_auto_merge(gap):
    r = PrReview(
        "id",
        PullRequest("github.com", "org", "app", 7, URL, base="main"),
        "model",
        manifest=["app.py"],
        versions={"app.py": "version"},
        coverage=dict(
            sent=["app.py"], opened=[], earlier=[], partly=[], skipped=[], unseen=[], hidden=[]
        ),
        security=dict(unscanned=[], wanted=False),
        state=State.READY,
        freshness="current",
    )
    stub = SimpleNamespace(state=None, review=r, snapshot=SimpleNamespace(target="main"))
    assert not Card.local_problem(stub)
    if gap == "challenge":
        r.challenge_error = "timeout"
    else:
        r.coverage[gap] = ["app.py"]
    assert "Review incomplete" in Card.local_problem(stub)


def test_gitlab_cli_posts_json_without_body_in_arguments(monkeypatch):
    import json

    calls = []
    monkeypatch.setattr(pub.gitlab.shutil, "which", lambda _: "glab")

    def run(args, **opts):
        calls.append((args, opts["input"]))
        return SimpleNamespace(returncode=0, stdout=b'{"iid":7}')

    monkeypatch.setattr(pub.gitlab.subprocess, "run", run)
    data = dict(title="a title", description="private draft")
    assert pub.gitlab._api("gitlab.com", "projects/3/merge_requests", post=data) == {"iid": 7}
    args, payload = calls[0]
    assert "POST" in args and "private draft" not in str(args) and json.loads(payload) == data
    assert args[args.index("--header") + 1] == "Content-Type: application/json"


def test_gitlab_fallback_name_explicit_when_glab_missing(monkeypatch):
    from polyglot_ai.ui.panels.chat_loop_ship import action_label

    monkeypatch.setattr(pub.shutil, "which", lambda _: None)
    assert (
        action_label(
            ship.COMMIT_PR, None, False, SimpleNamespace(lab=True, target="gitlab.com/org/app")
        )
        == "Commit, push and continue on GitLab"
    )


@pytest.mark.parametrize("lab", [True, False])
def test_live_fork_identity_permissions_and_organization_creation(monkeypatch, tmp_path, lab):
    import json

    host = "gitlab.com" if lab else "github.com"
    source = host + "/me/app"
    target = host + "/org/app"
    parent = dict(id=2)
    perms = dict(push=True, project_access=dict(access_level=30))
    data = dict(
        id=1,
        fork=True,
        parent=parent,
        permissions=perms,
        owner=dict(type="Organization"),
        full_name="me/app",
        path_with_namespace="me/app",
        forked_from_project=parent,
    )
    base = dict(id=2, full_name="org/app", path_with_namespace="org/app")

    def api(path):
        if path == "user":
            return dict(login="sam", username="sam")
        return data if "me" in path else base

    monkeypatch.setattr(pub.github, "_json", lambda args: api(args[-1]))
    monkeypatch.setattr(pub.gitlab, "_api", lambda h, path: api(path))
    fork = pub.verify_fork(source, target, lab)
    assert fork == pub.Fork("sam", 1, 2, not lab)
    if not lab:

        def post(args, cwd, *, payload, token):
            assert token == "pinned" and "repos/org/app/pulls" in args
            assert json.loads(payload) == dict(
                head_repo="app", head="me:topic", base="main", title="t", body="b"
            )
            return json.dumps(
                dict(
                    html_url=URL,
                    user=dict(login="sam"),
                    head=dict(repo=dict(id=1), ref="topic"),
                    base=dict(repo=dict(id=2), ref="main"),
                )
            )

        monkeypatch.setattr(pub.github, "posting_token", lambda *_: "pinned")
        monkeypatch.setattr(pub.github, "_gh", post)
        p = pub.Preview(source, target, "main", HEAD, {}, [], fork=fork)
        assert pub.create(tmp_path, p, "topic", "t", "b") == URL
    parent["id"] = 3
    with pytest.raises(ship.ShipError):
        pub.verify_fork(source, target, lab)
    parent["id"] = 2
    perms.update(push=False, project_access=dict(access_level=20))
    with pytest.raises(ship.ShipError):
        pub.verify_fork(source, target, lab)


def test_missing_cli_unknown_only_for_published_feature(monkeypatch, tmp_path):
    from dataclasses import replace

    f = replace(facts(), gh=False, fork=False, target_url=facts().remote_url)
    tips = dict(main=HEAD, topic=HEAD)
    monkeypatch.setattr(pub, "advertised", lambda *_: ("main", tips))
    p = pub.preview(tmp_path, f, ship.TEAM)
    assert p.unknown and p.routes(f) == [ship.COMMIT, ship.COMMIT_PUSH]
    tips.pop("topic")
    assert not pub.preview(tmp_path, f, ship.TEAM).unknown


def test_project_policy_defaults_and_human_review():
    team = pub.Policy.for_mode(ship.TEAM, dict(direct=True, approval=True))
    assert not team.direct and team.ci
    assert pub.Policy.for_mode(ship.SOLO, None).direct
    assert not pub.Policy.for_mode(ship.FORK, dict(direct=True)).direct
    assert team.remote_problem(SimpleNamespace(ci="none reported", approvals=1))
    assert team.remote_problem(SimpleNamespace(ci="success", approvals=0, current_approvals=0))
    assert not team.remote_problem(SimpleNamespace(ci="success", approvals=1, current_approvals=1))


def test_partial_preference_never_waives_security(monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    r = PrReview(
        "id",
        PullRequest("github.com", "org", "app", 7, URL, base="main"),
        "model",
        manifest=["app.py"],
        versions={"app.py": "version"},
        coverage=dict(
            sent=["app.py"], opened=[], earlier=[], partly=[], skipped=[], unseen=[], hidden=[]
        ),
        security=dict(unscanned=[], wanted=False),
        state=State.READY,
        freshness="current",
    )
    r.coverage["partly"] = ["app.py"]
    stub = SimpleNamespace(
        panel=object(), state=None, review=r, snapshot=SimpleNamespace(target="main")
    )
    monkeypatch.setattr(ui, "policy", lambda _: pub.Policy(partial=True))
    assert not Card.local_problem(stub)
    r.security["scan_error"] = "failed"
    assert "incomplete scanning" in Card.local_problem(stub)


def test_unverified_default_disallows_direct_when_disabled(monkeypatch, tmp_path):
    from dataclasses import replace

    f = replace(facts(), fork=False, gh=False, branch="main")
    monkeypatch.setattr(pub, "advertised", lambda *_: ("", {"main": HEAD}))
    p = pub.preview(tmp_path, f, ship.SOLO)
    assert not p.allows_push("main", pub.Policy.for_mode(ship.SOLO, {"direct": False}))
    assert p.allows_push("main", pub.Policy.for_mode(ship.SOLO, {}))


@pytest.mark.parametrize("stage", ["before", "during", "response", "success"])
def test_verified_creation_requires_same_published_revision(tmp_path, monkeypatch, stage):
    from dataclasses import replace

    f = replace(facts(), fork=False)
    p = pub.Preview(
        "github.com/org/app",
        "github.com/org/app",
        "main",
        HEAD,
        {},
        (),
        source_default="main",
        actor="me",
    )
    tips = dict(main=HEAD, topic="b" * 40 if stage == "before" else HEAD)
    monkeypatch.setattr(ship, "verify_checkout", lambda *_: f)
    monkeypatch.setattr(pub, "advertised", lambda *_: ("main", tips))
    calls = []

    def create(*args, **kw):
        kw.pop("preflight")()
        assert kw.pop("expected") == HEAD
        calls.append(kw)
        if stage == "during":
            tips["topic"] = "b" * 40
        return URL

    def bind(url, head, src, branch):
        assert head == HEAD
        if stage == "response":
            raise ship.ShipError("Wrong revision")
        return pub.Request(url, head, src, branch, "me", "main")

    monkeypatch.setattr(pub, "create", create)
    monkeypatch.setattr(pub, "bind", bind)
    if stage == "success":
        assert pub.verified_create(tmp_path, f, p, "topic", HEAD, "title", "body", True) == URL
    else:
        with pytest.raises(ship.ShipError):
            pub.verified_create(tmp_path, f, p, "topic", HEAD, "title", "body", True)
    assert calls == ([] if stage == "before" else [dict(draft=True)])


def test_unrelated_repository_does_not_inherit_personal_preferences():
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    settings = {}
    panel = SimpleNamespace(
        _get_project_root=lambda: "local", _context_key=lambda _: "x.y", _setting=settings.get
    )
    settings[ui.mode_key(panel)] = ship.SOLO
    settings[ui.mode_key(panel) + ".policy.solo"] = dict(partial=True, method="rebase")
    personal = "github.com/me/repo"
    unknown, label = ui.remote_policy(panel, URL, personal)
    assert unknown.ci and unknown.latest and not unknown.partial and "strict" in label
    key = ui.repo_key("github.com/org/app")
    settings.update({key: "team", key + ".policy.team": {"method": "squash"}})
    repo, label = ui.remote_policy(panel, URL, personal)
    assert repo.method == "squash" and repo.ci and "org/app" in label


def test_gitlab_create_rejects_wrong_response_sha_and_sets_draft(monkeypatch, tmp_path):
    posts = []
    view = pub.Preview(
        "gitlab.com/org/app", "gitlab.com/org/app", "main", HEAD, {}, (), lab=True, actor="me"
    )

    monkeypatch.setattr(pub.gitlab, "merge_token", lambda *_: "pinned")

    def api(host, path, post=None, token=""):
        if path == "user":
            return {"username": "me"}
        if not post:
            return dict(id=4)
        posts.append(post)
        return dict(
            web_url="https://gitlab.com/org/app/-/merge_requests/7",
            author={"username": "me"},
            source_branch="topic",
            target_branch="main",
            sha="b" * 40,
        )

    monkeypatch.setattr(pub.gitlab, "_api", api)
    with pytest.raises(ship.ShipError, match="unconfirmed"):
        pub.create(tmp_path, view, "topic", "UI", "Details", draft=True, expected=HEAD)
    assert len(posts) == 1 and posts[0]["title"] == "Draft: UI"


@pytest.mark.parametrize("bound", [True, False])
def test_release_target_moves_independently_of_default(monkeypatch, tmp_path, bound):
    from dataclasses import replace

    f = replace(facts(), fork=False, target_url=facts().remote_url)
    tips = {"topic": HEAD, "main": HEAD, "release/2": HEAD}
    request = pub.Request(URL, HEAD, "github.com/org/app", "topic", "me", "release/2")
    monkeypatch.setattr(pub, "advertised", lambda *_: ("main", tips.copy()))
    monkeypatch.setattr(pub, "request_tip", lambda _: tips["release/2"])
    monkeypatch.setattr(pub, "discover", lambda *_: request)
    monkeypatch.setattr(pub, "bind", lambda *_: request)
    binding = dict(head=HEAD, remote=request.source, branch="topic") if bound else None
    p = pub.preview(tmp_path, f, ship.TEAM, binding, URL, dict(merge_base=HEAD))
    tips["main"] = "f" * 40
    p.validate(tmp_path, f, "topic", bound=bound)
    tips["release/2"] = "b" * 40
    with pytest.raises(ship.ShipError, match="target"):
        p.validate(tmp_path, f, "topic", bound=bound)


def test_account_change_on_creation_never_links_other_author(monkeypatch, tmp_path):
    from dataclasses import replace

    f = replace(facts(), fork=False)
    view = pub.Preview(
        "github.com/org/app",
        "github.com/org/app",
        "main",
        HEAD,
        {},
        (),
        source_default="main",
        actor="me",
    )
    monkeypatch.setattr(pub.github, "posting_token", lambda host, actor: "pinned-" + actor)
    monkeypatch.setattr(ship, "verify_checkout", lambda *_: None)
    monkeypatch.setattr(pub, "advertised", lambda *_: ("main", dict(main=HEAD, topic=HEAD)))
    seen = []
    monkeypatch.setattr(ship, "create_pr", lambda *a, **kw: seen.append(kw["token"]) or URL)
    monkeypatch.setattr(
        pub, "bind", lambda *_: pub.Request(URL, HEAD, view.source, "topic", "other", "main")
    )
    with pytest.raises(ship.ShipError, match="Inspect"):
        pub.verified_create(tmp_path, f, view, "topic", HEAD, "t", "b")
    assert seen == ["pinned-me"]


def test_gitlab_wrong_pinned_actor_cannot_write(monkeypatch, tmp_path):
    p = pub.Preview(
        "gitlab.com/org/app", "gitlab.com/org/app", "main", HEAD, {}, (), lab=True, actor="sam"
    )
    monkeypatch.setattr(pub.gitlab, "merge_token", lambda *_: "pinned")

    def api(host, path, *, token):
        assert token == "pinned" and path == "user"
        return {"username": "wrong"}

    monkeypatch.setattr(pub.gitlab, "_api", api)
    with pytest.raises(ship.ShipError, match="account changed"):
        pub.create(tmp_path, p, "topic", "title", "body")


def test_consistent_repository_policy_on_workflow_switch(monkeypatch):
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    settings = {}
    panel = SimpleNamespace(
        _get_project_root=lambda: "one",
        _context_key=lambda _: "x.one",
        _setting=settings.get,
        _save_setting=settings.__setitem__,
    )
    target = "github.com/org/app"
    monkeypatch.setattr(ui, "local_repository", lambda *_: target)
    key = ui.repo_key(target)
    settings[key] = ship.TEAM
    settings[key + ".policy.team"] = {"groups": "Backend: alice"}
    for mode in (ship.SOLO, ship.FORK, None, ship.TEAM):
        ui.set_project_mode(panel, mode)
        for repo in (target, "other", None):
            policy, _ = ui.remote_policy(panel, URL, repo or "")
            assert policy.ci and policy.latest and not policy.partial
            assert policy.groups == "Backend: alice"
        assert settings[key] == ship.TEAM
    settings[key + ".rules"] = dict(ci=False, latest=False, groups="Security: sam")
    ui.set_project_mode(panel, ship.TEAM)
    p, _ = ui.remote_policy(panel, URL, target)
    assert not p.ci and not p.latest and p.groups == "Security: sam"


def test_transfer_is_reported_and_never_silently_accepted(monkeypatch):
    responses = {
        "user": dict(login="sam"),
        "repos/me/app": dict(
            fork=True, permissions=dict(push=True), parent=dict(id=2), owner=dict(type="User")
        ),
        "repos/org/app": dict(id=2, full_name="other/app"),
    }
    monkeypatch.setattr(pub.github, "_json", lambda args: responses[args[-1]])
    with pytest.raises(ship.ShipError, match="renamed or transferred"):
        pub.verify_fork("github.com/me/app", "github.com/org/app", False)


@pytest.mark.parametrize(
    "host,override,lab",
    [
        ("code.example.org", "gitlab", True),
        ("gitlab.company.test", "github", False),
        ("gitlab.com", "automatic", True),
    ],
)
def test_provider_used_for_publication_fork_and_manual_link(
    tmp_path, monkeypatch, host, override, lab
):
    f = facts(host)
    seen = []
    monkeypatch.setattr(pub, "advertised", lambda *a, **kw: ("main", {"main": HEAD, "topic": HEAD}))
    monkeypatch.setattr(
        pub,
        "verify_fork",
        lambda src, target, provider: seen.append(provider) or pub.Fork("alice", 1, 2),
    )
    monkeypatch.setattr(pub, "discover", lambda *args: seen.append(args[-1]))
    monkeypatch.setattr(pub.shutil, "which", lambda cmd: cmd)
    p = pub.preview(tmp_path, f, ship.FORK, provider=override)
    assert p.lab is lab and seen == [lab, lab]
    url = ship.compare_url(f.remote_url, "main", "topic&x", lab=p.lab)
    assert ("merge_requests/new" in url) == lab and "topic%26x" in url


def test_named_group_approvals_and_reductions():
    from dataclasses import replace

    p = pub.Policy.for_mode(ship.TEAM, dict(groups="Backend: alice, @sam\nSecurity: kim"))
    status = SimpleNamespace(current_by=("backend", "KIM"), approved_by=("sam", "kim"))
    assert p.missing_groups(status) == ["Backend: alice, @sam"]
    assert not replace(p, latest=False).missing_groups(status)
    assert not replace(p, groups=p.groups + "\nOps: jo").relaxed_from(p)
    assert set(replace(p, groups="", ci=False, latest=False, partial=True).relaxed_from(p)) == {
        "Latest revision approval",
        "Remote CI",
        "Existing reviewer groups",
        "Independent human approval",
        "Complete review coverage",
    }


def test_manual_handoff_labels_are_explicit(monkeypatch, tmp_path):
    from dataclasses import replace
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    f = replace(facts(), fork=False, gh=False, target_url=facts().remote_url)
    monkeypatch.setattr(pub, "advertised", lambda *a: ("main", dict(main=HEAD)))
    p = pub.preview(tmp_path, f, ship.TEAM)
    assert p.manual and not p.account
    assert ui.action_label(ship.COMMIT_PR, None, True, p) == "Push and continue on GitHub"
    assert "continue on GitHub" in ui.action_label(ship.BRANCH_PR, None, False, p)


@pytest.mark.parametrize("lab", [False, True])
def test_signed_out_cli_allows_verified_git_and_manual_creation(tmp_path, monkeypatch, lab):
    from dataclasses import replace

    host = "code.example.org"
    f = replace(facts(host), branch="main", fork=False, target_url=facts(host).remote_url)
    monkeypatch.setattr(pub, "advertised", lambda *args: ("main", {"main": HEAD}))
    monkeypatch.setattr(pub.shutil, "which", lambda cmd: cmd)

    def signed_out(*a):
        raise pub.github.GitHubError("signed out")

    monkeypatch.setattr(pub.github, "_json", signed_out)
    monkeypatch.setattr(pub.gitlab, "_api", signed_out)
    provider = "gitlab" if lab else "github"
    preview = pub.preview(tmp_path, f, ship.SOLO, provider=provider)
    assert preview.manual and not preview.account and ship.COMMIT_PUSH in preview.routes(f)
    preview.validate(tmp_path, f, "main")
    preview.validate(tmp_path, f, "feature", new=True)
    topic = replace(f, branch="feature")
    p = pub.preview(tmp_path, topic, ship.TEAM, provider=provider)
    assert p.manual and ship.COMMIT_PR in p.routes(topic)
    p.validate(tmp_path, topic, "feature")
    monkeypatch.setattr(
        pub, "advertised", lambda *a, **kw: ("main", {"main": HEAD, "feature": HEAD})
    )
    with pytest.raises(ship.ShipError):
        pub.preview(tmp_path, topic, ship.TEAM, provider=provider)
    with pytest.raises(ship.ShipError):
        pub.preview(tmp_path, facts(host), ship.FORK, provider=provider)


def test_recovery_compares_only_published_destination_and_identity():
    from dataclasses import replace

    p = pub.Preview(
        "github.com/me/app",
        "github.com/org/app",
        "main",
        HEAD,
        {"topic": HEAD, "other": HEAD},
        (),
        source_default="main",
        target_tip=HEAD,
        actor="me",
    )
    assert p.matches_recovery(replace(p, tips={"topic": HEAD, "new": "b" * 40}), "topic")
    for changes in [
        dict(actor="other"),
        dict(target_tip="c" * 40),
        dict(tips={"topic": "b" * 40}),
        dict(tips={}),
        dict(default="release"),
        dict(lab=True),
        dict(target="other"),
        dict(fork=pub.Fork("me", 1, 2)),
    ]:
        assert not p.matches_recovery(replace(p, **changes), "topic")


def test_gitlab_revision_evidence_precedes_group_instructions():
    from dataclasses import replace

    p = pub.Policy.for_mode(ship.TEAM, dict(groups="QA: sam"))
    status = SimpleNamespace(
        url="https://code.example.org/team/app/-/merge_requests/1",
        ci="passed",
        approved_by=("sam",),
        current_by=(),
        current_approvals=0,
        approvals=1,
    )
    message = p.remote_problem(status)
    assert "sam" in message and "cannot verify" in message and "Approval needed" not in message
    assert "All groups have recorded approvals" in message
    other = replace(p, groups="QA: sam\nBackend: jo")
    assert "No recorded approval from · Backend: jo" in other.remote_problem(status)
    assert not replace(p, latest=False).remote_problem(status)


def test_ask_first_preferences_only_seed_unconfigured_workflows():
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    settings = {}
    panel = SimpleNamespace(
        _get_project_root=lambda: "repo",
        _context_key=lambda root: "ctx.repo",
        _setting=settings.get,
        _save_setting=settings.__setitem__,
    )
    key = ui.mode_key(panel)
    settings[key + ".policy.None"] = dict(
        prefix="[foo]", cleanup=False, include_body=False, direct=False
    )
    for mode in (ship.TEAM, ship.FORK, ship.SOLO):
        ui.set_project_mode(panel, mode)
        p = ui.policy(panel)
        assert p.prefix == "[foo]" and not p.cleanup and not p.include_body
        assert p.direct == (mode == ship.SOLO)
    settings[key + ".policy.team"] = dict(prefix="team", cleanup=True)
    assert ui.policy(panel, ship.TEAM).prefix == "team" and ui.policy(panel, ship.TEAM).cleanup


@pytest.mark.parametrize(
    "bad",
    [
        "missing",
        "skipped",
        "paths",
        "truncated",
        "security",
        "wanted",
        "unscanned",
        "unfinished",
        "state",
    ],
)
def test_saved_review_needs_positive_evidence_even_with_partial_enabled(bad):
    review = PrReview(
        "id",
        PullRequest("github.com", "org", "app", 7, URL, base="main"),
        "model",
        manifest=["file.py"],
        versions={"file.py": "v"},
        coverage=dict(
            sent=["file.py"], opened=[], earlier=[], partly=[], skipped=[], unseen=[], hidden=[]
        ),
        security=dict(unscanned=[], wanted=False),
        state=State.READY,
        freshness="current",
    )
    if bad == "missing":
        review.coverage = {}
    elif bad == "skipped":
        review.coverage["skipped"] = [{}]
    elif bad == "truncated":
        review.manifest.append("extra.py")
        review.pr.files = 2
    elif bad == "paths":
        review.versions["extra.py"] = "v"
    elif bad == "security":
        review.security = {}
    elif bad == "unfinished":
        review.security["wanted"] = True
    elif bad == "state":
        review.state = State.REVIEWING
    else:
        del review.security[bad]
    stub = SimpleNamespace(
        state=None,
        review=PrReview.from_json(review.to_json()),
        snapshot=SimpleNamespace(target="main"),
    )
    assert "Review again" in Card.local_problem(stub, pub.Policy(partial=True))


@pytest.mark.parametrize(
    "suffix", [":8443/team/app.git", "/team/app.git?access=private", "/team/app.git#private"]
)
def test_unidentified_provider_requires_explicit_push_risk(monkeypatch, tmp_path, suffix):
    from dataclasses import replace

    url = "https://code.example.org" + suffix
    f = replace(facts(), fork=False, remote_url=url, target_url=url)
    refs = {"main": HEAD, "topic": HEAD}
    monkeypatch.setattr(pub, "advertised", lambda *_: ("main", refs))
    monkeypatch.setattr(pub, "discover", lambda *_: pytest.fail("unknown host"))
    preview = pub.preview(tmp_path, f, ship.TEAM)
    assert not preview.discovery_checked and preview.unknown
    assert not preview.target and not preview.source and url not in repr(preview)
    assert preview.routes(f) == [ship.COMMIT, ship.COMMIT_PUSH]
    with pytest.raises(pub.Error, match="destination"):
        pub.create(tmp_path, preview, "topic", "title", "body")
    refs.pop("topic")
    fresh = pub.preview(tmp_path, f, ship.TEAM)
    assert not fresh.discovery_checked and not fresh.unknown
    assert ship.COMMIT_PR not in fresh.routes(f)


def test_checked_empty_discovery_is_distinct_from_unknown(monkeypatch, tmp_path):
    from dataclasses import replace

    f = replace(facts(), fork=False, target_url=facts().remote_url)
    monkeypatch.setattr(pub, "advertised", lambda *_: ("main", dict(main=HEAD, topic=HEAD)))
    monkeypatch.setattr(pub, "current_actor", lambda *_: "me")
    monkeypatch.setattr(pub, "discover", lambda *_: None)
    preview = pub.preview(tmp_path, f, ship.TEAM)
    assert preview.discovery_checked and not preview.unknown and ship.COMMIT_PR in preview.routes(f)


def test_another_git_host_keeps_the_acknowledged_push_when_gh_is_installed(monkeypatch, tmp_path):
    from dataclasses import replace

    url = "https://bitbucket.org/me/app.git"
    f = replace(facts(), fork=False, remote_url=url, target_url=url)
    refs = {"main": HEAD, "topic": HEAD}
    monkeypatch.setattr(pub, "advertised", lambda *_: ("main", refs))
    monkeypatch.setattr(pub, "discover", lambda *_: pytest.fail("gh doesn't know this host"))

    def signed_out(*_):
        raise pub.Error("Cannot verify the publishing account.")

    monkeypatch.setattr(pub, "current_actor", signed_out)
    preview = pub.preview(tmp_path, f, ship.TEAM)
    assert preview.unknown and preview.routes(f) == [ship.COMMIT, ship.COMMIT_PUSH]
    preview.validate(tmp_path, f, "topic")
    # A GitHub Enterprise server that gh is signed in to is looked up as before.
    url = "https://enterprise.example.org/me/app.git"
    f = replace(f, remote_url=url, target_url=url)
    monkeypatch.setattr(pub, "current_actor", lambda *_: "me")
    monkeypatch.setattr(pub, "discover", lambda *_: None)
    assert pub.preview(tmp_path, f, ship.TEAM).discovery_checked


@pytest.mark.parametrize("mode", [None, ship.TEAM])
def test_an_empty_remote_says_what_to_do(monkeypatch, tmp_path, mode):
    from dataclasses import replace

    f = replace(facts(), fork=False, branch="main")
    monkeypatch.setattr(pub, "advertised", lambda *_: ("", {}))
    with pytest.raises(pub.EmptyRemote, match="Push its first branch"):
        pub.preview(tmp_path, f, mode)


@pytest.mark.parametrize("host", ["bitbucket.org", "codeberg.org", "custom.example.org"])
@pytest.mark.parametrize("gh", [True, False])
def test_git_only_unverified_host_never_offers_github_handoff(tmp_path, monkeypatch, host, gh):
    from dataclasses import replace
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    url = f"https://{host}/me/app.git"
    f = replace(facts(), fork=False, gh=gh, remote_url=url, target_url=url, branch="main")
    refs = {"main": HEAD}
    monkeypatch.setattr(pub, "advertised", lambda *_: ("main", refs))

    def login(*args):
        assert gh and host == "custom.example.org"
        raise pub.Error("Not verified")

    monkeypatch.setattr(pub, "current_actor", login)
    monkeypatch.setattr(pub, "discover", lambda *args: pytest.fail("No provider discovery"))
    p = pub.preview(tmp_path, f, ship.TEAM)
    assert not p.source and not p.target and not p.manual
    assert ui.action_label(ship.BRANCH_PR, None, False, p) == "New branch and push"
    p.validate(tmp_path, f, "topic", new=True)
    refs["topic"] = HEAD
    topic = replace(f, branch="topic")
    p = pub.preview(tmp_path, topic, ship.TEAM)
    assert p.unknown and p.routes(topic) == [ship.COMMIT, ship.COMMIT_PUSH]
    p.validate(tmp_path, topic, "topic")


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_explicit_enterprise_host_without_cli_keeps_manual_handoff(tmp_path, monkeypatch, provider):
    from dataclasses import replace

    f = facts("code.example.org")
    f = replace(f, fork=False, gh=False, target_url=f.remote_url)
    monkeypatch.setattr(pub.shutil, "which", lambda *_: None)
    monkeypatch.setattr(pub, "advertised", lambda *_: ("main", {"main": HEAD}))
    p = pub.preview(tmp_path, f, ship.TEAM, provider=provider)
    assert p.manual and p.lab == (provider == "gitlab")
    assert ship.COMMIT_PR in p.routes(f)

"""No network, credentials or Docker daemon required."""

from dataclasses import replace
import io
import json
import subprocess
import tarfile
from types import SimpleNamespace

import pytest

from polyglot_ai.core.review import loop_ship
from polyglot_ai.core.review.pr import github, gitlab, posting, snapshot, workspace
from polyglot_ai.core.review.pr.models import PrFinding, PrReview, PullRequest, Quote, State
from tests.core.test_pr_review import Origin, git


def ready():
    pr = PullRequest(
        "github.com",
        "team",
        "tool",
        7,
        "https://github.com/team/tool/pull/7",
        author="sam",
        base="main",
        branch="work",
        head="a" * 40,
        merge_base="b" * 40,
    )
    finding = PrFinding("F1", "high", "a.py", 5, "Off by one", quote=Quote.FOUND, ticked=True)
    return PrReview(
        "id",
        pr,
        "model",
        state=State.READY,
        findings=[finding],
        freshness="current",
        manifest=["a.py"],
        versions={"a.py": "v"},
        coverage=dict(
            sent=["a.py"], opened=[], earlier=[], unseen=[], partly=[], skipped=[], hidden=[]
        ),
        security=dict(unscanned=[], wanted=False),
    )


def _data():
    review = ready()
    data = SimpleNamespace(
        review=review,
        login="jane",
        reviews=[],
        posts=[],
        fresh="current",
        raw={
            "state": "open",
            "head": {
                "sha": review.pr.head,
                "ref": "work",
                "repo": {"full_name": "team/tool", "default_branch": "main"},
            },
            "base": {"ref": "main"},
            "user": {"login": "sam"},
        },
    )

    return data


@pytest.fixture
def api(monkeypatch):
    return mock_github(monkeypatch)


def mock_github(monkeypatch):
    data = _data()

    def get(pr, path):
        if "/reviews?" in path:
            return data.reviews
        if "/files?" in path:
            return [{"filename": "a.py", "patch": "@@ -3,2 +4,2 @@\n context\n-old\n+new"}]
        assert path == "pulls/7"
        return data.raw

    monkeypatch.setattr(github, "posting_token", lambda host, login: "fixture")
    monkeypatch.setattr(github, "_api", get)
    monkeypatch.setattr(github, "_json", lambda args: {"login": data.login})
    monkeypatch.setattr(github, "freshness", lambda pr: (data.fresh, ""))
    monkeypatch.setattr(
        github, "submit_review", lambda pr, payload, *, token: data.posts.append(payload) or 15
    )
    return data


def test_exact_review_one_post_both_sides_and_fallback(api, tmp_path):
    r = api.review
    r.findings.extend(
        [
            PrFinding(
                "F2",
                "medium",
                "a.py",
                4,
                "Removed",
                side="before",
                quote=Quote.MOVED,
                ticked=True,
                edited="Restore",
            ),
            PrFinding(
                "F3",
                "low",
                "a.py",
                4,
                "Context",
                ticked=True,
                quote=Quote.FOUND,
                edited="Please explain",
            ),
            PrFinding("F4", "low", "a.py", 5, "Unverified", ticked=True),
            PrFinding("F5", "high", "a.py", 5, "Excluded"),
        ]
    )
    preview = posting.prepare(r)
    assert not api.posts and preview.events[0] == "COMMENT"
    assert [(p, s, n) for p, s, n, _ in preview.comments] == [
        ("a.py", "RIGHT", 5),
        ("a.py", "LEFT", 4),
    ]
    assert "Please explain" in preview.body and "a.py:4" in preview.body
    assert "Unverified" in preview.body and "Excluded" not in preview.text()
    assert posting.submit(r, preview, "REQUEST_CHANGES", tmp_path) == 15
    assert api.posts == [preview.payload("REQUEST_CHANGES")]
    assert api.posts[0]["commit_id"] == r.pr.head
    with pytest.raises(github.GitHubError, match="already attempted"):
        posting.submit(r, preview, "COMMENT", tmp_path)
    assert len(api.posts) == 1


@pytest.mark.parametrize(
    "change", ["actor", "draft", "selection", "checks", "closed", "head", "unknown", "stale", "url"]
)
def test_revalidate_before_write(api, tmp_path, change):
    r = api.review
    r.pr.checks = [dict(name="tests", result="passed")]
    preview = posting.prepare(r)
    if change == "actor":
        api.login = "other"
    elif change == "draft":
        api.raw["draft"] = True
    elif change == "selection":
        r.findings[0].edited = "new"
    elif change == "checks":
        r.pr.checks[0]["name"] = "lint"
    elif change == "closed":
        api.raw["state"] = "closed"
    elif change == "head":
        api.raw["head"]["sha"] = "c" * 40
    elif change == "url":
        r.pr.url = "https://github.com/team/tool/pull/22"
    else:
        api.fresh = change
    with pytest.raises(github.GitHubError):
        posting.submit(r, preview, "APPROVE", tmp_path)
    assert not api.posts


def test_own_pr_and_empty_selection(api):
    api.login = "sam"
    assert posting.prepare(api.review).events == ("COMMENT",)
    with pytest.raises(github.GitHubError):
        posting.prepare(api.review).payload("APPROVE")
    api.review.findings[0].ticked = False
    with pytest.raises(github.GitHubError):
        posting.prepare(api.review)
    api.review.findings = []
    assert "No findings" in posting.prepare(api.review).text()


@pytest.mark.parametrize("delivered", [True, False])
def test_lost_receipt_never_reposts(api, monkeypatch, tmp_path, delivered):
    def lost(pr, payload, *, token):
        api.posts.append(payload)
        if delivered:
            api.reviews.append(
                dict(
                    user=dict(login=api.login),
                    id=92,
                    state="COMMENTED",
                    commit_id=pr.head,
                    body=payload["body"],
                )
            )
        raise github.GitHubError("timeout")

    monkeypatch.setattr(github, "submit_review", lost)
    preview = posting.prepare(api.review)

    def submit():
        return posting.submit(api.review, preview, "COMMENT", tmp_path)

    if delivered:
        assert submit() == 92
    else:
        with pytest.raises(github.GitHubError, match="uncertain"):
            submit()
    with pytest.raises(github.GitHubError):
        submit()
    assert len(api.posts) == 1


def test_post_json_via_stdin(monkeypatch):
    def run(args, **kwargs):
        assert args[-3:] == ["repos/team/tool/pulls/7/reviews", "--input", "-"]
        assert "POST" in args and json.loads(kwargs["input"]) == {"body": "example"}
        return subprocess.CompletedProcess(args, 0, b'{"id":3}', b"")

    monkeypatch.setattr(github.shutil, "which", lambda _: "gh")
    monkeypatch.setattr(subprocess, "run", run)
    assert github.submit_review(ready().pr, {"body": "example"}, token="fixture") == 3


def test_fix_requires_author_clean_exact_checkout(api, monkeypatch, tmp_path):
    facts = loop_ship.GitFacts(
        True,
        branch="work",
        head=api.review.pr.head,
        remote_url="github.com:team/tool.git",
        remote_id="a" * 64,
    )
    monkeypatch.setattr(loop_ship, "read_facts", lambda root: facts)
    monkeypatch.setattr(loop_ship, "_git", lambda *args: "")

    def target():
        return workspace.fix_target(api.review, tmp_path)

    with pytest.raises(github.GitHubError):
        target()
    api.login = "sam"
    assert target()[1] == "work"
    for key, value in (
        ("branch", "main"),
        ("head", "new"),
        ("remote_url", "github.com:other/tool.git"),
        ("busy", "merge"),
        ("default", "work"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(loop_ship, "read_facts", lambda root: replace(facts, **{key: value}))
            with pytest.raises(github.GitHubError):
                target()
    monkeypatch.setattr(loop_ship, "_git", lambda *args: "?? file")
    with pytest.raises(github.GitHubError):
        target()


def test_search_and_container_use_filtered_files(tmp_path):
    for name in (".env", ".env.example", "foo.py", ".private/file"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("def Thing():\n    pass\n")
    index = workspace.SearchIndex.build(tmp_path)
    assert "foo.py:1" in index.search("thing")
    assert "1 matching" in index.search("THING")
    assert "0 matching" in index.search("hin")
    with tarfile.open(fileobj=io.BytesIO(workspace.archive(tmp_path))) as tar:
        assert tar.getnames() == ["foo.py"]


@pytest.mark.parametrize("omitted", [0, 3])
def test_isolated_command(monkeypatch, tmp_path, omitted):
    class Process:
        def __init__(self, cmd, **kwargs):
            assert {
                "--network=none",
                "--pull=never",
                "--read-only",
                "--cap-drop=ALL",
                "--user=65534:65534",
            } <= set(cmd)
            assert not {"-v", "--mount"} & set(cmd)
            assert cmd[cmd.index("-w") + 1] == "/work"
            assert any(
                arg.startswith("--tmpfs=/work:") and ",exec," in arg and "nosuid,nodev" in arg
                for arg in cmd
            )
            assert any(arg.startswith("--tmpfs=/tmp:") and ",noexec," in arg for arg in cmd)
            assert cmd[-3:] == ["python", "-m", "unittest"]
            self.stdout = io.BytesIO(b"x" * 100000)
            self.returncode = 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stdout.close()

        def wait(self, timeout):
            assert timeout == 120

    monkeypatch.setattr(workspace, "_docker", lambda: ["docker"])
    monkeypatch.setattr(subprocess, "Popen", Process)
    (tmp_path / "fixture.py").write_text("password = [SECRET_REDACTED]")
    (tmp_path / "settings.ini").write_text("API_KEY=testing_only_12345678")
    result = workspace.run_tests(
        tmp_path,
        "sha256:" + "1" * 64,
        "python -m unittest",
        revision=SimpleNamespace(
            executables=set(), total_files=2 + omitted, transformed={"fixture.py"}
        ),
    )
    assert ("3 files omitted" in result) == bool(omitted)
    assert "modified content" in result and "settings.ini" in result and "fixture.py" in result
    assert "testing_only_" not in result
    assert "exit code 1" in result and "truncated" in result and len(result) < 66000


def test_gitlab_nested_project_pipeline_and_real_snapshot(monkeypatch, tmp_path):
    origin = Origin(tmp_path / "repo")
    origin.branch()
    origin.write("a.py", "def example(): pass\n")
    head = origin.commit()
    git(origin.root, "update-ref", "refs/merge-requests/7/head", head)
    url = "https://gitlab.com/team/sub/tool/-/merge_requests/7"
    data = dict(
        web_url=url,
        author=dict(username="sam"),
        state="opened",
        sha=head,
        diff_refs=dict(head_sha=head, base_sha=git(origin.root, "rev-parse", "main")),
        target_branch="main",
        source_branch="feature",
        head_pipeline=dict(sha=head, status="success"),
    )

    def get(host, path):
        assert path.startswith("projects/team%2Fsub%2Ftool/merge_requests/7")
        return [dict(body="hello")] if "notes" in path else data

    monkeypatch.setattr(gitlab, "_api", get)
    pr = gitlab.describe(url, None)
    assert (
        pr.provider == "gitlab" and pr.count("passed") == 1 and pr.discussion[0]["text"] == "hello"
    )
    review = PrReview("id", pr, "m", state=State.READY)
    assert PrReview.from_json(review.to_json()).pr.service == "GitLab"
    with pytest.raises(github.GitHubError):
        posting.prepare(review)
    copy = snapshot.fetch(
        pr, tmp_path / "copy", key=b"1" * 32, url=origin.root.as_uri(), protocol="file"
    )
    try:
        assert copy.after_text("a.py") == "def example(): pass\n"
    finally:
        copy.close()
    data["head_pipeline"]["sha"] = "old"
    assert gitlab.freshness(pr)[0] == "current" and pr.count("outdated") == 1
    data["sha"] = data["diff_refs"]["head_sha"] = "d" * 40
    assert gitlab.freshness(pr)[0] == "stale"


def test_no_remote_docker_upload(monkeypatch):
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "ssh://otherhost")
    with pytest.raises(github.GitHubError, match="local Docker"):
        workspace._docker()


def test_gitlab_listing_and_host_specific_login(monkeypatch, tmp_path):
    facts = loop_ship.GitFacts(True, remote_url="gitlab.com:org/sub/repo.git")
    monkeypatch.setattr(loop_ship, "read_facts", lambda root: facts)
    url = "https://gitlab.com/org/sub/repo/-/merge_requests/8"
    row = dict(iid=8, web_url=url, title="A", author={"username": "sam"}, target_branch="main")
    monkeypatch.setattr(
        gitlab, "_api", lambda host, path: [row, dict(row, web_url=url.replace("org", "other"))]
    )
    assert [r["url"] for r in gitlab.list_open(tmp_path)] == [url]
    assert gitlab._location("!8", tmp_path) == gitlab.parse_link(url)
    # A remote or link typed with other capitals still names the same project.
    other = replace(facts, remote_url="gitlab.com:Org/Sub/Repo.git")
    monkeypatch.setattr(loop_ship, "read_facts", lambda root: other)
    assert [r["url"] for r in gitlab.list_open(tmp_path)] == [url]
    refs = dict(head_sha="a" * 40, base_sha="b" * 40)
    data = dict(row, sha="a" * 40, diff_refs=refs, source_branch="b", state="opened")
    monkeypatch.setattr(gitlab, "_api", lambda host, path: data)
    pr = gitlab._read(*gitlab.parse_link(url.replace("org/sub", "Org/Sub")))
    assert (pr.owner, pr.repo) == ("org/sub", "repo")
    data["web_url"] = url.replace("org", "other")
    with pytest.raises(github.GitHubError):
        gitlab._read(*gitlab.parse_link(url))
    assert "GITLAB_TOKEN" not in gitlab.environment({"GITLAB_TOKEN": "sensitive"})


def test_posted_receipt_survives_reopen(api):
    api.review.posted_id = 18
    reopened = PrReview.from_json(api.review.to_json())
    with pytest.raises(github.GitHubError, match="Already posted"):
        posting.prepare(reopened)


def test_workspace_discards_snapshot_after_error(tmp_path, monkeypatch):
    closed = []
    monkeypatch.setattr(
        snapshot,
        "fetch",
        lambda *args, **kw: SimpleNamespace(root=tmp_path, close=lambda: closed.append(True)),
    )

    def broken(*args, **kw):
        raise github.GitHubError("test failed")

    monkeypatch.setattr(workspace, "run_tests", broken)
    with pytest.raises(github.GitHubError):
        workspace.inspect_revision(ready(), tmp_path, "image", "command")
    assert closed == [True]


def test_switch_after_last_metadata_read_stops_submission(monkeypatch, tmp_path):
    data = _data()
    # Use the actual CLI adapter for the account check, but no live account.
    active = ["jane"]
    posted = []

    def gh(args, cwd, *, payload=None, token=""):
        if args[0] == "auth":
            return active[0]
        if args[-1] == "user":
            return json.dumps(dict(login=token or active[0]))
        if payload:
            posted.append(token)
            return '{"id":45}'
        if args[-1].endswith("pulls/7"):
            return json.dumps(data.raw)
        return "[]"

    monkeypatch.setattr(github, "_gh", gh)
    monkeypatch.setattr(github, "freshness", lambda pr: ("current", ""))
    preview = posting.prepare(data.review)

    def switched(pr):
        active[0] = "bob"
        return "current", ""

    monkeypatch.setattr(github, "freshness", switched)
    with pytest.raises(github.GitHubError, match="account changed"):
        posting.submit(data.review, preview, "COMMENT", tmp_path)
    assert not posted and not list(tmp_path.iterdir())


def test_credential_pinned_across_last_check_and_post(monkeypatch):
    monkeypatch.setattr(github.shutil, "which", lambda name: "gh")

    def run(args, **kwargs):
        if args[1] == "auth":
            return subprocess.CompletedProcess(args, 0, b"ephemeral\n", b"")
        assert kwargs["env"]["GH_TOKEN"] == kwargs["env"]["GH_ENTERPRISE_TOKEN"] == "ephemeral"
        assert "ephemeral" not in str(args) and "ephemeral" not in str(kwargs["input"])
        if args[-1] == "user":
            monkeypatch.setenv("GH_TOKEN", "different")
            return subprocess.CompletedProcess(args, 0, b'{"login":"jane"}', b"")
        return subprocess.CompletedProcess(args, 0, b'{"id":3}', b"")

    monkeypatch.setattr(subprocess, "run", run)
    token = github.posting_token("github.com", "jane")
    assert github.submit_review(ready().pr, {}, token=token) == 3


@pytest.mark.parametrize("change", ["branch", "detached", "commit", "remote", "fetch_remote"])
def test_fix_checkout_after_restart(tmp_path, change):
    from polyglot_ai.core.review.loop import LoopConfig, LoopState

    origin = Origin(tmp_path / "repo")
    root = origin.root
    origin.branch()
    git(root, "remote", "add", "origin", "https://github.com/team/tool.git")
    head = git(root, "rev-parse", "HEAD")
    state = LoopState(LoopConfig(), "fix")
    state.pr_checkout = workspace.check_checkout(root, "feature", head, "github.com/team/tool")
    saved = LoopState.from_json(state.to_json())
    origin.write("app.py", "builder changes")
    assert not workspace.checkout_problem(root, saved.pr_checkout)
    if change == "branch":
        git(root, "checkout", "main")
    elif change == "detached":
        git(root, "checkout", "--detach")
    elif change == "commit":
        origin.commit()
    elif change == "remote":
        git(root, "remote", "set-url", "origin", "https://github.com/team/other.git")
    else:
        git(root, "remote", "set-url", "--push", "origin", "https://github.com/team/tool.git")
        git(root, "remote", "set-url", "origin", "https://github.com/team/other.git")
    assert workspace.checkout_problem(root, saved.pr_checkout)


def _ssh_fix(tmp_path, monkeypatch):
    origin = Origin(tmp_path / "repo")
    origin.branch()
    url = "git@github.com:team/tool.git"
    git(origin.root, "remote", "add", "origin", url)
    endpoint = [("github.com", "git", "22")]
    monkeypatch.setattr(loop_ship, "_ssh_host", lambda *_, **kwargs: endpoint[0])
    return origin.root, git(origin.root, "rev-parse", "HEAD"), url, endpoint


def test_an_ssh_loop_saved_by_0_18_56_resumes(tmp_path, monkeypatch):
    import hashlib

    root, head, url, endpoint = _ssh_fix(tmp_path, monkeypatch)
    old = dict(
        branch="feature",
        head=head,
        remote="github.com/team/tool",
        remote_id=hashlib.sha256(f"{url}\0{url}".encode()).hexdigest(),
    )
    legacy = old.copy()
    endpoint[0] = None
    assert loop_ship.SSH_UNREAD in workspace.checkout_problem(root, old)
    assert old == legacy
    endpoint[0] = ("github.com", "git", "22")
    assert not workspace.checkout_problem(root, old)
    new = workspace.check_checkout(root, "feature", head, "github.com/team/tool")
    assert old == new and old != legacy
    restored = json.loads(json.dumps(old))
    endpoint[0] = ("github.com", "git", "2222")
    assert "Restore the original" in workspace.checkout_problem(root, new)
    assert "Restore the original" in workspace.checkout_problem(root, restored)
    git(root, "remote", "set-url", "origin", "git@github.com:team/other.git")
    assert "Restore the original" in workspace.checkout_problem(root, legacy)
    assert "Restore the original" in workspace.checkout_problem(root, old)


def test_unread_ssh_settings_arent_a_changed_remote(tmp_path, monkeypatch):
    root, head, _url, endpoint = _ssh_fix(tmp_path, monkeypatch)
    saved = workspace.check_checkout(root, "feature", head, "github.com/team/tool")
    endpoint[0] = None
    problem = workspace.checkout_problem(root, saved)
    assert loop_ship.SSH_UNREAD in problem and "Restore" not in problem
    endpoint[0] = ("github.com", "git", "22")
    assert not workspace.checkout_problem(root, saved)


def test_only_repo_root_accepted_for_fixes(tmp_path):
    origin = Origin(tmp_path / "repo")
    origin.branch()
    origin.write("frontend/file", "frontend")
    origin.write("backend/file", "backend")
    head = origin.commit()
    git(origin.root, "remote", "add", "origin", "https://github.com/team/tool.git")
    with pytest.raises(github.GitHubError, match="repository root"):
        workspace.check_checkout(origin.root / "frontend", "feature", head, "github.com/team/tool")


@pytest.mark.parametrize(
    "status,sha,expected",
    [
        ("success", "old", "outdated"),
        ("failed", "old", "outdated"),
        ("running", "old", "outdated"),
        ("success", "current", "passed"),
        ("failed", "current", "failed"),
        ("pending", "current", "running"),
        ("success", None, "unavailable"),
        ("manual", "current", "unavailable"),
        (None, None, "unavailable"),
    ],
)
def test_gitlab_pipeline_is_revision_specific(status, sha, expected):
    from polyglot_ai.core.review.pr import report

    review = ready()
    review.findings = []
    review.pr.provider = "gitlab"
    review.pr.checks = gitlab._checks(
        {"sha": "current", "head_pipeline": {"sha": sha, "status": status} if status else None}
    )
    assert expected in report.checks_summary(review)
    assert (review.suggestion()[0] == "No problems found") == (expected == "passed")


def test_snapshot_coverage_and_git_modes(tmp_path):
    origin = Origin(tmp_path / "repo")
    origin.write("large.py", "x" * (snapshot.MAX_BYTES + 1))
    origin.commit()
    origin.branch()
    origin.write("test.sh", "#!/bin/sh\nexit 0\n")
    origin.write("normal.py", "print(1)\n")
    origin.write(".env", "OMITTED")
    git(origin.root, "add", "-Af")
    git(origin.root, "update-index", "--chmod=+x", "test.sh")
    git(origin.root, "update-index", "--chmod=-x", "normal.py")
    git(origin.root, "commit", "-qm", "changes")
    copy = snapshot.fetch(
        origin.pull(), tmp_path / "copy", key=b"1" * 32, url=origin.root.as_uri(), protocol="file"
    )
    try:
        index = workspace.SearchIndex.build(copy.root, total_files=copy.total_files)
        assert "partial index" in index.search("missing") and index.omitted == 2
        with tarfile.open(
            fileobj=io.BytesIO(workspace.archive(copy.root, executables=copy.executables))
        ) as tar:
            assert tar.getmember("test.sh").mode == 0o755
            assert tar.getmember("normal.py").mode == 0o644
            assert "large.py" not in tar.getnames() and ".env" not in tar.getnames()
    finally:
        copy.close()


def test_search_names_the_line_an_editor_shows(tmp_path):
    """A form feed is a character in a line, not the end of one."""
    (tmp_path / "a.py").write_bytes(b"one\n\x0c\n\x0cdef target(): pass\r\n")
    found = workspace.SearchIndex.build(tmp_path).search("target")
    assert found.splitlines()[1:] == ["a.py:3  def target(): pass"]


def test_partial_search_index_budget(tmp_path):
    (tmp_path / "many.py").write_text("value\n" * 80001)
    index = workspace.SearchIndex.build(tmp_path, total_files=1)
    assert "partial index" in index.search("absent") and index.limited


def test_gitlab_counts_replacements_before_redaction(tmp_path):
    origin = Origin(tmp_path / "repo")
    origin.write("fixture.ini", "API_KEY=testing_only_12345678\n" * 10001)
    origin.commit()
    origin.branch()
    origin.write("fixture.ini", "API_KEY=testing_only_12345679\n" * 10001)
    head = origin.commit()
    git(origin.root, "update-ref", "refs/merge-requests/7/head", head)
    pr = origin.pull()
    pr.provider = "gitlab"
    copy = snapshot.fetch(
        pr, tmp_path / "copy", key=b"t" * 32, url=origin.root.as_uri(), protocol="file"
    )
    try:
        assert (pr.files, pr.additions, pr.deletions) == (1, 10001, 10001)
        assert not pr.partial_stats
        assert "fixture.ini" in copy.transformed
        assert "testing_only_" not in copy.after_text("fixture.ini")
        assert "testing_only_" not in copy.before_text("fixture.ini")
        assert "testing_only_" not in str(copy.changes.patches)
    finally:
        copy.close()


def test_archive_preserves_mixed_line_endings_and_reports_transforms(tmp_path):
    original = b"first\r\nsecond\nlast\r\nno final newline"
    (tmp_path / "file.txt").write_bytes(original)
    (tmp_path / "config.ini").write_bytes(b"API_KEY=testing_only_12345678\r\n")
    changed = set()
    data, count = workspace._archive(tmp_path, set(), transformed=changed)
    assert count == 2 and changed == {"config.ini"}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        assert tar.extractfile("file.txt").read() == original
        assert b"testing_only_" not in tar.extractfile("config.ini").read()


@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize("default", ["stable", None, "production"])
def test_fix_checks_live_source_default_even_with_stale_local_head(
    api, monkeypatch, tmp_path, provider, default
):
    origin = Origin(tmp_path / "repo")
    git(origin.root, "checkout", "-b", "stable")
    git(origin.root, "remote", "add", "origin", f"https://{provider}.com/team/tool.git")
    git(origin.root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    pr = api.review.pr
    pr.branch = "stable"
    pr.head = git(origin.root, "rev-parse", "HEAD")
    if provider == "github":
        api.login = pr.author
        api.raw["head"].update(ref=pr.branch, sha=pr.head)
        api.raw["head"]["repo"]["default_branch"] = default
    else:
        pr.provider, pr.host = "gitlab", "gitlab.com"
        pr.url = "https://gitlab.com/team/tool/-/merge_requests/7"
        monkeypatch.setattr(gitlab, "_read", lambda *args: pr)

        def get(host, path):
            if path == "user":
                return {"username": pr.author}
            assert path == "projects/team%2Ftool"
            return {"default_branch": default}

        monkeypatch.setattr(gitlab, "_api", get)
    if default == "production":
        assert workspace.fix_target(api.review, origin.root)[1] == "stable"
    else:
        with pytest.raises(github.GitHubError, match="default branch"):
            workspace.fix_target(api.review, origin.root)


def test_changed_and_unchanged_lfs_pointers_are_missing_from_search_and_tests(tmp_path):
    origin = Origin(tmp_path / "repo")
    pointer = (
        "version https://git-lfs.github.com/spec/v1\noid sha256:" + "1" * 64 + "\nsize 9000000\n"
    )
    origin.write("old.dat", pointer)
    origin.commit()
    origin.branch()
    origin.write("new.dat", pointer)
    origin.commit()
    copy = snapshot.fetch(
        origin.pull(), tmp_path / "copy", key=b"a" * 32, url=origin.root.as_uri(), protocol="file"
    )
    try:
        index = workspace.SearchIndex.build(copy.root, total_files=copy.total_files)
        assert "0 matching" in index.search("oid")
        assert "2 files omitted" in index.search("oid")
        data, included = workspace._archive(copy.root, copy.executables)
        assert copy.total_files - included == 2
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            assert {"old.dat", "new.dat"}.isdisjoint(tar.getnames())
    finally:
        copy.close()


@pytest.mark.parametrize(
    "kind", ["pending", "unknown", "quoted", "inline", "trailing", "wrong_user", "wrong_commit"]
)
def test_receipt_requires_published_review_with_exact_footer(api, kind):
    review = api.review
    body = posting.prepare(review).body
    row = dict(
        id=99, state="COMMENTED", user=dict(login=api.login), commit_id=review.pr.head, body=body
    )
    if kind == "pending":
        row["state"] = "PENDING"
    elif kind == "unknown":
        row.pop("state")
    elif kind == "quoted":
        row["body"] = "\n".join("> " + line for line in body.splitlines())
    elif kind == "inline":
        row["body"] = "See " + posting.marker(review)
    elif kind == "trailing":
        row["body"] += "\nOther text"
    elif kind == "wrong_user":
        row["user"]["login"] = "other"
    else:
        row["commit_id"] = "c" * 40
    api.reviews.append(row)
    assert posting.receipt(review, api.login) is None
    assert not review.posted_id


@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED", "COMMENTED"])
def test_receipt_accepts_published_github_footer_with_crlf(api, state):
    review = api.review
    body = posting.prepare(review).body.replace("\n", "\r\n") + "\r\n"
    api.reviews.append(
        dict(id=91, state=state, user=dict(login=api.login), commit_id=review.pr.head, body=body)
    )
    with pytest.raises(posting.AlreadyPosted) as found:
        posting.prepare(review)
    assert found.value.receipt_id == 91 and not api.posts


@pytest.mark.parametrize("prefix,suffix", [(0, 700), (700, 700), (700, 0)])
def test_search_excerpt_centers_the_matched_identifier(tmp_path, prefix, suffix):
    line = "ß " * prefix + "TargetName" + " x" * suffix
    (tmp_path / "long.py").write_text("one\n" + line, encoding="utf-8")
    index = workspace.SearchIndex.build(tmp_path)
    excerpt = index.search("targetname").splitlines()[1].removeprefix("long.py:2  ")
    assert "TargetName" in excerpt and len(excerpt) <= 502
    assert excerpt.startswith("…") == bool(prefix)
    assert excerpt.endswith("…") == bool(suffix)


@pytest.mark.parametrize("change", ["source", "branch", "account", "default", "offline"])
def test_push_requires_verified_original_source(api, monkeypatch, change):
    pr = api.review.pr
    api.login = pr.author
    binding = dict(remote="github.com/team/tool", branch=pr.branch, head=pr.head)
    assert workspace.push_problem(binding, pr.url) == ""
    if change == "source":
        api.raw["head"]["repo"]["full_name"] = "team/other"
    elif change == "branch":
        api.raw["head"]["ref"] = "other"
    elif change == "account":
        api.login = "other"
    elif change == "default":
        api.raw["head"]["repo"]["default_branch"] = pr.branch
    else:

        def offline(*args):
            raise github.GitHubError("offline")

        monkeypatch.setattr(github, "_api", offline)
    assert "Push unavailable" in workspace.push_problem(binding, pr.url)


@pytest.mark.parametrize(
    "damage", ["manifest", "security", "both_lists", "unscanned", "unfinished"]
)
def test_incomplete_evidence_never_offers_approval_or_clean_copy(api, damage):
    from polyglot_ai.core.review.pr import report

    r = api.review
    if damage == "manifest":
        r.manifest = []
    elif damage == "both_lists":
        r.pr.files = 2
        r.manifest.append("missing.py")
    elif damage == "unscanned":
        r.security["unscanned"] = ["a.py"]
    elif damage == "unfinished":
        r.security["wanted"] = True
    else:
        r.security = {}
    r = PrReview.from_json(r.to_json())
    preview = posting.prepare(r)
    assert "COMMENT" in preview.events and "APPROVE" not in preview.events
    assert "Review again" in preview.body and "Review again" in report.report(r, "one", "two")
    r.findings = []
    assert not r.suggestion()[0] and "No findings to raise" not in report.copy_text(r)
    with pytest.raises(github.GitHubError, match="Review again"):
        posting.prepare(r)
    assert not api.posts

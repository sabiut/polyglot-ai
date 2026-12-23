"""The approved loop's work into Git: facts, routes, commit, push, pull request.

Real repositories in temporary folders, with a bare repository as the
remote. Pinned here: which routes each situation offers; a commit takes
exactly the loop's files (new, changed and deleted) and leaves other
staged work alone; a refused commit leaves the index as it was; a push
to a protected branch is recognised; a file changed since the review is
caught; the builder's draft is read, and the app's own when it isn't.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from polyglot_ai.core.review import loop_ship as ship

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _git(root, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "-c", "init.defaultBranch=main", "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    _write(root / "a.py", "a = 1\n")
    _write(root / "old.py", "old = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root


@pytest.fixture
def remote(repo, tmp_path):
    bare = tmp_path / "remote.git"
    _git(tmp_path, "-c", "init.defaultBranch=main", "init", "-q", "--bare", bare.as_posix())
    _git(repo, "remote", "add", "origin", bare.as_posix())
    _git(repo, "push", "-q", "-u", "origin", "main")
    _git(repo, "remote", "set-head", "origin", "main")
    return bare


# ── Facts and routes ────────────────────────────────────────────────


def test_a_plain_folder_is_not_a_repository(tmp_path):
    facts = ship.read_facts(tmp_path)
    assert not facts.repo
    keys, why = ship.routes(facts, None)
    assert keys == [] and "isn't a Git repository" in why


def test_facts_of_a_repository_without_a_remote(repo):
    facts = ship.read_facts(repo)
    assert facts.repo and facts.branch == "main" and facts.default == "main"
    assert facts.remote is None and facts.on_default
    assert ship.routes(facts, ship.SOLO) == ([ship.COMMIT], "")


def test_facts_with_a_remote_and_a_feature_branch(repo, remote):
    _git(repo, "switch", "-q", "-c", "feature")
    facts = ship.read_facts(repo)
    assert facts.branch == "feature" and facts.default == "main" and not facts.on_default
    assert facts.remote == "origin" and facts.upstream is None
    assert ship.routes(facts, ship.SOLO) == ([ship.COMMIT_PR, ship.COMMIT], "")
    # With an open pull request, the push adds to it.
    assert ship.routes(facts, ship.SOLO, (12, "https://x/pull/12"))[0][0] == ship.PUSH_PR
    assert ship.label(ship.PUSH_PR, (12, "u")) == "Commit and push to PR #12"


def test_the_default_branch_follows_how_the_project_works(repo, remote):
    facts = ship.read_facts(repo)
    assert facts.on_default and facts.upstream == "origin/main"
    assert ship.routes(facts, ship.SOLO)[0] == [ship.COMMIT_PUSH, ship.COMMIT, ship.BRANCH_PR]
    assert ship.routes(facts, ship.TEAM)[0] == [ship.BRANCH_PR, ship.COMMIT]
    # Not asked yet: both kinds are offered.
    assert set(ship.routes(facts, None)[0]) == {ship.COMMIT_PUSH, ship.BRANCH_PR, ship.COMMIT}


def test_behind_the_remote_is_counted(repo, remote, tmp_path):
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", remote.as_posix(), other.as_posix())
    _git(other, "config", "user.email", "t@example.com")
    _git(other, "config", "user.name", "t")
    _write(other / "b.py", "b = 1\n")
    _git(other, "add", ".")
    _git(other, "commit", "-qm", "b")
    _git(other, "push", "-q")
    _git(repo, "fetch", "-q")
    assert ship.read_facts(repo).behind == 1


def test_a_merge_in_progress_offers_nothing(repo):
    git_dir = repo / ".git"
    (git_dir / "MERGE_HEAD").write_bytes(b"0" * 40 + b"\n")
    facts = ship.read_facts(repo)
    keys, why = ship.routes(facts, ship.SOLO)
    assert facts.busy == "a merge" and keys == [] and "middle of a merge" in why


def test_a_detached_head_offers_nothing(repo):
    _git(repo, "checkout", "-q", "--detach")
    keys, why = ship.routes(ship.read_facts(repo), ship.SOLO)
    assert keys == [] and "detached" in why


def test_credentials_never_appear_in_the_remote_url():
    assert ship._safe_url("https://user:tok3n@github.com/o/r.git") == "https://github.com/o/r.git"
    assert ship._safe_url("git@github.com:o/r.git") == "github.com:o/r.git"


def test_steps_say_what_happens():
    facts = ship.GitFacts(repo=True, branch="main", default="main", remote="origin")
    assert ship.steps(ship.BRANCH_PR, facts, 3, "loop/fix") == [
        "Create the branch loop/fix from main, keeping the changes.",
        "Commit 3 files on loop/fix.",
        "Push loop/fix to origin.",
        "Open a pull request from loop/fix into main.",
    ]
    assert ship.steps(ship.COMMIT, facts, 1) == ["Commit 1 file on main."]


def test_branch_names_come_from_the_task_and_are_not_reused():
    assert ship.branch_name("Fix the login, please!") == "loop/fix-the-login-please"
    assert ship.branch_name("") == "loop/changes"
    assert (
        ship.branch_name("Add optional due dates to tasks and restyle the task list")
        == "loop/add-optional-due-dates-to-tasks"
    )
    taken = {"loop/add-retries", "loop/add-retries-2"}
    assert ship.branch_name("Add retries", taken) == "loop/add-retries-3"
    assert len(ship.branch_name("word " * 40)) <= 45


def test_compare_links_for_github_and_gitlab():
    assert (
        ship.compare_url("github.com:o/r.git", "main", "loop/x")
        == "https://github.com/o/r/compare/main...loop/x?expand=1"
    )
    assert "merge_requests/new" in ship.compare_url("https://gitlab.com/o/r", "main", "x")
    assert ship.compare_url("https://example.org/r", "main", "x") == ""


# ── Commit ──────────────────────────────────────────────────────────


def test_commit_takes_only_the_loops_files(repo):
    _write(repo / "a.py", "a = 2\n")  # changed by the loop
    _write(repo / "new.py", "new = 1\n")  # added by the loop
    (repo / "old.py").unlink()  # deleted by the loop
    _write(repo / "mine.py", "mine = 1\n")  # the user's, staged
    _git(repo, "add", "mine.py")
    _write(repo / "scratch.txt", "notes\n")  # the user's, untracked

    sha = ship.commit(repo, ["a.py", "new.py", "old.py"], "Change a, add new, drop old\n\nBody")

    assert _git(repo, "rev-parse", "HEAD") == sha
    assert _git(repo, "show", "--name-status", "--format=", "HEAD").splitlines() == [
        "M\ta.py",
        "A\tnew.py",
        "D\told.py",
    ]
    assert _git(repo, "log", "-1", "--format=%B") == "Change a, add new, drop old\n\nBody"
    # The user's work is where it was.
    assert _git(repo, "diff", "--cached", "--name-only") == "mine.py"
    assert "?? scratch.txt" in _git(repo, "status", "--porcelain")


def test_commit_refuses_nothing_and_an_empty_message(repo):
    with pytest.raises(ship.ShipError):
        ship.commit(repo, [], "x")
    with pytest.raises(ship.ShipError):
        ship.commit(repo, ["a.py"], "  ")


def test_paths_are_literal(repo):
    _write(repo / "[x].py", "x = 1\n")
    _write(repo / "x.py", "other\n")
    ship.commit(repo, ["[x].py"], "Add [x]")
    assert _git(repo, "show", "--name-only", "--format=", "HEAD") == "[x].py"
    assert "?? x.py" in _git(repo, "status", "--porcelain")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX hook script")
def test_a_refused_commit_leaves_the_index_as_it_was(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\necho 'lint failed: x.py:1' >&2\nexit 1\n")
    hook.chmod(0o755)
    _write(repo / "new.py", "new = 1\n")
    before = _git(repo, "status", "--porcelain")

    with pytest.raises(ship.ShipError) as error:
        ship.commit(repo, ["new.py"], "Add new")

    assert "Nothing was committed" in str(error.value) and "lint failed" in error.value.output
    assert _git(repo, "status", "--porcelain") == before
    assert _git(repo, "log", "--format=%s") == "init"


def test_uncommitted_lists_changed_new_and_staged_files(repo):
    _write(repo / "a.py", "a = 2\n")
    _write(repo / "n.py", "n\n")
    _write(repo / "s.py", "s\n")
    _git(repo, "add", "s.py")
    assert ship.uncommitted(repo) == ["a.py", "n.py", "s.py"]


# ── Branch, push, pull request ──────────────────────────────────────


def test_a_new_branch_takes_the_changes_with_it(repo):
    _write(repo / "a.py", "a = 2\n")
    ship.switch_branch(repo, "loop/x")
    assert _git(repo, "branch", "--show-current") == "loop/x"
    assert (repo / "a.py").read_bytes() == b"a = 2\n"
    with pytest.raises(ship.ShipError):
        ship.switch_branch(repo, "loop/x")
    with pytest.raises(ship.ShipError):
        ship.switch_branch(repo, "bad..name")


def test_push_sets_the_upstream(repo, remote):
    _git(repo, "switch", "-q", "-c", "feature")
    _write(repo / "a.py", "a = 2\n")
    ship.commit(repo, ["a.py"], "Change a")
    ship.push(repo, "origin", "feature", set_upstream=True)
    assert ship.read_facts(repo).upstream == "origin/feature"
    assert _git(remote, "log", "-1", "--format=%s", "feature") == "Change a"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX hook script")
def test_a_protected_branch_is_recognised(repo, remote):
    hook = remote / "hooks" / "pre-receive"
    hook.write_bytes(
        b"#!/bin/sh\necho 'remote: error: GH006: Protected branch update failed' >&2\nexit 1\n"
    )
    hook.chmod(0o755)
    _write(repo / "a.py", "a = 2\n")
    ship.commit(repo, ["a.py"], "Change a")
    with pytest.raises(ship.ShipError) as error:
        ship.push(repo, "origin", "main", set_upstream=False)
    assert error.value.protected and "protected" in str(error.value)


def test_a_push_behind_the_remote_says_pull_first(repo, remote, tmp_path):
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", remote.as_posix(), other.as_posix())
    _git(other, "config", "user.email", "t@example.com")
    _git(other, "config", "user.name", "t")
    _write(other / "b.py", "b\n")
    _git(other, "add", ".")
    _git(other, "commit", "-qm", "b")
    _git(other, "push", "-q")
    _write(repo / "a.py", "a = 2\n")
    ship.commit(repo, ["a.py"], "Change a")
    with pytest.raises(ship.ShipError) as error:
        ship.push(repo, "origin", "main", set_upstream=False)
    assert not error.value.protected and "pull, then push" in str(error.value)


@pytest.mark.skipif(sys.platform == "win32", reason="a fake gh needs a POSIX shell")
def test_create_pr_passes_the_text_to_gh(repo, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.json"
    fake = bin_dir / "gh"
    fake.write_bytes(
        (
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"json.dump({{'args': sys.argv[1:], 'body': sys.stdin.read()}}, open({str(log)!r}, 'w'))\n"
            "print('https://github.com/o/r/pull/7')\n"
        ).encode()
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + ":" + __import__("os").environ["PATH"])

    url = ship.create_pr(repo, "main", "loop/x", "Add x", "Body\n\n## Review")

    assert url == "https://github.com/o/r/pull/7"
    seen = json.loads(log.read_text(encoding="utf-8"))
    assert seen["args"][:2] == ["pr", "create"]
    assert ["--base", "main"] == seen["args"][2:4] and "loop/x" in seen["args"]
    assert seen["body"] == "Body\n\n## Review"


# ── Still what was reviewed ─────────────────────────────────────────


def test_fingerprints_match_the_review_snapshot(repo, tmp_path):
    import asyncio

    from polyglot_ai.core.review.loop_changes import ChangeTracker

    async def recorded():
        tracker = await ChangeTracker.open(repo, tmp_path / "store")
        tree = await tracker.snapshot()
        return await tracker.fingerprints(tree, ["a.py", "gone.py"])

    _write(repo / "a.py", "a = 2\n")
    approved = asyncio.run(recorded())
    assert approved["gone.py"] is None
    assert approved["a.py"] == ship.fingerprint(repo, "a.py")
    assert ship.stale(repo, approved) == []

    _write(repo / "a.py", "a = 3\n")
    _write(repo / "gone.py", "back\n")
    assert ship.stale(repo, approved) == ["a.py", "gone.py"]


def test_secret_files_are_never_committed_by_the_loop(repo):
    _write(repo / ".env", "KEY=x\n")
    fingerprint = ship.fingerprint(repo, ".env")
    assert fingerprint[-1] == "withheld"
    assert ship.withheld({".env": fingerprint, "a.py": [0, "abc"], "gone": None}) == [".env"]
    assert ship.manifest_fingerprint([0, "withheld", 5, 1]) == [0, "withheld"]
    assert ship.manifest_fingerprint([0, "text", "abc", "def"]) == [0, "abc"]


# ── Release ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "text", "found"),
    [
        ("RELEASING.md", "Steps", "RELEASING.md"),
        ("docs/release-process.md", "Steps", "docs/release-process.md"),
        ("CONTRIBUTING.md", "# Contributing\n## Releasing\nTag it.", "CONTRIBUTING.md"),
        ("CONTRIBUTING.md", "# Contributing\nNo such section.", None),
        ("CLAUDE.md", "To release, bump the version.", "CLAUDE.md"),
        ("Makefile", "test:\n\tpytest\nrelease:\n\t./release.sh\n", "Makefile"),
        ("Makefile", "test:\n\tpytest\n", None),
    ],
    ids=["releasing", "docs", "contributing", "contributing-none", "claude", "make", "make-none"],
)
def test_release_doc(tmp_path, name, text, found):
    _write(tmp_path / name, text)
    assert ship.release_doc(tmp_path) == found


# ── The builder's draft ─────────────────────────────────────────────


def test_the_builders_draft_is_read():
    draft = ship.parse_draft(
        "Thanks for the review.\n\n"
        "**COMMIT SUBJECT:** Limit upload retries to five\n"
        "COMMIT BODY:\nRetries never stopped.\nNow five, then an error.\n"
        "PR TITLE: Limit upload retries\n"
        "PR BODY:\n## What\nA limit.\n\nSTATUS: completed\n"
    )
    assert draft.subject == "Limit upload retries to five"
    assert draft.body == "Retries never stopped.\nNow five, then an error."
    assert draft.pr_title == "Limit upload retries"
    assert draft.pr_body == "## What\nA limit."
    assert draft.message.startswith("Limit upload retries to five\n\nRetries")
    assert ship.Draft.from_dict(draft.to_dict()) == draft


def test_a_reply_without_the_format_is_not_a_draft():
    assert ship.parse_draft("Sure! I'd suggest: fix retries.") is None
    assert ship.Draft.from_dict({"subject": 3}) is None


def _state(**kw):
    finding = SimpleNamespace(status="fixed", title="Retries never stop", id="F1", severity="high")
    parked = SimpleNamespace(
        status="parked", title="Style", id="F2", severity="low", parked_because="below the floor"
    )
    base = dict(
        waived=False,
        task="/loop add a retry limit to uploads please, with tests and a clear error",
        ledger={"F1": finding, "F2": parked},
        round=2,
        builder_id="b",
        reviewer_id="r",
        requirements=[{"text": "Works offline", "status": "unverified"}],
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_the_apps_own_draft_when_the_builder_gives_none():
    draft = ship.fallback_draft(_state())
    assert not draft.by_builder
    assert draft.subject.startswith("Add a retry limit") and len(draft.subject) <= 72
    assert draft.body == "Fixed in review:\n- Retries never stop"


def test_the_review_section_of_a_pull_request():
    text = ship.review_section(_state(), {"b": "Claude", "r": "GPT"}, "pytest passed")
    assert "Built by Claude and approved by GPT after 2 rounds." in text
    assert "- F1 [high] Retries never stop" in text
    assert "Not sent back to the builder: 1 finding (below the floor)." in text
    assert "Checks: pytest passed" in text and "- Works offline" in text


@pytest.mark.parametrize("kind", ["same-data", "dangling", "parent"])
def test_fingerprint_rejects_symlinks_even_with_matching_bytes(repo, kind):
    if kind == "parent":
        directory = repo / "src"
        directory.mkdir()
        (directory / "nested.py").write_bytes(b"content")
        name = "src/nested.py"
        approved = ship.fingerprint(repo, name)
        directory.rename(repo / "real")
        link, target = directory, "real"
    else:
        name = "a.py"
        approved = ship.fingerprint(repo, name) if kind == "same-data" else None
        link, target = repo / name, "copy.py"
        if kind == "same-data":
            (repo / target).write_bytes(link.read_bytes())
        link.unlink()
    try:
        link.symlink_to(target, target_is_directory=kind == "parent")
    except OSError:
        pytest.skip("requires symlinks")
    assert ship.stale(repo, {name: approved}) == [name]
    with pytest.raises(ship.ShipError, match="changed"):
        ship.commit(repo, [name], "replace", approved={name: approved})


def test_checkout_detects_changed_push_url_with_same_remote_name(repo, remote, tmp_path):
    facts = ship.read_facts(repo)
    _git(repo, "remote", "set-url", "--push", "origin", str(tmp_path / "other.git"))
    with pytest.raises(ship.ShipError, match="remote changed"):
        ship.verify_checkout(repo, facts, facts.branch, facts.head)


def test_verified_commit_in_nested_project_checks_all_paths(repo):
    parent = _git(repo, "rev-parse", "HEAD")
    root = repo / "src"
    root.mkdir()
    _write(root / "new.py", "work\n")
    approved = {"new.py": ship.fingerprint(root, "new.py")}
    sha = ship.commit(root, list(approved), "add", approved=approved)
    ship.verify_commit(root, sha, parent, approved)
    _write(repo / "a.py", "unreviewed\n")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "--amend", "--no-edit", "-q")
    with pytest.raises(ship.ShipError, match="differs"):
        ship.verify_commit(root, _git(repo, "rev-parse", "HEAD"), parent, approved)


def test_pinned_push_does_not_publish_a_later_commit(repo, remote):
    _write(repo / "a.py", "approved\n")
    sha = ship.commit(repo, ["a.py"], "approved")
    _write(repo / "a.py", "unreviewed\n")
    ship.commit(repo, ["a.py"], "new head")
    ship.push(repo, "origin", "main", set_upstream=False, sha=sha)
    assert _git(remote, "rev-parse", "main") == sha


@pytest.mark.parametrize("summary_only", [True, False])
def test_pr_discloses_waiver_in_both_formats(summary_only):
    state = _state(waived=True, checks_ok=lambda: False)
    text = ship.review_section(state, {}, "pytest failed", summary_only=summary_only)
    assert text.count("Accepted by the user without its checks passing.") == 1
    assert "Checks passed." not in text
    assert ("pytest failed" in text) is not summary_only

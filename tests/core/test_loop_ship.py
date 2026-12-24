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
import os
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
    assert ship.routes(facts, ship.SOLO) == ([ship.COMMIT_PR, ship.COMMIT_PUSH, ship.COMMIT], "")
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
    assert "Review any earlier commits separately" in text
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


def test_template_private_until_explicit_selection_and_rechecked(repo, monkeypatch, tmp_path):
    from polyglot_ai import constants
    from polyglot_ai.core.review import env_template

    monkeypatch.setattr(constants, "DATA_DIR", tmp_path / "data")
    name = ".env.example"
    content = b"POSTGRES_PASSWORD=changeme\n"
    (repo / name).write_bytes(content)
    mark = ship._template_digest(content)
    entry = ship.manifest_fingerprint([0, "template", mark, env_template.validate(content)])
    assert ship.withheld({name: entry}) == [name]
    assert "changeme" not in str(entry)
    assert ship.inspect_template(repo, name, entry) == content.decode()
    with pytest.raises(ship.ShipError):
        ship.inspect_template(repo, ".env", entry)
    approved = {name: entry[:-1]}
    parent = _git(repo, "rev-parse", "HEAD")
    sha = ship.commit(repo, [name], "Include inspected template", approved=approved)
    ship.verify_commit(repo, sha, parent, approved)
    (repo / name).write_bytes(content + b"PORT=9000\n")
    assert ship.stale(repo, approved) == [name]
    with pytest.raises(ship.ShipError):
        ship.commit(repo, [name], "Changed after review", approved=approved)
    with pytest.raises(ship.ShipError):
        ship.verify_commit(repo, sha, parent, {name: [0, "bad", "template"]})


def test_team_unknown_default_never_offers_direct_push(repo, remote):
    from dataclasses import replace

    facts = replace(ship.read_facts(repo), default=None, branch="stable")
    assert ship.routes(facts, ship.TEAM)[0] == [ship.COMMIT]


def test_live_team_default_overrides_local_guess(repo, remote):
    from polyglot_ai.core.review.pr import publication as pub

    _git(repo, "switch", "-qc", "stable")
    _git(repo, "push", "-qu", "origin", "stable")
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/stable")
    _git(repo, "remote", "set-head", "origin", "-d")
    facts = ship.read_facts(repo)
    assert facts.default == "main" and not facts.default_known
    assert ship.routes(facts, ship.TEAM)[0] == [ship.COMMIT]
    view = pub.preview(repo, facts, ship.TEAM)
    assert view.default == "stable" and view.routes(facts) == [ship.BRANCH_PR, ship.COMMIT]
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    with pytest.raises(ship.ShipError, match="changed"):
        view.validate(repo, facts, "loop/test", new=True)
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/unknown")
    with pytest.raises(ship.ShipError, match="unconfirmed"):
        pub.preview(repo, facts, ship.TEAM)


def test_publication_branch_collision_even_after_preview(repo, remote):
    from polyglot_ai.core.review.pr import publication as pub

    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/loop/update")
    facts = ship.read_facts(repo)
    view = pub.preview(repo, facts, ship.TEAM)
    assert ship.branch_name("Update", view.tips) == "loop/update-2"
    name = "loop/update-2"
    view.validate(repo, facts, name, new=True)
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/" + name)
    with pytest.raises(ship.ShipError, match="already exists"):
        view.validate(repo, facts, name, new=True)
    _git(repo, "commit", "--allow-empty", "-qm", "new work")
    with pytest.raises(ship.ShipError):
        ship.push(
            repo,
            "origin",
            name,
            set_upstream=False,
            sha=_git(repo, "rev-parse", "HEAD"),
            expected_tip="",
        )
    assert _git(remote, "rev-parse", name) == facts.head


def test_push_remote_precedence_and_missing_remote(repo, remote):
    _git(repo, "remote", "add", "upstream", "https://github.com/org/app.git")
    _git(repo, "config", "branch.main.remote", "upstream")
    _git(repo, "config", "remote.pushDefault", "origin")
    assert ship.read_facts(repo).remote == "origin"
    _git(repo, "config", "branch.main.pushRemote", "upstream")
    assert ship.read_facts(repo).remote == "upstream"
    assert ship.read_facts(repo, fork=True).push_problem
    _git(repo, "config", "branch.main.pushRemote", "missing")
    assert ship.routes(ship.read_facts(repo), ship.SOLO)[0] == [ship.COMMIT]


def test_outgoing_range_without_upstream_and_diverged_push(repo, remote):
    from polyglot_ai.core.review.pr import publication as pub

    _git(repo, "switch", "-qc", "topic")
    _git(repo, "commit", "--allow-empty", "-qm", "unrelated earlier change")
    facts = ship.read_facts(repo)
    assert not facts.upstream
    view = pub.preview(repo, facts, ship.SOLO)
    assert view.commits == (facts.head + " unrelated earlier change",)
    ship.push(repo, "origin", "topic", set_upstream=False, sha=facts.head, expected_tip="")
    with pytest.raises(ship.ShipError, match="diverged"):
        ship.push(
            repo, "origin", "topic", set_upstream=False, sha=view.base, expected_tip=facts.head
        )
    assert _git(remote, "rev-parse", "topic") == facts.head


def test_destination_survives_switch_and_conflict_is_preflighted(repo, remote):
    _git(repo, "config", "branch.topic.pushRemote", "other")
    with pytest.raises(ship.ShipError, match="destination"):
        ship.switch_branch(repo, "topic", destination="origin")
    assert ship.read_facts(repo).branch == "main"
    _git(repo, "config", "remote.pushDefault", "other")
    ship.switch_branch(repo, "fresh", destination="origin")
    assert ship.read_facts(repo).remote == "origin"


def test_multiple_push_urls_allow_local_commit(repo, remote):
    for url in ("a", "b"):
        _git(repo, "remote", "set-url", "--add", "--push", "origin", url)
    f = ship.read_facts(repo)
    assert f.push_problem and not f.busy
    _write(repo / "a.py", "new")
    ship.commit(repo, ["a.py"], "local only")
    assert ship.read_facts(repo).head != f.head


@pytest.mark.parametrize(
    "fork, drift",
    [
        (True, "binding"),
        (True, ""),
        (False, ""),
        (True, "branch"),
        (True, "transport"),
        (True, "dirty"),
    ],
)
def test_confirmed_update_and_local_cleanup(repo, remote, fork, drift, tmp_path, monkeypatch):
    from polyglot_ai.core.review.pr import post_merge as post

    if fork:
        parent = tmp_path / "upstream.git"
        _git(repo, "clone", "--bare", str(remote), str(parent))
        _git(repo, "remote", "add", "upstream", str(parent))
        monkeypatch.setattr(post.pub, "verify_fork", lambda *_: post.pub.Fork("me", 1, 2))
    _git(repo, "switch", "-c", "topic")
    _git(repo, "commit", "--allow-empty", "-m", "merged")
    f = ship.read_facts(repo, fork=fork)
    _git(repo, "push", "upstream" if fork else "origin", "HEAD:main")
    s = SimpleNamespace(
        state="merged",
        head=f.head,
        source="topic",
        target="main",
        url="https://github.com/org/repo/pull/1",
        merge_commit=f.head,
    )
    record = dict(
        remote="origin",
        target="main",
        branch="topic",
        commit=f.head,
        pr=s.url,
        pushed=True,
        checkout=post.pub.checkout_id(f),
        remote_id=f.remote_id,
        target_id=f.target_id,
        fork=fork,
    )
    if fork:
        record.update(upstream_id=f.target_id, target_id=f.remote_id)
    else:
        _git(repo, "update-ref", "refs/remotes/origin/main", f.head + "^")
    plan = post.prepare(repo, record, s, "update")
    if drift == "binding":
        from dataclasses import replace

        read = ship.read_facts
        monkeypatch.setattr(
            ship, "read_facts", lambda *a, **kw: replace(read(*a, **kw), upstream_binding="changed")
        )
        monkeypatch.setattr(post.pub, "advertised", lambda *a, **kw: pytest.fail("stale preview"))
        with pytest.raises(ship.ShipError, match="transport changed"):
            post.execute(repo, record, s, plan)
        return
    _write(repo / "untracked", "x")
    with pytest.raises(ship.ShipError, match="stash"):
        post.execute(repo, record, s, plan)
    (repo / "untracked").unlink()
    if drift:
        push = ship.push

        def changed(*args, **kwargs):
            push(*args, **kwargs)
            if drift == "branch":
                _git(repo, "switch", "-c", "other")
            elif drift == "transport":
                _git(repo, "remote", "set-url", "origin", str(remote) + "/")
            else:
                _write(repo / "keep", "local edits")

        monkeypatch.setattr(ship, "push", changed)
        with pytest.raises(ship.ShipError):
            post.execute(repo, record, s, plan)
        assert _git(repo, "branch", "--show-current") == ("other" if drift == "branch" else "topic")
        assert _git(repo, "rev-parse", "main") == plan.local
        return
    post.execute(repo, record, s, plan)
    assert _git(remote, "rev-parse", "main") == _git(repo, "rev-parse", "main") == f.head
    assert _git(repo, "rev-parse", "origin/main") == f.head
    delete = post.prepare(repo, record, s, "delete")
    _git(repo, "branch", "-f", "topic", "main^")
    with pytest.raises(ship.ShipError):
        post.execute(repo, record, s, delete)
    _git(repo, "branch", "-f", "topic", "main")
    post.execute(repo, record, s, delete)
    assert "topic" not in ship.local_branches(repo)


def test_fork_preview_separates_push_and_request(repo, remote, tmp_path, monkeypatch):
    from dataclasses import replace
    from polyglot_ai.core.review.pr import publication as pub

    parent = tmp_path / "upstream.git"
    _git(repo, "clone", "--bare", str(remote), str(parent))
    _git(repo, "remote", "add", "upstream", str(parent))
    _git(repo, "commit", "--allow-empty", "-m", "fork only")
    _git(repo, "push", "origin", "main")
    f = replace(
        ship.read_facts(repo, fork=True),
        remote_url="github.com:me/demo.git",
        target_url="github.com:org/demo.git",
    )
    monkeypatch.setattr(pub, "verify_fork", lambda *_: pub.Fork("me", 1, 2))
    preview = pub.preview(repo, f, ship.FORK)
    assert preview.commits == () and len(preview.request_commits) == 1
    assert "fork only" in preview.request_commits[0] and "1 ahead" in preview.divergence


@pytest.mark.parametrize(
    "case",
    [
        "clean",
        "dirty",
        "diverged",
        "moved",
        "transport",
        "upstream",
        "after_push",
        "final_branch",
        "final_dirty",
        "after_merge",
    ],
)
def test_sync_before_work(repo, remote, tmp_path, monkeypatch, case):
    from polyglot_ai.core.review.pr import post_merge as post

    parent = tmp_path / "upstream.git"
    _git(repo, "clone", "--bare", str(remote), str(parent))
    _git(repo, "remote", "add", "upstream", str(parent))
    providers = []
    monkeypatch.setattr(
        post.pub,
        "verify_fork",
        lambda *args: providers.append(args[-1]) or post.pub.Fork("me", 1, 2),
    )
    _git(repo, "switch", "-c", "parent")
    _git(repo, "commit", "--allow-empty", "-m", "parent change")
    _git(repo, "push", "upstream", "HEAD:main")
    _git(repo, "switch", "main")
    if case == "diverged":
        _git(repo, "commit", "--allow-empty", "-m", "local work")
        _git(repo, "push", "origin", "main")
    original = _git(remote, "rev-parse", "main")
    plan = post.before_work(repo, "gitlab")
    allowed, history = post.compare_fork(repo, plan)
    assert "parent change" in history and allowed == (case != "diverged")
    if case in ("final_branch", "final_dirty", "after_merge"):
        _git(repo, "branch", "other")
        if case == "after_merge":
            original_git = ship._git

            def move(root, *args, **kwargs):
                result = original_git(root, *args, **kwargs)
                if args[0] == "merge":
                    _git(repo, "switch", "other")
                return result

            monkeypatch.setattr(ship, "_git", move)
        else:

            def verify(*args):
                if _git(remote, "rev-parse", "main") == plan.upstream_head:
                    if case == "final_branch":
                        _git(repo, "switch", "other")
                    else:
                        _write(repo / "local-work", "keep")
                return post.pub.Fork("me", 1, 2)

            monkeypatch.setattr(post.pub, "verify_fork", verify)
        with pytest.raises(ship.ShipError, match="changed"):
            post.sync_before_work(repo, plan)
        assert _git(repo, "rev-parse", "other") == plan.local
        if case != "after_merge":
            assert _git(repo, "rev-parse", "main") == plan.local
        if case == "final_dirty":
            assert (repo / "local-work").read_text() == "keep"
    elif case in ("transport", "upstream", "after_push"):
        # A trailing slash changes the transport without changing any Git objects.
        if case == "upstream":
            _git(repo, "remote", "set-url", "upstream", str(parent) + "/")
            with pytest.raises(ship.ShipError, match="changed"):
                post.compare_fork(repo, plan)
        else:
            original_git = ship._git

            def swap(root, *args, **kwargs):
                result = original_git(root, *args, **kwargs)
                if args[0] == ("push" if case == "after_push" else "merge-base"):
                    _git(repo, "remote", "set-url", "origin", str(remote) + "/")
                return result

            monkeypatch.setattr(ship, "_git", swap)
        with pytest.raises(ship.ShipError, match="changed"):
            post.sync_before_work(repo, plan)
        assert _git(repo, "rev-parse", "HEAD") == plan.local
        assert _git(remote, "rev-parse", "main") == (
            plan.upstream_head if case == "after_push" else original
        )
    elif case == "clean":
        post.sync_before_work(repo, plan)
        assert len(providers) > 2 and all(providers)
        assert (
            _git(remote, "rev-parse", "main")
            == _git(repo, "rev-parse", "HEAD")
            == plan.upstream_head
        )
    else:
        if case == "dirty":
            _git(repo, "config", "status.showUntrackedFiles", "no")
            _write(repo / "x", "work")
        if case == "moved":
            _git(repo, "switch", "parent")
        with pytest.raises(ship.ShipError):
            post.sync_before_work(repo, plan)
        assert _git(remote, "rev-parse", "main") == original


def test_fetch_history_does_not_move_local_branch_or_files(repo, remote, tmp_path):
    from polyglot_ai.core.review.pr import post_merge

    other = tmp_path / "other"
    _git(tmp_path, "clone", str(remote), str(other))
    _git(
        other,
        "-c",
        "user.name=Kim",
        "-c",
        "user.email=k@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "advance",
    )
    _git(other, "push", "origin", "main")
    f = ship.read_facts(repo)
    _write(repo / "scratch", "mine")
    post_merge.fetch_history(repo, f)
    assert _git(repo, "rev-parse", "origin/main") == _git(other, "rev-parse", "HEAD")
    assert _git(repo, "rev-parse", "HEAD") == f.head and (repo / "scratch").read_text() == "mine"


def test_request_scope_counts_only_commits_outside_loop_and_target(repo):
    from polyglot_ai.core.review.loop import publication_gap

    target = _git(repo, "rev-parse", "HEAD")
    assert ship.earlier_commits(repo, target, target) == 0
    _git(repo, "switch", "-c", "topic")
    for n in range(3):
        _git(repo, "commit", "--allow-empty", "-m", f"Earlier {n}")
    parent = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "--allow-empty", "-m", "Loop")
    head = _git(repo, "rev-parse", "HEAD")
    count = ship.earlier_commits(repo, parent, target)
    assert count == 3
    record = dict(commit=head, review_head=head, review_base=target, earlier_commits=count)
    assert "3 earlier commits" in publication_gap(record, target)
    assert ship.earlier_commits(repo, target, parent) == 0
    assert ship.earlier_commits(repo, parent, "f" * 40) is None
    assert publication_gap({"commit": head})
    assert publication_gap(dict(record, earlier_commits=None))
    assert publication_gap(dict(record, earlier_commits=0), parent)
    assert publication_gap(dict(record, earlier_commits=0, commit=parent), target)
    assert not publication_gap(dict(record, earlier_commits=0), target)


def test_ssh_port_stays_in_transport_not_web_or_policy(repo):
    from polyglot_ai.core.review.pr import publication, workspace, gitlab
    from polyglot_ai.ui.panels import chat_loop_ship as ui

    remote = "ssh://git@code.example.org:2222/org/sub/app.git"
    _git(repo, "remote", "add", "origin", remote)
    _git(repo, "switch", "-c", "feature")
    facts = ship.read_facts(repo)
    assert facts.remote_url == "ssh://code.example.org:2222/org/sub/app.git"
    expected = "code.example.org/org/sub/app"
    assert ship.repository(remote) == publication.repository(facts.remote_url) == expected
    assert gitlab._api_for_project(repo) == ("code.example.org", "org/sub", "app")
    assert ship.compare_url(facts.remote_url, "main", "feature", lab=True).startswith(
        "https://" + expected + "/-/merge_requests/new?"
    )
    assert (
        workspace.check_checkout(repo, "feature", facts.head, expected)["remote_id"]
        == facts.remote_id
    )
    link = "https://" + expected + "/-/merge_requests/1"
    assert ui.repo_key(ui.local_repository(repo, ship.TEAM)) == ui.repo_key(
        publication.destination(link)
    )
    _git(repo, "remote", "set-url", "origin", remote.replace("2222", "2223"))
    assert ship.read_facts(repo).remote_id != facts.remote_id
    assert not ship.repository("ssh://git@code.example.org:wrong/org/app.git")


def test_release_snapshot_includes_content_beyond_discovery_limit(tmp_path):
    doc = tmp_path / "CONTRIBUTING.md"
    body = "## Releasing\n" + "a" * 200_000
    doc.write_text(body + "1")
    original = ship.release_snapshot(tmp_path)
    assert original and original[0] == doc.name
    doc.write_text(body + "2")
    assert ship.release_snapshot(tmp_path) != original


def test_private_remote_parameters_are_only_fingerprinted(repo, remote):
    ids = set()
    for suffix in ("?key=opaque123", "#opaque123"):
        _git(repo, "remote", "set-url", "origin", "https://user:secret@host/org/app.git" + suffix)
        f = ship.read_facts(repo)
        assert not f.remote_url and not f.target_url
        assert "opaque123" not in repr(f) and "secret" not in repr(f)
        ids.add(f.remote_id)
    assert len(ids) == 2


def test_legacy_private_remote_not_restored_or_resaved():
    from polyglot_ai.core.review.loop import LoopState, LoopConfig

    state = LoopState(
        LoopConfig(),
        "task",
        shipped=dict(
            pushed=True, pending_request=True, request_repo="https://host/org/app?token=private"
        ),
    )
    restored = LoopState.from_json(state.to_json())
    assert restored.shipped == {"pushed": True}
    assert "private" not in restored.to_json()


def test_git_error_does_not_echo_remote_parameters(monkeypatch, repo):
    result = subprocess.CompletedProcess([], 1, b"", b"failed https://host/org/app?token=private")
    monkeypatch.setattr(ship, "_run", lambda *a, **kw: result)
    with pytest.raises(ship.ShipError) as exc:
        ship._git(repo, "push", "origin")
    assert "private" not in exc.value.output and "failed" in exc.value.output


@pytest.mark.parametrize(
    "url",
    [
        "vendor/team/demo.git",
        "github.com/team/demo.git",
        "./vendor/team/demo.git",
        "C:/team/demo.git",
    ],
)
def test_local_transport_is_never_a_host(repo, url, monkeypatch):
    from polyglot_ai.core.review.pr import publication as pub
    from dataclasses import replace

    _git(repo, "remote", "add", "origin", url)
    f = replace(ship.read_facts(repo), gh=True, branch="topic")
    monkeypatch.setattr(pub, "advertised", lambda *_: ("main", dict(main=f.head, topic=f.head)))
    monkeypatch.setattr(pub, "discover", lambda *_: pytest.fail("local path queried"))
    preview = pub.preview(repo, f, ship.TEAM)
    assert preview.unknown and not preview.source and not preview.target
    assert not ship.repository(url)
    assert ship.repository_identity("github.com/team/demo") == "github.com/team/demo"


@pytest.mark.parametrize("change_after", ["origin", "upstream"])
def test_fetch_history_rechecks_each_transport(repo, remote, monkeypatch, change_after):
    from polyglot_ai.core.review.pr import post_merge as post

    _git(repo, "remote", "add", "upstream", str(remote))
    facts = ship.read_facts(repo, fork=True)
    monkeypatch.setattr(post.pub, "verify_fork", lambda *_: None)
    git = ship._git
    fetched = []

    def fetch(*args, **kwargs):
        result = git(*args, **kwargs)
        if args[1] == "fetch":
            fetched.append(args[-1].split("refs/remotes/")[1].split("/")[0])
            if fetched[-1] == change_after:
                _git(repo, "remote", "set-url", "upstream", str(remote) + "/")
        return result

    monkeypatch.setattr(ship, "_git", fetch)
    with pytest.raises(ship.ShipError, match="changed"):
        post.fetch_history(repo, facts)
    assert fetched == (["origin"] if change_after == "origin" else ["origin", "upstream"])


@pytest.mark.parametrize(
    ("url", "real", "expected"),
    [
        ("git@github-work:me/app.git", "github.com", "github.com/me/app"),
        ("git@github.com-work:me/app.git", "ssh.github.com", "github.com/me/app"),
        ("ssh://git@github-work:22/me/app.git", "github.com", "github.com/me/app"),
        ("ssh://git@ssh.github.com:443/me/app.git", None, "github.com/me/app"),
        ("ssh://git@altssh.gitlab.com:443/me/app.git", None, "gitlab.com/me/app"),
        ("git@github.com:me/app.git", None, "github.com/me/app"),
        ("https://github.com/me/app.git", None, "github.com/me/app"),
        # The website of a self-hosted server isn't its internal SSH name.
        ("git@git.example.com:me/app.git", "ssh.internal.lan", "git.example.com/me/app"),
        ("git@work:me/app.git", "10.0.0.5", "work/me/app"),
    ],
)
def test_an_ssh_alias_is_known_by_its_website(monkeypatch, url, real, expected):
    from types import SimpleNamespace

    def run(args, **_options):
        assert args[1] == "-G"
        return SimpleNamespace(
            returncode=0, stdout=f"user git\nhostname {real or args[-1]}\n".encode()
        )

    which = shutil.which
    monkeypatch.setattr(ship.shutil, "which", lambda name: which(name) if name == "ssh" else name)
    monkeypatch.setattr(ship.subprocess, "run", run)
    assert ship.repository(ship._site_url(url)) == expected


def test_a_local_remote_is_never_looked_up_as_a_host(monkeypatch):
    monkeypatch.setattr(ship, "_ssh_host", lambda *_, **kwargs: pytest.fail("not a host"))
    for path in ("/srv/git/app.git", "../app.git", "C:\\git\\app.git", "file:///srv/app.git"):
        assert ship._site_url(path) == path


def test_a_squash_merge_explains_why_the_branch_stays(tmp_path):
    import subprocess
    from types import SimpleNamespace
    from polyglot_ai.core.review.pr import post_merge, publication

    def git(where, *args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=where,
            check=True,
            capture_output=True,
        )

    repo, bare = tmp_path / "repo", tmp_path / "bare.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "a").write_text("1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "a")
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-qu", "origin", "main")
    git(repo, "switch", "-qc", "feature")
    (repo / "a").write_text("2\n")
    git(repo, "commit", "-qam", "b")
    head = ship.read_facts(repo).head
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--squash", "feature")
    git(repo, "commit", "-qm", "b (#1)")
    git(repo, "push", "-q", "origin", "main")
    facts = ship.read_facts(repo)
    url = "https://github.com/o/r/pull/1"
    record = dict(
        pushed=True,
        pr=url,
        branch="feature",
        commit=head,
        target="main",
        checkout=publication.checkout_id(facts),
        remote=facts.remote,
        remote_id=facts.remote_id,
        target_id=facts.target_id,
    )
    status = SimpleNamespace(state="merged", url=url, source="feature", head=head, target="main")
    with pytest.raises(ship.ShipError, match="normal after a squash or rebase merge"):
        post_merge.prepare(repo, record, status, "delete")
    assert "feature" in ship.local_branches(repo)


@pytest.mark.parametrize("which", ["fetch", "push", "upstream"])
@pytest.mark.parametrize("field", ["host", "port", "user"])
def test_ssh_endpoint_changes_invalidate_checkout_and_saved_publication(
    repo, monkeypatch, which, field
):
    from polyglot_ai.core.review.pr import post_merge, publication

    _git(repo, "remote", "add", "origin", "git@fetch:me/app.git")
    _git(repo, "remote", "set-url", "--push", "origin", "git@push:me/app.git")
    _git(repo, "remote", "add", "upstream", "git@upstream:org/app.git")
    _git(repo, "switch", "-qc", "topic")
    endpoints = {key: ["github.com", "git", "22"] for key in ("fetch", "push", "upstream")}
    monkeypatch.setattr(ship, "_ssh_host", lambda host, *args, **kwargs: tuple(endpoints[host]))
    facts = ship.read_facts(repo, fork=True)
    url = "https://github.com/org/app/pull/42"
    record = dict(
        fork=True,
        pushed=True,
        pr=url,
        branch="topic",
        target="main",
        commit=facts.head,
        checkout=publication.checkout_id(facts),
        remote=facts.remote,
        remote_id=facts.remote_id,
        target_id=facts.target_id,
    )
    status = SimpleNamespace(
        state="merged", url=url, source="topic", head=facts.head, target="main"
    )
    post_merge._local_checkout(repo, record, status)
    endpoints[which][{"host": 0, "user": 1, "port": 2}[field]] = {
        "host": "gitlab.com",
        "user": "another",
        "port": "2222",
    }[field]
    fresh = ship.read_facts(repo, fork=True)
    assert (fresh.remote_id != facts.remote_id) == (which != "upstream")
    assert (fresh.target_id != facts.target_id) == (which == "upstream")
    with pytest.raises(ship.ShipError, match="changed"):
        ship.verify_checkout(repo, facts, "topic", facts.head)
    with pytest.raises(ship.ShipError, match="changed"):
        post_merge._local_checkout(repo, record, status)


@pytest.mark.parametrize("failure", ["timeout", "exit code", "no hostname"])
def test_unread_ssh_settings_say_so_and_push_nothing(repo, monkeypatch, failure):
    _git(repo, "remote", "add", "origin", "git@github.com:me/app.git")
    monkeypatch.setattr(ship, "_ssh_host", lambda *_, **kwargs: ("github.com", "git", "22"))
    before = ship.read_facts(repo)
    monkeypatch.undo()
    run = subprocess.run

    def broken(args, **options):
        if "-G" not in args:
            return run(args, **options)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 5)
        return SimpleNamespace(returncode=int(failure == "exit code"), stdout=b"user git\n")

    which = shutil.which
    monkeypatch.setattr(ship.shutil, "which", lambda name: which(name) if name == "ssh" else name)
    monkeypatch.setattr(ship.subprocess, "run", broken)
    facts = ship.read_facts(repo)
    assert ship.ssh_problem(facts) and facts.remote_url == before.remote_url
    with pytest.raises(ship.ShipError, match="read the SSH settings"):
        ship.verify_checkout(repo, before, before.branch, before.head)


def test_without_an_ssh_program_publication_pauses(repo, monkeypatch):
    _git(repo, "remote", "add", "origin", "git@github.com:me/app.git")
    which = shutil.which
    monkeypatch.setattr(ship.shutil, "which", lambda n: None if n == "ssh" else which(n))
    facts = ship.read_facts(repo)
    assert facts.push_problem == ship.SSH_PROGRAM and facts == ship.read_facts(repo)


def test_local_ssh_outage_exception_still_checks_checkout(repo, monkeypatch):
    _git(repo, "remote", "add", "origin", "git@github.com:me/app.git")
    monkeypatch.setattr(ship, "_ssh_host", lambda *_, **kwargs: None)
    before = ship.read_facts(repo)
    with pytest.raises(ship.ShipError, match="read the SSH settings"):
        ship.verify_checkout(repo, before, before.branch, before.head)
    _git(repo, "remote", "set-url", "origin", "git@github.com:me/other.git")
    with pytest.raises(ship.ShipError, match="remote changed"):
        ship.verify_checkout(repo, before, before.branch, before.head, local_only=True)


def test_git_ssh_command_changes_fingerprint_and_env_takes_precedence(repo, monkeypatch):
    _git(repo, "remote", "add", "origin", "git@work:me/app.git")
    monkeypatch.setattr(ship, "_ssh_host", lambda h, u, p, **kwargs: ("github.com", u, p or "22"))
    before = ship.read_facts(repo)
    _git(repo, "config", "core.sshCommand", "ssh -p 2222")
    after = ship.read_facts(repo)
    assert after.ssh_endpoints == ("github.com:2222",)
    assert after.remote_id != before.remote_id and not after.push_problem
    with pytest.raises(ship.ShipError, match="remote changed"):
        ship.verify_checkout(repo, before, before.branch, before.head)
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -p 2200")
    override = ship.read_facts(repo)
    assert override.ssh_endpoints == ("github.com:2200",)
    assert override.remote_id != after.remote_id


@pytest.mark.parametrize(
    "override", ["core.sshCommand", "GIT_SSH_COMMAND", "GIT_SSH", "GIT_SSH_VARIANT", "ssh.variant"]
)
def test_unverified_git_ssh_override_blocks_only_ssh(repo, monkeypatch, override):
    _git(repo, "remote", "add", "origin", "https://github.com/me/app.git")
    value = "private-wrapper --custom"
    if override.startswith("GIT_"):
        monkeypatch.setenv(override, value)
    else:
        _git(repo, "config", override, value)
    assert not ship.read_facts(repo).push_problem
    _git(repo, "remote", "add", "upstream", "git@work:team/app.git")
    monkeypatch.setattr(
        ship, "_ssh_host", lambda *_, **kwargs: pytest.fail("unexpected SSH lookup")
    )
    facts = ship.read_facts(repo, fork=True)
    assert facts.push_problem == ship.SSH_CUSTOM and value not in repr(facts)
    with pytest.raises(ship.ShipError, match="custom SSH"):
        ship.verify_checkout(repo, facts, facts.branch, facts.head)


def test_recovery_fingerprint_tracks_fork_upstream_urls(repo, monkeypatch):
    _git(repo, "remote", "add", "origin", "git@work:me/app.git")
    _git(repo, "remote", "add", "upstream", "git@team:org/app.git")
    monkeypatch.setattr(ship, "_ssh_host", lambda *_, **kwargs: None)
    offline = ship.read_facts(repo, fork=True)
    monkeypatch.setattr(ship, "_ssh_host", lambda *_, **kwargs: ("github.com", "git", "22"))
    recovered = ship.read_facts(repo, fork=True)
    assert offline.raw_destination_id == recovered.raw_destination_id
    _git(repo, "remote", "set-url", "upstream", "git@other:org/app.git")
    changed = ship.read_facts(repo, fork=True)
    assert changed.raw_destination_id != offline.raw_destination_id
    assert changed.target_url == recovered.target_url


@pytest.mark.parametrize("scheme", ["ssh", "git+ssh", "ssh+git"])
def test_git_ssh_command_cannot_override_conflicting_explicit_port(repo, scheme):
    _git(repo, "remote", "add", "origin", f"{scheme}://git@work:2222/me/app.git")
    _git(repo, "config", "core.sshCommand", "ssh -p 2200")
    assert ship.read_facts(repo).push_problem == ship.SSH_CUSTOM


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("ssh", ("", "", "")),
        ("ssh -p 443", ("", "", "443")),
        ("ssh -p443 -o Port=443", None),
        ("ssh -o Port=443", ("", "", "443")),
        ("ssh -i ~/.ssh/work -o IdentitiesOnly=yes", ("", "", "")),
        ("ssh -i '/home/me/my keys/work' -oBatchMode=yes -o 'ConnectTimeout 5'", ("", "", "")),
        ("ssh -4 -qv -o ControlMaster=no -o ControlPath=none", ("", "", "")),
        ("ssh -F /etc/work_config -p 22", ("", "/etc/work_config", "22")),
        ("ssh -F /dev/null -i key", ("", "/dev/null", "")),
        ("/usr/bin/ssh -i key", ("/usr/bin/ssh", "", "")),
        (
            "C:/Windows/System32/OpenSSH/ssh.exe",
            ("C:/Windows/System32/OpenSSH/ssh.exe", "", ""),
        ),
        (
            '"C:/Program Files/Git/usr/bin/ssh.exe" -4',
            ("C:/Program Files/Git/usr/bin/ssh.exe", "", ""),
        ),
        ("/c/Windows/System32/OpenSSH/ssh.exe", ("c:/Windows/System32/OpenSSH/ssh.exe", "", "")),
        # These could reach another server, or can't be told without running them.
        ("ssh -o HostName=other.example.org", None),
        ("ssh -o User=someone", None),
        ("ssh -l someone", None),
        ("ssh -o ProxyCommand=nc", None),
        ("ssh -J jump", None),
        ("ssh -W other:22", None),
        ("ssh -4J jump", None),
        ("ssh -o ControlPath=/tmp/shared", None),
        ("ssh -F repo_config", None),
        ("ssh -p 0", None),
        ("ssh -p", None),
        ("ssh other.example.org", None),
        ("ssh -i key; other", None),
        ("ssh -i $(other)", None),
        ("ssh 'unclosed", None),
        ("KEY=1 ssh", None),
        ("/srv/repo/ssh", None),
        ("./ssh", None),
        ("plink -P 22", None),
        ("", None),
    ],
)
def test_which_git_ssh_commands_are_understood(monkeypatch, command, expected):
    monkeypatch.setattr(ship.shutil, "which", lambda _name: None)
    found = ship._ssh_command(command)
    if expected and expected[0]:
        if (":" in expected[0]) != (os.name == "nt"):
            expected = None
    if os.name == "nt" and command.startswith("ssh -F /"):
        expected = None
    assert (found and (found.program, found.config, found.port)) == expected


@pytest.mark.parametrize("source", ["core.sshCommand", "GIT_SSH_COMMAND", "GIT_SSH"])
def test_a_work_key_still_publishes_and_keeps_the_same_destination(repo, monkeypatch, source):
    _git(repo, "remote", "add", "origin", "git@github.com:me/app.git")
    seen = []

    def host(name, user, port, **options):
        seen.append(options)
        return name, user, port or "22"

    monkeypatch.setattr(ship, "_ssh_host", host)
    before = ship.read_facts(repo)
    executable = "C:/Windows/System32/OpenSSH/ssh.exe" if os.name == "nt" else "/usr/bin/ssh"
    value = executable + ("" if source == "GIT_SSH" else " -i ~/.ssh/work")
    if source == "core.sshCommand":
        _git(repo, "config", source, value)
    else:
        monkeypatch.setenv(source, value)
    after = ship.read_facts(repo)
    assert not after.push_problem and after.remote_id == before.remote_id
    assert seen == [{"program": ship._trusted_ssh()}, {"program": ship._trusted_ssh(executable)}]


def test_another_ssh_config_file_decides_the_destination(repo, tmp_path, monkeypatch):
    if not shutil.which("ssh"):
        pytest.skip("needs OpenSSH")
    _git(repo, "remote", "add", "origin", "git@work:me/app.git")
    config = tmp_path / "work_config"
    config.write_text("Host work\n  HostName ssh.github.com\n  Port 443\n")
    _git(repo, "config", "core.sshCommand", f"ssh -F '{config.as_posix()}'")
    pending = ship.read_facts(repo)
    assert pending.push_problem == ship.SSH_TRUST
    ship.ssh_trust.approve(pending.ssh_request)
    facts = ship.read_facts(repo)
    assert not facts.push_problem and facts.remote_url.startswith("github.com")
    assert facts.ssh_endpoints == ("ssh.github.com:443",)
    config.write_text("Host work\n  HostName gitlab.com\n")
    pending = ship.read_facts(repo)
    assert pending.push_problem == ship.SSH_TRUST
    ship.ssh_trust.approve(pending.ssh_request)
    changed = ship.read_facts(repo)
    assert changed.remote_id != facts.remote_id
    config.unlink()
    assert ship.read_facts(repo).push_problem == ship.SSH_UNREAD


@pytest.mark.parametrize(
    "value", ["~/config", "'~/config'", '"~/config"', "~other/config", "relative"]
)
def test_ssh_config_never_guesses_shell_expansion(value):
    assert ship._ssh_command(f"ssh -F {value}") is None
    assert ship._ssh_command(f"ssh -F{value}") is None


def test_ssh_program_requires_native_executable(monkeypatch, tmp_path):
    fake = tmp_path / "ssh"
    fake.touch()
    monkeypatch.setattr(ship.shutil, "which", lambda name: str(fake))
    assert ship._ssh_program(str(fake)) is None
    if os.name != "nt":
        for path in [
            "ssh.exe",
            "SSH",
            "/usr/bin/SSH",
            "/usr/bin/ssh.exe",
            "C:/Windows/System32/OpenSSH/ssh.exe",
            "/c/Windows/System32/OpenSSH/ssh.exe",
        ]:
            assert ship._ssh_program(path) is None
    else:
        assert ship._ssh_program("/usr/bin/ssh") is None
        other = tmp_path / "ssh.exe"
        other.touch()
        monkeypatch.setattr(ship.shutil, "which", lambda name: str(tmp_path / name))
        assert ship._ssh_program("ssh.exe") is None


def test_ssh_trust_covers_nested_files_and_checkout(repo, tmp_path, monkeypatch):
    config = tmp_path / "my config"
    child = tmp_path / "child"
    leaf = tmp_path / "leaf"
    config.write_text(f'Include "{child.as_posix()}"\n')
    child.write_text(f'iNcLuDe="{leaf.as_posix()}"\n')
    leaf.write_text("Host work\n  HostName github.com\n  Port 443\n")
    _git(repo, "remote", "add", "origin", "git@work:me/app.git")
    _git(repo, "config", "core.sshCommand", f'ssh -F "{config.as_posix()}"')
    calls = []

    def host(name, user, port, *, config, program):
        from pathlib import Path

        first = Path(config)
        assert first.parent != tmp_path
        second = Path(first.read_text().split('"')[1])
        third = Path(second.read_text().split('"')[1])
        assert "Port 443" in third.read_text()
        calls.append(first)
        return "github.com", user, "443"

    monkeypatch.setattr(ship, "_ssh_host", host)
    before = ship.read_facts(repo)
    assert before.push_problem == ship.SSH_TRUST and not calls
    assert before.ssh_request.files == tuple(f.as_posix() for f in [config, child, leaf])
    ship.ssh_trust.approve(before.ssh_request)
    assert not ship.ssh_trust.trusted(ship.ssh_trust.snapshot("other", config.as_posix()).request)
    approved = ship.read_facts(repo)
    assert not approved.push_problem and len(calls) == 1 and not calls[0].exists()
    leaf.write_text("Host work\n  HostName github.com\n  Port 2222\n")
    with pytest.raises(ship.ShipError, match="trust"):
        ship.verify_checkout(repo, approved, approved.branch, approved.head)
    assert len(calls) == 1
    child.unlink()
    assert ship.read_facts(repo).push_problem == ship.SSH_UNREAD and len(calls) == 1


@pytest.mark.parametrize("include", ["relative", "/tmp/*.conf", "$HOME/config", "cycle"])
def test_unverifiable_ssh_includes_do_not_run_ssh(repo, tmp_path, monkeypatch, include):
    config = tmp_path / "config"
    if include == "cycle":
        include = config.as_posix()
    config.write_text(f'Include "{include}"\n')
    _git(repo, "remote", "add", "origin", "git@work:me/app.git")
    _git(repo, "config", "core.sshCommand", f'ssh -F "{config.as_posix()}"')
    monkeypatch.setattr(ship, "_ssh_host", lambda *a, **kw: pytest.fail("unexpected ssh"))
    assert ship.read_facts(repo).push_problem == ship.SSH_CONFIG


def test_untrusted_custom_config_never_reaches_openssh(repo, tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.write_text('Match exec "true"\n  HostName github.com\n')
    _git(repo, "remote", "add", "origin", "git@work:me/app.git")
    monkeypatch.setenv("GIT_SSH_COMMAND", f'ssh -F "{config.as_posix()}"')
    monkeypatch.setattr(ship, "_ssh_host", lambda *a, **kw: pytest.fail("unapproved config"))
    facts = ship.read_facts(repo)
    assert facts.push_problem == ship.SSH_TRUST
    assert config.as_posix() not in repr(facts)


def test_approved_ssh_snapshot_is_isolated_from_later_edits(tmp_path):
    child = tmp_path / "nested config"
    child.write_text("Host work\n  HostName github.com\n")
    config = tmp_path / "root"
    config.write_text(f'Include "{child.as_posix()}"\n')
    snapshot = ship.ssh_trust.snapshot("test-checkout", config.as_posix())
    ship.ssh_trust.approve(snapshot.request)
    child.write_text("Host work\n  HostName gitlab.com\n")
    assert not ship.ssh_trust.trusted(
        ship.ssh_trust.snapshot("test-checkout", config.as_posix()).request
    )
    if shutil.which("ssh"):
        with snapshot.materialize() as pinned:
            assert ship._ssh_host("work", "git", "22", config=pinned) == ("github.com", "git", "22")


@pytest.mark.parametrize("operation", ["discover", "push", "fetch"])
def test_git_network_uses_approved_config_until_process_exit(
    repo, tmp_path, monkeypatch, operation
):
    import shlex
    from pathlib import Path
    from polyglot_ai.core.review.pr import post_merge, publication

    child = tmp_path / "included"
    config = tmp_path / "config"
    config.write_text(f'Include "{child.as_posix()}"\n')
    child.write_text("Host work\n  HostName github.com\n  Port 2222\n")
    _git(repo, "remote", "add", "origin", "git@work:me/app.git")
    _git(repo, "config", "core.sshCommand", f'ssh -F "{config.as_posix()}" -o IdentitiesOnly=yes')
    pending = ship.read_facts(repo)
    ship.ssh_trust.approve(pending.ssh_request)
    expected = ship.read_facts(repo)
    assert not expected.push_problem
    calls = []
    original = subprocess.run

    def run(args, **kwargs):
        if not any(cmd in args for cmd in ("ls-remote", "push", "fetch")):
            return original(args, **kwargs)
        child.write_text("Host work\n  HostName gitlab.com\n")
        env = kwargs["env"]
        ssh = shlex.split(env["GIT_SSH_COMMAND"])
        assert ssh[0] == ship._trusted_ssh()
        assert ssh[ssh.index("-p") + 1] == "2222"
        assert "HostName=github.com" in ssh and "IdentitiesOnly=yes" in ssh
        pinned = Path(ssh[ssh.index("-F") + 1])
        assert pinned != config
        nested = Path(pinned.read_text().split('"')[1])
        assert "github.com" in nested.read_text()
        calls.append(pinned)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", run)
    if operation == "discover":
        publication.advertised(repo, "origin", expected)
    elif operation == "push":
        ship.push(repo, "origin", expected.branch, set_upstream=False, expected=expected)
    else:
        # The post-fetch check sees the edit even though Git used the approved copy.
        with pytest.raises(ship.ShipError, match="trust"):
            post_merge.fetch_history(repo, expected)
    assert len(calls) == 1 and not calls[0].exists()
    with pytest.raises(ship.ShipError, match="trust"):
        publication.advertised(repo, "origin", expected)
    assert len(calls) == 1


def test_path_wrapper_blocks_ssh_but_allows_local_commit(repo, tmp_path, monkeypatch):
    _git(repo, "remote", "add", "origin", "git@work:me/app.git")
    fake = tmp_path / ("ssh.exe" if os.name == "nt" else "ssh")
    fake.touch(mode=0o755)
    which = shutil.which
    monkeypatch.setattr(
        ship.shutil, "which", lambda name: str(fake) if name == "ssh" else which(name)
    )
    monkeypatch.setattr(ship, "_ssh_host", lambda *a, **kw: pytest.fail("untrusted resolver"))
    facts = ship.read_facts(repo)
    assert facts.push_problem == ship.SSH_PROGRAM
    _write(repo / "a.py", "a = 2\n")
    assert ship.commit(repo, ["a.py"], "Local", checkout=facts, local_only=True)
    with pytest.raises(ship.ShipError):
        with ship.network_env(repo, "origin", push=True, expected=facts):
            pytest.fail("untrusted executable")


def test_git_override_changed_after_preview_rejected_before_network(repo):
    _git(repo, "remote", "add", "origin", "git@work:me/app.git")
    _git(repo, "config", "core.sshCommand", "ssh -F none")
    facts = ship.read_facts(repo)
    assert not facts.push_problem
    _git(repo, "config", "core.sshCommand", "ssh -F none -i other-key")
    with pytest.raises(ship.ShipError, match="changed"):
        with ship.network_env(repo, "origin", push=True, expected=facts):
            pytest.fail("unconfirmed SSH command")


@pytest.mark.parametrize("operation", ["push", "fetch"])
def test_pinned_git_destination_at_launch(repo, remote, tmp_path, monkeypatch, operation):
    from polyglot_ai.core.review.pr import post_merge as post

    other = tmp_path / "other.git"
    _git(repo, "init", "--bare", other.as_posix())
    for path, name in [(remote, "approved"), (other, "unexpected")]:
        _git(repo, "push", path.as_posix(), f"HEAD:refs/heads/{name}")
    facts = ship.read_facts(repo)
    git = ship._git

    def launch(root, *args, **kwargs):
        if args[0] == operation:
            _git(root, "remote", "set-url", "origin", other.as_posix())
        return git(root, *args, **kwargs)

    monkeypatch.setattr(ship, "_git", launch)
    if operation == "push":
        ship.push(
            repo,
            "origin",
            "topic",
            sha=facts.head,
            expected_tip="",
            expected=facts,
            set_upstream=False,
        )
        assert _git(remote, "rev-parse", "topic") == facts.head
        assert not _git(other, "branch", "--list", "topic")
    else:
        with pytest.raises(ship.ShipError, match="changed"):
            post.fetch_history(repo, facts)
        assert _git(repo, "rev-parse", "origin/approved") == facts.head
        assert not _git(repo, "branch", "-r", "--list", "origin/unexpected")
    assert _git(repo, "remote") == "origin"


def test_fork_upstream_identity_change_requires_new_preview(repo, monkeypatch):
    from polyglot_ai.core.review.pr import post_merge as post

    _git(repo, "remote", "add", "origin", "https://github.com/me/app.git")
    _git(repo, "remote", "add", "upstream", "git@github.com:org/app.git")
    _git(repo, "config", "core.sshCommand", "ssh -F none -i old-key")
    facts = ship.read_facts(repo, fork=True)
    monkeypatch.setattr(post.pub, "advertised", lambda *a, **kw: ("main", {"main": facts.head}))
    monkeypatch.setattr(post.pub, "verify_fork", lambda *_: post.pub.Fork("me", 1, 2))
    plan = post.before_work(repo)
    _git(repo, "config", "core.sshCommand", "ssh -F none -i new-key")

    def unexpected(*args, **kwargs):
        pytest.fail("remote contacted after identity change")

    monkeypatch.setattr(post.pub, "advertised", unexpected)
    monkeypatch.setattr(post.pub, "verify_fork", unexpected)
    for action, preview in [
        (post.fetch_history, facts),
        (post.compare_fork, plan),
        (post.sync_before_work, plan),
    ]:
        with pytest.raises(ship.ShipError, match="transport changed"):
            action(repo, preview)


@pytest.mark.skipif(os.name == "nt", reason="links and POSIX install folders")
def test_ssh_on_path_may_be_a_link_to_a_standard_install(repo, tmp_path, monkeypatch):
    real = shutil.which("ssh")
    if not real or not ship._trusted_ssh(real):
        pytest.skip("needs OpenSSH in a standard folder")
    link = tmp_path / "bin" / "ssh"
    link.parent.mkdir()
    link.symlink_to(real)
    which = shutil.which
    monkeypatch.setattr(
        ship.shutil, "which", lambda name: str(link) if name == "ssh" else which(name)
    )
    # What runs is the program the link leads to, never the link.
    assert ship._trusted_ssh() == ship._trusted_ssh(real) != str(link)
    _git(repo, "remote", "add", "origin", "git@github.com:me/app.git")
    assert not ship.read_facts(repo).push_problem
    # A path Git is told to use must itself be a standard one.
    assert ship._trusted_ssh(str(link)) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX install folders")
@pytest.mark.parametrize(
    ("path", "accepted"),
    [
        ("/opt/homebrew/Cellar/openssh/10.0p1/bin/ssh", True),
        ("/usr/local/Cellar/openssh/9.9p2_1/bin/ssh", True),
        ("/home/linuxbrew/.linuxbrew/Cellar/openssh/10.0p1/bin/ssh", True),
        ("/nix/store/0123456789abcdfghijklmnpqrsvwxyz-openssh-10.0p2/bin/ssh", True),
        ("/nix/store/0123456789abcdfghijklmnpqrsvwxyz-wrapper/bin/ssh", False),
        ("/opt/homebrew/Cellar/other/1.0/bin/ssh", False),
        ("/opt/homebrew/Cellar/openssh/10.0p1/libexec/ssh", False),
        ("/home/me/miniconda3/bin/ssh", False),
        ("/tmp/Cellar/openssh/1/bin/ssh", False),
    ],
)
def test_where_a_linked_ssh_may_lead(monkeypatch, path, accepted):
    monkeypatch.setattr(ship.shutil, "which", lambda _name: "/somewhere/bin/ssh")
    monkeypatch.setattr(ship.Path, "resolve", lambda self, strict=False: ship.Path(path))
    monkeypatch.setattr(ship.Path, "is_file", lambda self: True)
    monkeypatch.setattr(ship.os, "access", lambda *_: True)
    assert (ship._trusted_ssh() == path) is accepted


def test_an_ssh_program_elsewhere_gets_its_own_message(repo, tmp_path, monkeypatch):
    _git(repo, "remote", "add", "origin", "git@github.com:me/app.git")
    fake = tmp_path / "ssh"
    fake.touch(mode=0o755)
    which = shutil.which
    monkeypatch.setattr(
        ship.shutil, "which", lambda name: str(fake) if name == "ssh" else which(name)
    )
    problem = ship.read_facts(repo).push_problem
    assert problem == ship.SSH_PROGRAM == ship.ssh_problem(ship.read_facts(repo))
    assert "standard system folder" in problem and "Try again" not in problem


def test_a_config_file_without_a_full_path_is_told_so(repo):
    _git(repo, "remote", "add", "origin", "git@github.com:me/app.git")
    _git(repo, "config", "core.sshCommand", "ssh -F ~/.ssh/config")
    assert "-F with a full path" in ship.read_facts(repo).push_problem


def _hooked(repo, tmp_path):
    seen = tmp_path / "hook.txt"
    hook = repo / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f'#!/bin/sh\nprintf "%s\\n" "$1" "$2" >> "{seen.as_posix()}"\n')
    hook.chmod(0o755)
    return seen


@pytest.mark.parametrize("inherited", [False, True])
def test_a_pre_push_hook_is_told_the_real_remote_name(
    repo, remote, tmp_path, monkeypatch, inherited
):
    if not ship._resets_urls(repo):
        pytest.skip("needs Git 2.46")
    if inherited:
        # Simulate a parent git -c process. It supplies the same single URL
        # the preview sees, but previously caused two hook invocations.
        params = _git(repo, "rev-parse", "--sq-quote", f"remote.origin.pushurl={remote.as_posix()}")
        monkeypatch.setenv("GIT_CONFIG_PARAMETERS", params)
    other = tmp_path / "other.git"
    _git(repo, "init", "--bare", other.as_posix())
    seen = _hooked(repo, tmp_path)
    facts = ship.read_facts(repo)
    git = ship._git

    def launch(root, *args, **kwargs):
        if args[0] == "push":  # too late to be checked: a push URL and a rewrite appear
            _git(root, "config", "--add", "remote.origin.pushurl", other.as_posix())
            _git(root, "config", f"url.{other.as_posix()}.pushInsteadOf", remote.as_posix())
        return git(root, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ship, "_git", launch)
        ship.push(
            repo,
            "origin",
            "topic",
            sha=facts.head,
            expected_tip="",
            expected=facts,
            set_upstream=False,
        )
    assert seen.read_text().splitlines() == ["origin", remote.as_posix()]
    assert _git(remote, "rev-parse", "topic") == facts.head
    assert not _git(other, "branch", "--list", "topic")
    assert _git(repo, "rev-parse", "origin/topic") == facts.head


def test_an_older_git_still_pushes_only_to_the_checked_address(repo, remote, tmp_path, monkeypatch):
    spaced = tmp_path / "remote with spaces.git"
    _git(repo, "clone", "--bare", remote.as_posix(), spaced.as_posix())
    _git(repo, "remote", "set-url", "origin", spaced.as_posix())
    seen = _hooked(repo, tmp_path)
    monkeypatch.setattr(ship, "_resets_urls", lambda _root: False)
    facts = ship.read_facts(repo)
    ship.push(
        repo,
        "origin",
        "topic",
        sha=facts.head,
        expected_tip="",
        expected=facts,
        set_upstream=False,
    )
    name, url = seen.read_text().splitlines()
    assert name.startswith("polyglot-") and url == spaced.as_posix()
    assert _git(spaced, "rev-parse", "topic") == facts.head and _git(repo, "remote") == "origin"


@pytest.mark.parametrize(
    ("version", "resets"),
    [
        ("git version 2.47.3", True),
        ("git version 2.46.0.windows.1", True),
        ("git version 2.45.2", False),
        ("git version 3.0.0", True),
        ("git version 2.39.5 (Apple Git-154)", False),
        ("something else", False),
    ],
)
def test_which_git_can_keep_the_remote_name(monkeypatch, version, resets):
    monkeypatch.setattr(ship, "_git", lambda *_: version)
    assert ship._resets_urls(".") is resets


def test_a_push_refused_before_git_runs_says_why(repo, remote, tmp_path):
    other = tmp_path / "other.git"
    _git(repo, "init", "--bare", other.as_posix())
    facts = ship.read_facts(repo)
    _git(repo, "remote", "set-url", "origin", other.as_posix())
    with pytest.raises(ship.ShipError) as refused:
        ship.push(
            repo,
            "origin",
            "topic",
            sha=facts.head,
            expected_tip="",
            expected=facts,
            set_upstream=False,
        )
    assert str(refused.value) == "Remote changed. Refresh the destination. Nothing was pushed."
    assert not _git(other, "branch", "--list", "topic")


@pytest.mark.skipif(os.name == "nt", reason="POSIX package managers")
@pytest.mark.parametrize(
    "install",
    [
        "/opt/homebrew/Cellar/openssh/10.0p1/bin/ssh",
        "/nix/store/0123456789abcdfghijklmnpqrsvwxyz-openssh-10.0p2/bin/ssh",
    ],
)
def test_package_ssh_survives_preview_and_network_recheck(repo, monkeypatch, install):
    import shlex
    from pathlib import Path

    _git(repo, "remote", "add", "origin", "git@work:me/app.git")
    link = "/somewhere/bin/ssh"
    which, resolve, stat, access, run = (
        shutil.which,
        Path.resolve,
        Path.stat,
        os.access,
        subprocess.run,
    )
    executable = Path(sys.executable).stat()
    monkeypatch.setattr(shutil, "which", lambda name: link if name == "ssh" else which(name))
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, strict=False: (
            Path(install) if str(self) in (link, install) else resolve(self, strict=strict)
        ),
    )
    monkeypatch.setattr(
        Path, "stat", lambda self, **kw: executable if str(self) == install else stat(self, **kw)
    )
    monkeypatch.setattr(
        os, "access", lambda path, *a, **kw: str(path) == install or access(path, *a, **kw)
    )
    calls = []

    def probe(args, **kwargs):
        if args[0] != install:
            return run(args, **kwargs)
        assert args[1] == "-G"
        calls.append(args)
        return subprocess.CompletedProcess(
            args, 0, b"hostname github.com\nuser git\nport 22\n", b""
        )

    monkeypatch.setattr(subprocess, "run", probe)
    facts = ship.read_facts(repo)
    assert not facts.push_problem
    assert calls
    calls.clear()
    with ship.network_env(repo, "origin", push=True, expected=facts) as (env, _):
        assert calls and shlex.split(env["GIT_SSH_COMMAND"])[0] == install
    assert ship._trusted_ssh(install) is None

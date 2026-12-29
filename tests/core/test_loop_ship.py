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


def test_setup_reference_inspects_committed_tree_not_workspace(repo):
    from polyglot_ai.core.review import published

    template = ".env.example"
    _write(repo / template, "UNPUBLISHED_PRIVATE_VALUE=hidden")
    script = repo / "scripts/create_env.py"
    _write(script, 'from pathlib import Path\nPath(".env.example").read_text()\n')
    assert published.references(repo, [template, ".env"]) == [
        ".env.example (referenced by scripts/create_env.py)"
    ]
    _git(repo, "add", "scripts")
    _git(repo, "commit", "-qm", "setup")
    sha = _git(repo, "rev-parse", "HEAD")
    script.unlink()
    result = published.inspect_commit(repo, sha, [template, ".env"])
    assert result["missing_inputs"] == ".env.example (referenced by scripts/create_env.py)"
    assert "UNPUBLISHED" not in str(result)
    assert published.blocker(dict(result, commit=sha))
    _write(repo / template, "API_KEY=change-me")
    _git(repo, "add", template)
    _git(repo, "commit", "-qm", "include template")
    new = _git(repo, "rev-parse", "HEAD")
    assert not published.references(repo, [template], new)
    assert published.blocker(dict(result, commit=new)) == "Commit inspection incomplete"


@pytest.mark.asyncio
async def test_clean_setup_runs_from_commit_without_local_inputs(repo):
    from polyglot_ai.core.review import published

    _write(
        repo / "setup.py",
        'from pathlib import Path\nassert not Path(".env").exists()\nPath(".env.example").read_text()\nPath("marker").touch()',
    )
    _write(repo / ".env", "LOCAL_ONLY=private")
    _write(repo / ".env.example", "API_KEY=change-me")
    _git(repo, "add", "setup.py")
    _git(repo, "commit", "-qm", "setup")
    sha = _git(repo, "rev-parse", "HEAD")
    command = f'"{ship.Path(sys.executable).as_posix()}" setup.py'
    assert await published.clean_check(repo, sha, command, lambda: False) is None
    assert await published.clean_check(repo, sha, command, lambda: True) == "failed"
    _git(repo, "add", ".env.example")
    _git(repo, "commit", "-qm", "template")
    new = _git(repo, "rev-parse", "HEAD")
    assert await published.clean_check(repo, new, command, lambda: True) == "passed"
    assert not (repo / "marker").exists()
    with pytest.raises(ship.ShipError):
        await published.clean_check(repo, "--all", command, lambda: True)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["operator", "inline", "typo", "assignment", "link", "missing"])
async def test_a_clean_check_that_never_started_has_no_outcome(repo, case):
    from polyglot_ai.core.review import published

    _write(repo / "ok.py", "print(1)\n")
    if case == "link":
        try:
            (repo / "link.py").symlink_to("ok.py")
        except OSError:
            pytest.skip("symlinks unavailable")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "files")
    sha = _git(repo, "rev-parse", "HEAD")
    python = f'"{ship.Path(sys.executable).as_posix()}"'
    command = {
        "operator": f"{python} ok.py && {python} ok.py",
        "inline": f'{python} -c "print(1)"',
        "typo": "polyglot-no-such-program --version",
        "assignment": f"FOO=1 {python} ok.py",
        "link": f"{python} ok.py",
        "missing": "./tools/absent.sh",
    }[case]
    assert bool(published.command_problem(repo, command)) == (case in ("operator", "inline"))
    with pytest.raises(published.NotRun):
        await published.clean_check(repo, sha, command, lambda: True)


def test_setup_reference_reads_quoted_commands_and_skips_comments(repo):
    from polyglot_ai.core.review import published

    _write(repo / "package.json", '{"scripts": {"setup": "cp api/.env.example api/.env"}}\n')
    _write(
        repo / "run.py",
        'import subprocess\nsubprocess.run("cp web/.env.sample .env", shell=True)\n',
    )
    _write(repo / "note.py", "# see backend/.env.template for the settings\nx = 1\n")
    _write(repo / "both.sh", "# copies jobs/.env.example\ncp jobs/.env.example .env\n")
    _write(
        repo / "block.js", "/*\n * worker/.env.example lists the keys\n */\n// and .env.sample\n"
    )
    paths = [
        "api/.env.example",
        "web/.env.sample",
        "backend/.env.template",
        "jobs/.env.example",
        "worker/.env.example",
        ".env.sample",
    ]
    expected = [
        "api/.env.example (referenced by package.json)",
        "jobs/.env.example (referenced by both.sh)",
        "web/.env.sample (referenced by run.py)",
    ]
    mentioned = [
        ".env.sample (mentioned in block.js)",
        "backend/.env.template (mentioned in note.py)",
        "worker/.env.example (mentioned in block.js)",
    ]
    advisories = []
    assert published.references(repo, paths, advisories=advisories) == expected
    assert advisories == mentioned
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "scripts")
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), paths)
    assert result["missing_inputs"] == ", ".join(expected)
    assert result["setup_advisory"] == ", ".join(mentioned)


def test_nested_setup_inputs_and_documentation_advisories(repo):
    from polyglot_ai.core.review import published

    _write(repo / "backend/create.py", 'Path(__file__).with_name(".env.example").read_text()')
    _write(repo / "backend/scripts/setup.sh", "cp ../.env.sample .env")
    _write(repo / "README.md", "An obsolete example was `.env.example`.")
    names = [".env.example", "backend/.env.example", "backend/.env.sample", "frontend/.env.example"]
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "nested")
    sha = _git(repo, "rev-parse", "HEAD")
    info = published.inspect_commit(repo, sha, names)
    assert info["setup_advisory"] == ".env.example (mentioned in README.md)"
    assert (
        info["missing_inputs"]
        == "backend/.env.example (referenced by backend/create.py), backend/.env.sample (referenced by backend/scripts/setup.sh)"
    )
    doc = dict(published.inspect_commit(repo, sha, [".env.example"]), commit=sha)
    assert "Documentation only" in published.summary(doc)
    assert "backend/.env.example" in published.blocker(doc)
    assert "backend/.env.sample" in published.blocker(doc)
    _write(repo / "backend/.env.example", "API_KEY=change-me")
    _git(repo, "add", "backend/.env.example")
    _git(repo, "commit", "-qm", "include")
    assert not published.references(repo, ["backend/.env.example"], _git(repo, "rev-parse", "HEAD"))


@pytest.mark.parametrize(
    ("source", "body", "path"),
    [
        ("package.json", '{"scripts":{"setup":"cp .env.example .env"}}', ".env.example"),
        ("compose.yaml", 'env_file: ["./my app/.env.example"]', "my app/.env.example"),
        ("setup.py", 'template = Path("backend") / ".env.example"', "backend/.env.example"),
        (
            "web/setup.py",
            'template = Path("config") / "local" / ".env.sample"',
            "web/config/local/.env.sample",
        ),
    ],
)
def test_template_setup_static_paths(repo, source, body, path):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _write(repo / "README.md", "See .env.example")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "setup")
    for rev in (None, _git(repo, "rev-parse", "HEAD")):
        assert published.references(repo, [path, ".env.example"], rev) == [
            f"{path} (referenced by {source})"
        ]


@pytest.mark.parametrize(
    "name, text, found",
    [
        ("a.js", 'execSync("cat api/.env.example");\n', True),
        ("a.py", 'import os\nos.popen("cat api/.env.example")\n', True),
        (
            "compose.yml",
            'services:\n  web:\n    command: sh -c "cp api/.env.example .env && run"\n',
            True,
        ),
        ("package.json", '{"scripts": {"setup": "sh -c \'cp api/.env.example .env\'"}}', True),
        ("dev/devcontainer.json", '{"postCreateCommand": "cp api/.env.example .env"}', True),
        # JSON with comments or a trailing comma is still read. Broken JSON is not.
        ("tsconfig.json", '{\n  // note\n  "x": "api/.env.example"\n}\n', True),
        (
            "dev/devcontainer.json",
            '{\n  // c\n  "postCreateCommand": "cat api/.env.example"\n}\n',
            True,
        ),
        ("dev/devcontainer.json", '{\n  // api/.env.example\n  "name": "x"\n}\n', False),
        ("dev/devcontainer.json", '{\n  "a": ["api/.env.example",], /* c */\n}\n', True),
        # A quoted folder name keeps its space: never the path after the space.
        ("x.json", '{"folder": "my api/.env.example"}', False),
        ("compose.yml", 'services:\n  web:\n    command: cp "my api/.env.example" .env\n', False),
        ("a.py", 'p = Path("my api/.env.example")\n', False),
    ],
)
def test_setup_reference_reads_shell_strings_and_commented_json(repo, name, text, found):
    from polyglot_ai.core.review import published

    _write(repo / name, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "config")
    sha = _git(repo, "rev-parse", "HEAD")
    expected = [f"api/.env.example (referenced by {name})"] if found else []
    for revision in (None, sha):
        assert published.references(repo, ["api/.env.example"], revision) == expected
    assert published.inspect_commit(repo, sha, ["api/.env.example"])["setup_check"] == "checked"


def test_setup_reference_still_fails_closed_on_broken_yaml(repo):
    from polyglot_ai.core.review import published

    _write(repo / "bad.yml", "a: [api/.env.example\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "config")
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), ["api/.env.example"])
    assert result["setup_check"] == "incomplete"


@pytest.mark.parametrize("case", ["staged", "unstaged", "untracked", "ignored_instructions"])
def test_release_requires_clean_checkout_and_tracked_instructions(repo, case):
    _write(repo / ".gitignore", "ignored.md\n")
    _write(repo / "RELEASING.md", "Release steps\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Document release")
    ship.verify_release_checkout(repo, "RELEASING.md")
    if case == "ignored_instructions":
        _write(repo / "ignored.md", "Other instructions")
        with pytest.raises(ship.ShipError):
            ship.verify_release_checkout(repo, "ignored.md")
    else:
        _write(repo / ("new.py" if case == "untracked" else "a.py"), "changed\n")
        if case == "staged":
            _git(repo, "add", "a.py")
        with pytest.raises(ship.ShipError, match="clean checkout"):
            ship.verify_release_checkout(repo, "RELEASING.md")


@pytest.mark.asyncio
async def test_clean_copy_child_cannot_report_its_own_start_failure(repo):
    from polyglot_ai.core.review import published

    _write(
        repo / "check.py",
        'print("Error executing command: migration failed")\nraise SystemExit(1)\n',
    )
    _git(repo, "add", "check.py")
    _git(repo, "commit", "-qm", "add check")
    sha = _git(repo, "rev-parse", "HEAD")
    command = f'"{ship.Path(sys.executable).as_posix()}" check.py'
    result = await published.clean_check(repo, sha, command, lambda: True)
    assert result == "failed"
    record = dict(commit=sha)
    published.record_check(record, sha, command, result)
    assert "failed" in published.blocker(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["temporary_directory", "export", "launch"])
async def test_clean_copy_preparation_errors_have_no_outcome(repo, monkeypatch, stage):
    import asyncio
    from polyglot_ai.core.review import published

    sha = _git(repo, "rev-parse", "HEAD")
    command = f'"{ship.Path(sys.executable).as_posix()}" a.py'

    def unavailable(*args, **kwargs):
        raise PermissionError("unavailable")

    if stage == "temporary_directory":
        monkeypatch.setattr(published.tempfile, "TemporaryDirectory", unavailable)
    elif stage == "export":
        monkeypatch.setattr(published, "_export", unavailable)
    else:
        monkeypatch.setattr(asyncio, "create_subprocess_exec", unavailable)
    with pytest.raises(published.NotRun):
        await published.clean_check(repo, sha, command, lambda: True)


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("compose.yaml", 'env_file: ["./my app/.env.sample"]'),
        ("setup.py", 'path = Path("my app/.env.sample")'),
        ("setup.sh", "cp 'my app/.env.sample' .env"),
    ],
)
def test_quoted_template_is_one_path(repo, source, line):
    from polyglot_ai.core.review import published

    _write(repo / source, line)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "setup")
    for rev in (None, _git(repo, "rev-parse", "HEAD")):
        assert not published.references(repo, ["app/.env.sample"], rev)
        assert published.references(repo, ["my app/.env.sample", "app/.env.sample"], rev) == [
            f"my app/.env.sample (referenced by {source})"
        ]


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("setup.py", 'flag = "#" ; p = ".env.example" # from .env.template'),
        ("setup.sh", 'echo "#"; cp .env.example .env # see .env.template'),
        ("compose.yaml", 'env_file: ".env.example" # or ".env.template"'),
        (
            "setup.ts",
            'const url = "https://example.org"; load(".env.example"); // old .env.template',
        ),
    ],
)
def test_trailing_comment_is_advisory_only(repo, source, line):
    from polyglot_ai.core.review import published

    _write(repo / source, line)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "setup")
    for rev in (None, _git(repo, "rev-parse", "HEAD")):
        notes = []
        refs = published.references(repo, [".env.example", ".env.template"], rev, advisories=notes)
        assert refs == [f".env.example (referenced by {source})"]
        assert notes == [f".env.template (mentioned in {source})"]


@pytest.mark.parametrize(
    ("source", "body", "target"),
    [
        ("package.json", '{"scripts":{"setup":"cat api/.env.example"}}', "api/.env.example"),
        ("setup.py", 'subprocess.run("cat api/.env.example", shell=True)', "api/.env.example"),
        ("setup.js", '/* default */ load(".env.example");', ".env.example"),
        ("setup.ts", 'const x=1; /* old */ read(".env.example"); // next', ".env.example"),
        ("setup.ps1", r"Copy-Item .\config\.env.example .env", "config/.env.example"),
        ("setup.cmd", r'copy "my app\.env.example" .env', "my app/.env.example"),
        ("setup.bat", r"copy .\config\.env.sample .env", "config/.env.sample"),
    ],
)
def test_setup_command_and_platform_paths(repo, source, body, target):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "setup")
    for rev in (None, _git(repo, "rev-parse", "HEAD")):
        assert published.references(repo, [target], rev) == [f"{target} (referenced by {source})"]


def test_block_comment_does_not_swallow_live_references(repo):
    from polyglot_ai.core.review import published

    _write(
        repo / "setup.js", '/*\nload(".env.example")\n*/ load(".env.sample"); /* .env.template */\n'
    )
    _git(repo, "add", "setup.js")
    _git(repo, "commit", "-qm", "setup")
    for rev in (None, _git(repo, "rev-parse", "HEAD")):
        notes = []
        assert published.references(
            repo, [".env.example", ".env.sample", ".env.template"], rev, advisories=notes
        ) == [".env.sample (referenced by setup.js)"]
        assert notes == [
            ".env.example (mentioned in setup.js)",
            ".env.template (mentioned in setup.js)",
        ]


@pytest.mark.parametrize(
    "body",
    [
        r'{"scripts":{"check":"cat \"my app/.env.example\""}}',
        '{"files":["my app/.env.example"]}',
    ],
)
def test_package_quoted_folder_is_not_a_command_prefix(repo, body):
    from polyglot_ai.core.review import published

    _write(repo / "package.json", body)
    assert published.references(repo, ["app/.env.example", "my app/.env.example"]) == [
        "my app/.env.example (referenced by package.json)"
    ]


@pytest.mark.parametrize(
    "source,body,expected",
    [
        ("package.json", '{"config":{"template":"my app/.env.sample"}}', "my app/.env.sample"),
        (
            "composer.json",
            '{"scripts":{"setup":["echo ok", "cat pkg/.env.example"]}}',
            "pkg/.env.example",
        ),
        (
            "package.json",
            '{"scripts":{"setup":"tool --env-file=conf/.env.sample"}}',
            "conf/.env.sample",
        ),
        ("compose.yaml", "services:\n  app:\n    env_file: [conf/.env.sample]", "conf/.env.sample"),
        (
            "compose.YML",
            "env_file:\n  - path: my app/.env.sample\n    required: true",
            "my app/.env.sample",
        ),
        ("compose.yaml", "command: [cat, 'my app/.env.sample']", "my app/.env.sample"),
        ("compose.yaml", "command: [sh, -c, 'cp conf/.env.sample .env']", "conf/.env.sample"),
        (
            "compose.yaml",
            "env_file: &env [conf/.env.sample]\nother: *env\n---\nother: true",
            "conf/.env.sample",
        ),
        ("setup.PS1", r"Copy-Item .\conf\.env.sample .env", "conf/.env.sample"),
        ("setup.CmD", r"copy conf\.env.sample .env", "conf/.env.sample"),
        ("setup.BAT", r"copy conf\.env.sample .env", "conf/.env.sample"),
    ],
)
def test_template_format_and_case_insensitive_discovery(repo, source, body, expected):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    paths = [expected, "app/.env.sample", "cat pkg/.env.example"]
    refs = [f"{expected} (referenced by {source})"]
    assert published.references(repo, paths) == refs
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "configuration")
    sha = _git(repo, "rev-parse", "HEAD")
    _write(repo / source, "{}")
    assert not published.references(repo, paths)
    assert published.references(repo, paths, sha) == refs
    assert published.inspect_commit(repo, sha, paths)["missing_inputs"] == refs[0]


@pytest.mark.parametrize(
    "source,body",
    [
        ("package.json", '{"private":"do-not-print", "file":".env.sample"'),
        ("compose.yml", "private: do-not-print\nenv_file: [.env.sample"),
    ],
)
def test_malformed_setup_blocks_inspection_without_showing_values(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "configuration")
    sha = _git(repo, "rev-parse", "HEAD")
    result = published.inspect_commit(repo, sha, [".env.sample"])
    assert result["setup_check"] == "incomplete" and "do-not-print" not in str(result)
    assert published.blocker(dict(result, commit=sha))


def test_nested_yaml_uses_the_committed_subdirectory(repo):
    from polyglot_ai.core.review import published

    _write(repo / "backend/compose.yml", "env_file: [.env.example]")
    _git(repo, "add", "backend")
    _git(repo, "commit", "-qm", "configuration")
    sha = _git(repo, "rev-parse", "HEAD")
    assert published.references(repo / "backend", [".env.example"], sha) == [
        ".env.example (referenced by compose.yml)"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "summary,expected",
    [
        ("TAP version 13\n1..0\n# tests 0\n# pass 0", "incomplete"),
        ("Ran 0 tests in 0.01s", "incomplete"),
        ("# tests 0\n# tests 3\n# pass 3", "passed"),
        ("", "passed"),
    ],
)
async def test_clean_copy_empty_suite_does_not_clear_failure(repo, summary, expected):
    from polyglot_ai.core.review import published

    _write(repo / "test_suite.py", f"print({summary!r})\n")
    _git(repo, "add", "test_suite.py")
    _git(repo, "commit", "-qm", "test summary")
    sha = _git(repo, "rev-parse", "HEAD")
    cmd = f'"{ship.Path(sys.executable).as_posix()}" test_suite.py'
    record = dict(commit=sha)
    published.record_check(record, sha, cmd, "failed")
    outcome = await published.clean_check(repo, sha, cmd, lambda: True)
    assert outcome == expected
    published.record_check(record, sha, cmd, outcome)
    assert bool(published.blocker(record)) == (expected == "incomplete")


@pytest.mark.parametrize(
    "source,body,target,decoy",
    [
        (
            "devcontainer.json",
            '{"postCreateCommand":["cp","my api/.env.example",".env"]}',
            "my api/.env.example",
            "api/.env.example",
        ),
        (
            "devcontainer.jsonc",
            '{"postCreateCommand":{"prepare":["cp","my api/.env.example",".env"]},}',
            "my api/.env.example",
            "api/.env.example",
        ),
        (
            "devcontainer.json",
            '{"postStartCommand":["bash","-ec","cat api/.env.example"]}',
            "api/.env.example",
            "cat api/.env.example",
        ),
        (
            "composer.json",
            '{"scripts":{"setup":["cat api/.env.example","echo done"]}}',
            "api/.env.example",
            "cat api/.env.example",
        ),
        ("setup.sh", 'sh -c "cat api/.env.example"', "api/.env.example", "cat api/.env.example"),
        (
            "setup.sh",
            "bash -ec 'cat \"my api/.env.example\"'",
            "my api/.env.example",
            "api/.env.example",
        ),
        (
            "compose.yml",
            'command: [sh, -ec, "cat api/.env.example"]',
            "api/.env.example",
            "cat api/.env.example",
        ),
        (
            "compose.yaml",
            'entrypoint: [bash, -ic, "cat api/.env.example"]',
            "api/.env.example",
            "cat api/.env.example",
        ),
        (
            "compose.yml",
            'command: [tool, -c, "my api/.env.example"]',
            "my api/.env.example",
            "api/.env.example",
        ),
        (
            "setup.js",
            """execSync("sh -c 'cat api/.env.example'")""",
            "api/.env.example",
            "cat api/.env.example",
        ),
        ("setup.js", 'runTask("my api/.env.example")', "my api/.env.example", "api/.env.example"),
        (
            "setup.ts",
            'executePlan("my api/.env.example")',
            "my api/.env.example",
            "api/.env.example",
        ),
        ("setup.py", 'runner("my api/.env.example")', "my api/.env.example", "api/.env.example"),
        ("tsconfig.json", '{"file": "a,]/.env.example",}', "a,]/.env.example", "a]/.env.example"),
        (
            "config.JSONC",
            '{"url":"https://example.org", /* settings */ "file":"a,}/.env.example",}',
            "a,}/.env.example",
            "a}/.env.example",
        ),
    ],
)
def test_setup_scan_command_boundaries(repo, source, body, target, decoy):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "configuration")
    sha = _git(repo, "rev-parse", "HEAD")
    for revision in (None, sha):
        assert published.references(repo, [target, decoy], revision) == [
            f"{target} (referenced by {source})"
        ]
    report = published.inspect_commit(repo, sha, [target])
    assert report["setup_scan"] == published.SETUP_SCAN
    assert target in published.blocker(dict(report, commit=sha, excluded=1))


@pytest.mark.parametrize(
    "body",
    [
        '{"name":"private"} /* unfinished .env.example',
        '{"file":".env.example"} /* private',
        '{"file":".env.example","private":[,]}',
        '{"file":".env.example","private":[1,,]}',
    ],
)
def test_setup_scan_invalid_jsonc_never_clears_inspection(repo, body):
    from polyglot_ai.core.review import published

    _write(repo / "settings.jsonc", body)
    _git(repo, "add", "settings.jsonc")
    _git(repo, "commit", "-qm", "invalid configuration")
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), [".env.example"])
    assert result["setup_check"] == "incomplete"
    assert "private" not in str(result)


@pytest.mark.parametrize(
    "source,body,found,mentioned",
    [
        # "#" inside a shell word is code, not a comment.
        ("a.sh", "if [ $# -eq 0 ]; then cp api/.env.example .env; fi\n", True, False),
        ("a.sh", "curl -o x http://h/p#part && cp api/.env.example .env\n", True, False),
        ("a.sh", "echo ready # then copy api/.env.example\n", False, True),
        ("a.py", "x = 1  # api/.env.example\n", False, True),
        # A stray quote elsewhere in the block doesn't stop the inspection.
        (
            "ci.yml",
            "steps:\n  - run: |\n      cp api/.env.example .env\n      cat >> .env <<EOF\n"
            "      OWNER=Bob's\n      EOF\n",
            True,
            False,
        ),
        (
            "ci.yml",
            "steps:\n  - run: |\n      # don't skip\n      cp api/.env.example .env\n",
            True,
            False,
        ),
        ("ci.yml", "steps:\n  - run: cat 'api/.env.example\n", True, False),
        # Windows separators in a command.
        (
            "ci.yml",
            "steps:\n  - shell: pwsh\n    run: Copy-Item api\\.env.example .env\n",
            True,
            False,
        ),
        ("package.json", '{"scripts": {"setup": "copy api\\\\.env.example .env"}}', True, False),
        # Dockerfile and Makefile commands, in both forms.
        ("Dockerfile", 'RUN sh -c "cat api/.env.example"\n', True, False),
        ("Dockerfile", 'RUN ["sh", "-c", "cat api/.env.example"]\n', True, False),
        ("Dockerfile", "# copy api/.env.example first\nRUN echo hi\n", False, True),
        ("Makefile", 'env:\n\t@sh -c "cat api/.env.example"\n', True, False),
        ("Makefile", "ENV_FILE := api/.env.example\n", True, False),
    ],
)
def test_setup_scan_shell_words_quotes_and_build_files(repo, source, body, found, mentioned):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "scripts")
    sha = _git(repo, "rev-parse", "HEAD")
    target = "api/.env.example"
    for revision in (None, sha):
        notes = []
        refs = published.references(
            repo, [target, "cat api/.env.example"], revision, advisories=notes
        )
        assert refs == ([f"{target} (referenced by {source})"] if found else [])
        assert notes == ([f"{target} (mentioned in {source})"] if mentioned else [])
    assert published.inspect_commit(repo, sha, [target])["setup_check"] == "checked"


def test_setup_scan_jsonc_ignores_only_real_comments(repo):
    from polyglot_ai.core.review import published

    _write(
        repo / "settings.jsonc",
        r"""{
        "quoted": "escaped \" // text /* still text",
        // old/.env.example
        "paths": ["new/.env.example", /* trailing */ ],
    }""",
    )
    _git(repo, "add", "settings.jsonc")
    _git(repo, "commit", "-qm", "comments")
    for revision in (None, _git(repo, "rev-parse", "HEAD")):
        notes = []
        assert published.references(
            repo, ["new/.env.example", "old/.env.example"], revision, advisories=notes
        ) == ["new/.env.example (referenced by settings.jsonc)"]
        assert notes == ["old/.env.example (mentioned in settings.jsonc)"]


@pytest.mark.parametrize(
    "source,body",
    [
        ("Dockerfile", 'COPY ["api/.env.example", "ignored/.env.example"]'),
        ("Dockerfile", 'ADD --chown=user \\\n  ["api/.env.example", "/srv/.env"]'),
        ("Dockerfile", "RUN [ -f api/.env.example ] && echo ready"),
        ("Dockerfile", 'run ["sh", "-c", "cat api/.env.example"]'),
        (
            "Dockerfile.dev",
            'RUN --mount=type=cache,target=/cache ["sh", "-c", "cat api/.env.example"]',
        ),
        ("Dockerfile", "COPY --from=builder ignored/.env.example .env\ncopy api/.env.example .env"),
        ("ci.yml", r"command: [powershell, -Command, Copy-Item api\.env.example .env]"),
        (
            "devcontainer.jsonc",
            r'{"postCreateCommand":["powershell","-Command","Copy-Item api\\.env.example .env"]}',
        ),
        (
            "devcontainer.json",
            r'{"postCreateCommand":["cmd.exe","/c","copy api\\.env.example .env"]}',
        ),
        (
            "ci.yml",
            "run: |\n  cat <<EOF\n  Bob's notes\n  EOF\n  cp api/.env.example .env\n  cat <<EOF\n  Pat's notes\n  EOF",
        ),
        ("setup.sh", "cat <<'EOF'\ncp ignored/.env.example .env\nEOF\ncp api/.env.example .env"),
        ("setup.sh", 'cat <<- "EOF"\n\tcat ignored/.env.example\n\tEOF\ncat api/.env.example'),
        ("setup.sh", 'echo "<<EOF"; cat api/.env.example'),
        ("setup.sh", 'cat <<< "text"; cat api/.env.example'),
        ("ci.yml", "run: |\n  echo ready;# cp ignored/.env.example .env\n  cat api/.env.example"),
    ],
)
def test_setup_scan_format_specific_paths(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "setup")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example", "ignored/.env.example", "cat api/.env.example"]
    assert published.references(repo, targets) == [f"api/.env.example (referenced by {source})"]
    _write(repo / source, "")
    assert published.references(repo, targets, sha) == [
        f"api/.env.example (referenced by {source})"
    ]


@pytest.mark.parametrize(
    "source,body",
    [
        # A bit shift is not a heredoc: nothing is skipped and nothing fails.
        ("setup.sh", "SIZE=$((1 << 20))\ncp api/.env.example .env"),
        ("setup.sh", "SIZE=$((1<<20))\ncp api/.env.example .env"),
        ("setup.sh", "if (( flags<<2 > 8 )); then cp api/.env.example .env; fi"),
        ("setup.sh", "x=$(( (a + 1) << b ))\ncp api/.env.example .env"),
        # Unquoted << redirects stdin even for let. Quote the arithmetic expression to shift.
        ("setup.sh", "let x=1<<3\ncp ignored/.env.example .env\n3\ncp api/.env.example .env"),
        ("setup.sh", "let 'x=1<<3'\ncp api/.env.example .env"),
        ("setup.sh", "x=$((1\n << bits))\ncp api/.env.example .env"),
        ("setup.sh", "((flags = (1 + 2)\n << bits))\ncp api/.env.example .env"),
        ("setup.sh", "cat <<123\nignored/.env.example\n123\ncat api/.env.example"),
        ("setup.sh", "bash <<'EOF'\ncat api/.env.example\nEOF\n"),
        ("setup.sh", "env bash -s <<-EOF\n\tcat api/.env.example\n\tEOF"),
        # Wrappers before the shell, with the options of theirs that take a value.
        ("setup.sh", "sudo -u app bash <<EOF\ncp api/.env.example .env\nEOF"),
        (
            "setup.sh",
            "sudo -E -u app -g staff bash -euo pipefail <<EOF\ncp api/.env.example .env\nEOF",
        ),
        ("setup.sh", "time bash <<EOF\ncp api/.env.example .env\nEOF"),
        ("setup.sh", "nice -n 10 nohup sh <<EOF\ncp api/.env.example .env\nEOF"),
        ("setup.sh", "env -u HOME FOO=1 bash <<EOF\ncp api/.env.example .env\nEOF"),
        ("setup.sh", "if ok; then true; else bash <<EOF\ncp api/.env.example .env\nEOF\nfi"),
        # The word after -o names an option, not a script file.
        ("setup.sh", "bash -euo pipefail <<'EOF'\ncp api/.env.example .env\nEOF"),
        ("setup.sh", "bash -e -o pipefail <<EOF\ncp api/.env.example .env\nEOF"),
        ("setup.sh", "bash --norc -O extglob +o posix <<EOF\ncp api/.env.example .env\nEOF"),
        ("setup.sh", "bash --rcfile setup.rc <<EOF\ncp api/.env.example .env\nEOF"),
        ("ci.yml", "run: |\n  bash -euo pipefail <<EOF\n  cp api/.env.example .env\n  EOF\n"),
        ("setup.sh", "sh <<OUT\ncat <<IN\nignored/.env.example\nIN\ncat api/.env.example\nOUT"),
        ("ci.yml", "run: |\n  bash <<EOF\n  cp api/.env.example .env\n  EOF\n"),
        (
            "Dockerfile",
            "RUN --mount=type=bind,source=api/.env.example,target=/tmp/config cat /tmp/config",
        ),
        (
            "Dockerfile",
            'RUN --mount=src=api/.env.example,target=/tmp/config --mount=type=cache,source=ignored/.env.example,target=/cache ["cat", "/tmp/config"]',
        ),
        (
            "Dockerfile",
            "RUN --mount=from=builder,source=ignored/.env.example,target=/tmp/config --mount=source=api/.env.example,target=ignored/.env.example cat /tmp/config",
        ),
        ("Makefile", "ENV_FILE:=api/.env.example#default ignored/.env.example"),
        (
            "Makefile",
            "ENV_FILE?=api/.env.example#default\nenv:\n\t@echo ignored/.env.example#suffix",
        ),
        (
            "Makefile",
            ".ONESHELL:\nenv:\n\tcat <<EOF\n\n\tcp ignored/.env.example .env\n\tEOF\n\tcp api/.env.example .env",
        ),
        ("Makefile", ".ONESHELL:\nenv:\n\tbash <<EOF\n\tcp api/.env.example .env\n\tEOF"),
        ("setup.sh", "echo $((1<<3))\ncp api/.env.example .env\n3\n"),
        # A real heredoc after arithmetic is still skipped.
        (
            "setup.sh",
            "n=$((1<<2))\ncat <<EOF\ncp ignored/.env.example .env\nEOF\ncp api/.env.example .env",
        ),
        (
            "setup.sh",
            "out=$((ls) | wc -l)\ncat <<EOF\nignored/.env.example\nEOF\ncat api/.env.example",
        ),
        # Makefile assignments with no space, and a heredoc that starts on a recipe line.
        ("Makefile", "ENV_FILE:=api/.env.example\n"),
        ("Makefile", "ENV_FILE?=api/.env.example\n"),
        ("Makefile", "export ENV_FILE ::= api/.env.example\n"),
        ("Makefile", "FILES+=api/.env.example\n"),
        ("Makefile", "env:\n\tcp api/.env.example .env && cat >> .env <<EOF\n"),
    ],
)
def test_setup_scan_shell_and_build_inputs(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "setup")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example", "ignored/.env.example"]
    for revision in (None, sha):
        assert published.references(repo, targets, revision) == [
            f"api/.env.example (referenced by {source})"
        ]
    assert published.inspect_commit(repo, sha, targets)["setup_check"] == "checked"


@pytest.mark.parametrize(
    "source,body",
    [
        ("setup.sh", "echo ready;# cp api/.env.example .env"),
        ("Makefile", "env:\n\t@echo ready;# cp api/.env.example .env"),
        ("Dockerfile", '# copy "api/.env.example" first\nRUN echo ready'),
    ],
)
def test_setup_scan_build_advisories(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "comments")
    for revision in (None, _git(repo, "rev-parse", "HEAD")):
        notes = []
        assert not published.references(repo, ["api/.env.example"], revision, advisories=notes)
        assert notes == [f"api/.env.example (mentioned in {source})"]


@pytest.mark.parametrize(
    "source,body",
    [
        ("setup.sh", "cat <<EOF\nprivate api/.env.example\n"),
        ("Dockerfile", 'RUN ["sh", "-c", "cat api/.env.example", "private"'),
        ("Dockerfile", """RUN ["sh", "-c", "cat 'private api/.env.example"]"""),
    ],
)
def test_setup_scan_incomplete_build_input_is_private(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "setup")
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), ["api/.env.example"])
    assert result["setup_check"] == "incomplete"
    assert "private" not in str(result)


@pytest.mark.parametrize(
    "source,body",
    [
        ("setup.sh", "cat <<42\ncp api/.env.example .env\n42\n"),
        ("setup.sh", "bash -c 'cat' <<EOF\ncp api/.env.example .env\nEOF\n"),
        # A wrapper that runs another program, or a shell on another machine.
        ("setup.sh", "sudo -u app cat <<EOF\ncp api/.env.example .env\nEOF\n"),
        ("setup.sh", "sudo tee notes.txt <<EOF\ncp api/.env.example .env\nEOF\n"),
        ("setup.sh", "ssh host sudo bash <<EOF\ncp api/.env.example .env\nEOF\n"),
        ("setup.sh", "time cat <<EOF\ncp api/.env.example .env\nEOF\n"),
        # A script file, an option then a script file, and -c after -o all read stdin as data.
        ("setup.sh", "bash run.sh <<EOF\ncp api/.env.example .env\nEOF\n"),
        ("setup.sh", "bash -o pipefail run.sh <<EOF\ncp api/.env.example .env\nEOF\n"),
        ("setup.sh", "bash -o pipefail -c 'cat' <<EOF\ncp api/.env.example .env\nEOF\n"),
        ("Makefile", ".ONESHELL:\nsetup:\n\tcat <<EOF\n\tapi/.env.example\n\tEOF\n"),
        ("Dockerfile", "RUN --mount=type=cache,target=api/.env.example echo done"),
        (
            "Dockerfile",
            "RUN --mount=type=bind,from=builder,src=api/.env.example,target=/tmp/config cat /tmp/config",
        ),
    ],
)
def test_setup_scan_data_and_other_stages_do_not_block(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "non-local inputs")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example"]
    assert not published.references(repo, targets)
    report = published.inspect_commit(repo, sha, targets)
    assert report["setup_check"] == "checked"
    assert not published.blocker(dict(report, commit=sha, excluded=1))


@pytest.mark.parametrize(
    "source,body",
    [
        ("setup.sh", "bash -euo pipefail > /dev/null <<'END'\ncat api/.env.example\nEND\n"),
        ("setup.sh", "bash 2>errors.log <<'EOF' >>out\ncat api/.env.example\nEOF"),
        ("setup.sh", "cat <<'EOF' | bash\ncat api/.env.example\nEOF"),
        ("setup.sh", "bash <<EOF\necho '$(cat api/.env.example)'\nEOF"),
        ("setup.sh", "cat <<'EOF' | tee /tmp/log | bash -s\ncat api/.env.example\nEOF"),
        (
            "ci.yml",
            "run: |\n  cat <<EOF\n  $(cat api/.env.example)\n  cat ignored/.env.example\n  EOF",
        ),
        ("setup.sh", "cat <<EOF\n$(cat api/.env.example)\n\\$(cat ignored/.env.example)\nEOF"),
        ("setup.sh", "cat <<EOF\n`cat api/.env.example`\nignored/.env.example\nEOF"),
        ("setup.sh", "cat <<'EOF'\n$(cat ignored/.env.example)\nEOF\ncat api/.env.example"),
        ("setup.sh", 'cat <<EOF\n$(cat "$(cat api/.env.example)")\nEOF'),
        (
            "setup.sh",
            "x=$(( 1 +\n $(wc -l <<'EOF'\ncat ignored/.env.example\nEOF\n) ))\ncat api/.env.example",
        ),
        ("setup.sh", "x=$((1 + $(bash <<EOF\nwc -l <api/.env.example\nEOF\n)))"),
        ("Makefile", "# disabled \\\nENV_FILE:=ignored/.env.example\nACTIVE:=api/.env.example"),
        ("Makefile", "ACTIVE:=api/.env.example# disabled \\\nF:=ignored/.env.example"),
        ("Makefile", "ACTIVE:=\\\n api/.env.example#default"),
        (
            "Dockerfile",
            "# escape=`\nFROM alpine\nRUN `\n --mount=type=bind,source=api/.env.example,target=/cfg cat /cfg",
        ),
        (
            "Dockerfile",
            "# syntax=docker/dockerfile:1\n# Escape = `\nFROM alpine\nRUN `\n --mount=src=api/.env.example,target=/cfg `\n --mount=type=cache,source=ignored/.env.example,target=/cache cat /cfg",
        ),
        (
            "Dockerfile",
            "FROM alpine\n# escape=`\nRUN \\\n --mount=src=api/.env.example,target=/cfg cat /cfg",
        ),
    ],
)
def test_setup_scan_execution_context(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "execution contexts")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example", "ignored/.env.example"]
    expected = f"api/.env.example (referenced by {source})"
    assert published.references(repo, targets) == [expected]
    _write(repo / source, "")
    check = published.inspect_commit(repo, sha, targets)
    assert check["setup_check"] == "checked"
    assert check["missing_inputs"] == expected


@pytest.mark.parametrize(
    "source,body",
    [
        ("Makefile", "# disabled \\\nENV_FILE:=api/.env.example\nall:\n\t@echo $(ENV_FILE)\n"),
        ("setup.sh", "x=$(( 1 +\n $(wc -l <<'EOF'\ncat api/.env.example\nEOF\n) ))\n"),
        ("setup.sh", "cat <<'EOF' | wc -l\n$(cat api/.env.example)\nEOF\n"),
        ("setup.sh", "cat <<'EOF'; echo bash\ncat api/.env.example\nEOF\n"),
    ],
)
def test_setup_scan_inactive_contexts_do_not_block(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "inactive contexts")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example"]
    notes = []
    assert not published.references(repo, targets, advisories=notes)
    if source == "Makefile":
        assert notes == ["api/.env.example (mentioned in Makefile)"]
    result = published.inspect_commit(repo, sha, targets)
    assert not published.blocker(dict(result, commit=sha, excluded=1))


@pytest.mark.parametrize(
    "source,body",
    [
        ("setup.sh", "timeout 5 bash <<'EOF'\ncat api/.env.example\nEOF\n"),
        # A shell in a container, another root or under su runs the heredoc.
        ("setup.sh", "docker exec -i web sh <<EOF\ncat api/.env.example\nEOF"),
        ("setup.sh", "docker run --rm -i alpine sh -eu <<EOF\ncat api/.env.example\nEOF"),
        ("setup.sh", "docker compose exec -T web bash <<'EOF'\ncat api/.env.example\nEOF"),
        ("setup.sh", "kubectl exec -i pod -- bash -euo pipefail <<EOF\ncat api/.env.example\nEOF"),
        ("setup.sh", "sudo chroot /mnt /bin/bash <<EOF\ncat api/.env.example\nEOF"),
        ("setup.sh", "busybox sh <<EOF\ncat api/.env.example\nEOF"),
        ("setup.sh", "cat <<EOF | podman exec -i web sh\ncat api/.env.example\nEOF"),
        ("setup.sh", "sudo su - app <<EOF\ncat api/.env.example\nEOF"),
        ("setup.sh", "su app <<EOF\ncat api/.env.example\nEOF"),
        ("setup.sh", "bash 0<<'A' 0<<'B'\ncat ignored/.env.example\nA\ncat api/.env.example\nB"),
        ("setup.sh", "timeout -k 2s --signal TERM 5s env bash -s <<EOF\ncat api/.env.example\nEOF"),
        ("setup.sh", "if bash <<'EOF'\ncat api/.env.example\nEOF\nthen echo ok; fi"),
        ("setup.sh", "while timeout 1s sh <<EOF\ncat api/.env.example\nEOF\ndo break; done"),
        ("setup.sh", "bash <<'A' <<'B'\ncat ignored/.env.example\nA\ncat api/.env.example\nB"),
        ("setup.sh", "bash <<A <<'B'\n$(cat api/.env.example)\nA\necho ok\nB"),
        (
            "setup.sh",
            "cat <<'A' | bash <<'B'\ncat ignored/.env.example\nA\ncat api/.env.example\nB",
        ),
        ("Makefile", "all: ; @echo '#'; cat api/.env.example"),
        ("Makefile", "all: ; @echo abc#def && cat api/.env.example # ignored/.env.example"),
        ("Makefile", ".ONESHELL:\nall: ; @bash <<EOF\n\tcat api/.env.example\n\tEOF"),
        (
            "Dockerfile",
            "FROM alpine\nRUN echo ok \\\\\nRUN --mount=src=api/.env.example,target=/cfg cat /cfg",
        ),
        (
            "Dockerfile",
            "# escape=`\nFROM alpine\nRUN echo ok ``\nRUN --mount=src=api/.env.example,target=/cfg cat /cfg",
        ),
    ],
)
def test_setup_scan_active_recipe_and_stdin(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "active")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example", "ignored/.env.example"]
    expected = f"api/.env.example (referenced by {source})"
    assert published.references(repo, targets) == [expected]
    _write(repo / source, "")
    check = published.inspect_commit(repo, sha, targets)
    assert check["setup_check"] == "checked"
    assert check["missing_inputs"] == expected


@pytest.mark.parametrize(
    "source,body",
    [
        ("setup.sh", "bash <<'ONE' <<'TWO'\ncat api/.env.example\nONE\necho ok\nTWO"),
        ("setup.sh", "bash <<'EOF' </dev/null\ncat api/.env.example\nEOF"),
        ("setup.sh", "cat <<'EOF' | wc -l | bash\ncat api/.env.example\nEOF"),
        ("setup.sh", "cat <<'EOF' | tee /tmp/out | wc -c | bash\ncat api/.env.example\nEOF"),
        ("setup.sh", "timeout 10 cat <<EOF\ncat api/.env.example\nEOF"),
        # The container shell is given its command, so the heredoc is its data.
        (
            "setup.sh",
            "docker exec -i web sh -c 'cat > /tmp/notes' <<EOF\ncat api/.env.example\nEOF",
        ),
        ("setup.sh", "docker exec -i web bash /srv/run.sh <<EOF\ncat api/.env.example\nEOF"),
        ("setup.sh", "docker exec -i web python <<'EOF'\nprint('api/.env.example')\nEOF"),
        ("Makefile", "all: ; @echo ok # cat api/.env.example"),
        ("Makefile", "# target: ; cat api/.env.example"),
    ],
)
def test_setup_scan_overridden_or_transformed_input(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "data")
    sha = _git(repo, "rev-parse", "HEAD")
    assert not published.references(repo, ["api/.env.example"])
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert not published.blocker(dict(result, commit=sha, excluded=1))


@pytest.mark.parametrize(
    "header",
    [
        "cat <<'EOF' | custom-filter | bash",
        "unknown-launcher bash <<'EOF'",
        "su app -c 'echo ready && bash' <<'EOF'",
        "docker exec -i web sh -c '$INTERPRETER' <<'EOF'",
        "docker exec -i web sh -c 'eval bash' <<'EOF'",
        "docker exec -i --unknown-option web bash <<'EOF'",
        "docker attach web <<'EOF'",
        "oc rsh pod <<'EOF'",
        "cat <<'EOF' | kubectl apply -f - | bash",
        "docker start -ai web <<'EOF'",
        "kubectl run tmp --rm -i --image=alpine -- sh <<'EOF'",
        "kubectl debug -i pod --image=busybox -- sh <<'EOF'",
        "docker --unknown-global exec -i web sh <<'EOF'",
        "cat <<'EOF' | sed 's/a/b/' | docker exec -i web sh",
        "bash 3<<'EOF' <&3",
        "$INTERPRETER <<'EOF'",
        "cat <<'EOF' | sed -e 's/x/y/' | sh",
    ],
)
def test_setup_scan_ambiguous_input_is_private_and_recoverable(repo, header):
    from polyglot_ai.core.review import published

    _write(repo / "setup.sh", header + "\ncat api/.env.example # private-marker\nEOF")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "ambiguous")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example"]
    with pytest.raises(published.AmbiguousShell, match="Review its input") as exc:
        published.references(repo, targets)
    result = published.inspect_commit(repo, sha, targets)
    record = dict(result, commit=sha, excluded=1)
    assert result["setup_check"] == "incomplete" and not result["missing_inputs"]
    assert "heredoc" in published.blocker(record)
    assert "Review its input" in published.summary(record)
    assert "private-marker" not in str(exc.value) + str(record) + published.summary(record)
    record.update(published.inspect_commit(repo, sha, []))
    assert "heredoc" in published.blocker(record)
    _write(repo / "setup.sh", "echo ready")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "remove ambiguous input")
    record["commit"] = _git(repo, "rev-parse", "HEAD")
    record.update(published.inspect_commit(repo, record["commit"], []))
    assert not published.blocker(record) and not record["setup_reason"]


@pytest.mark.parametrize(
    "command,active",
    [
        ("docker exec -i bash sh", True),
        ("docker exec -i web echo bash", False),
        ("docker exec -i -u bash -w /srv web /bin/sh -e", True),
        ("docker exec --interactive=true --env SHELL=bash web cat", False),
        ("docker container exec -it -u sh web bash -s", True),
        ("docker exec web sh", False),
        ("docker exec --interactive=false web sh", False),
        ("docker exec -id web bash", False),
        ("docker run --rm alpine sh", False),
        ("docker run --rm -i --entrypoint /bin/bash alpine -s", True),
        ("docker run --rm -i --name bash alpine echo sh", False),
        ("docker compose -f app.yml exec -T bash sh", True),
        ("docker compose exec -T --interactive=false web sh", False),
        ("docker-compose run --rm web bash", True),
        ("docker compose run -d web sh", False),
        ("podman exec --interactive web sh", True),
        ("podman exec web sh", False),
        ("nerdctl run --rm -i alpine bash", True),
        ("kubectl exec -n sh bash -i -c sh -- /bin/bash -s", True),
        ("kubectl exec web -- sh", False),
        ("kubectl exec -i web -- echo bash", False),
        ("oc -n ns exec -it pod -- sh", True),
        ("chroot /mnt/bash /bin/sh", True),
        ("busybox echo sh", False),
        ("su app -c bash", True),
        ("su app -c 'bash -s'", True),
        ("su app --command=bash", True),
        ("su -c 'exec bash 2>/dev/null' app", True),
        ("su -c 'cat >/tmp/notes' app", False),
        ("su --session-command 'echo bash' app", False),
        ("docker exec -i web sh -c 'exec bash'", True),
        ("docker exec -i web sh -c 'exec bash run.sh'", False),
        ("docker exec web sh -c 'exec bash'", False),
        ("bash -c 'exec sh -s'", True),
        ("docker exec -i web sh -c 'cat > /tmp/notes'", False),
        # Subcommands that read stdin themselves never run it as a shell script.
        ("kubectl apply -f -", False),
        ("kubectl -n prod create -f -", False),
        ("docker build -t app -f - .", False),
        ("docker login -u me --password-stdin registry", False),
        ("docker compose -f - up -d", False),
        ("docker stack deploy -c - app", False),
        ("docker secret create env -", False),
        ("sudo docker image load", False),
    ],
)
def test_setup_scan_launcher_stdin(repo, command, active):
    from polyglot_ai.core.review import published

    _write(repo / "setup.sh", command + " <<'EOF'\ncat api/.env.example\nEOF\n")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "launcher")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example"]
    expected = ["api/.env.example (referenced by setup.sh)"] if active else []
    assert published.references(repo, targets) == expected
    _write(repo / "setup.sh", "")
    result = published.inspect_commit(repo, sha, targets)
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == ", ".join(expected)
    assert bool(published.blocker(dict(result, commit=sha, excluded=1))) is active


def test_setup_scan_launcher_context_and_depth():
    from polyglot_ai.core.review.shell_execution import Input, resolve_execution

    context = resolve_execution(["docker", "exec", "-i", "-u", "sh", "bash", "/bin/sh", "-eu"])
    assert (context.target, context.program, context.arguments, context.stdin) == (
        "bash",
        "sh",
        ("-eu",),
        Input.SCRIPT,
    )
    assert resolve_execution(["busybox"] * 16 + ["sh"]).stdin is Input.UNKNOWN
    assert resolve_execution(["su", "-c", "bash", "app"]).target == "app"
    detached = resolve_execution(["docker", "exec", "bash", "sh"])
    assert (detached.target, detached.program, detached.stdin) == ("bash", "sh", Input.DISCARD)


@pytest.mark.parametrize(
    "body",
    [
        "docker build api -f - -t web <<'EOF'\nFROM scratch\nCOPY .env.example /env\nEOF",
        "su app -c 'cat api/.env.example'",
        "su app --command='cat api/.env.example'",
        "bash -o pipefail -c 'cat api/.env.example'",
        "docker exec -i web bash -o pipefail -c 'cat api/.env.example'",
        "echo ready && docker exec web sh -c 'cat api/.env.example'",
        "echo ready\nbash -c 'cat api/.env.example'",
        "bash -c 'exec bash # script' <<'EOF'\ncat api/.env.example\nEOF",
        "docker build -f - . <<'EOF'\nFROM scratch\nCOPY api/.env.example /app/.env\nEOF",
        "docker build -f - . <<'EOF'\nFROM alpine\nRUN <<SH\ncat api/.env.example\nSH\nEOF",
        'docker buildx build --file=- api <<\'EOF\'\nFROM scratch\nCOPY [".env.example", "/etc/env"]\nEOF',
        "cat <<'EOF' | docker build -f- .\nFROM alpine\nRUN --mount=src=api/.env.example,target=/cfg cat /cfg\nEOF",
        "docker compose -f - up <<'EOF'\nservices:\n  app:\n    image: alpine\n    env_file: api/.env.example\nEOF",
        "docker-compose --file=- config <<'EOF'\nservices: {app: {env_file: [api/.env.example]}}\nEOF",
        "docker compose --project-directory api -f - up <<'EOF'\nservices: {app: {env_file: .env.example}}\nEOF",
        "docker stack deploy -c - app <<'EOF'\nservices: {app: {env_file: api/.env.example}}\nEOF",
        "sh -c 'docker compose -f - config' <<'EOF'\nservices: {app: {env_file: api/.env.example}}\nEOF",
    ],
)
def test_setup_scan_format_aware_input(repo, body):
    from polyglot_ai.core.review import published

    _write(repo / "setup.sh", body + "\n")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "stdin")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example", "cat api/.env.example", ".env.example"]
    expected = "api/.env.example (referenced by setup.sh)"
    assert published.references(repo, targets) == [expected]
    _write(repo / "setup.sh", "")
    result = published.inspect_commit(repo, sha, targets)
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == expected


@pytest.mark.parametrize(
    "body",
    [
        "docker exec -i web echo bash -c 'cat api/.env.example'",
        "docker build -f - . <<'EOF'\nFROM alpine\nCOPY --from=builder api/.env.example /target\nEOF",
        "docker compose -f - up <<'EOF'\nservices: {} # api/.env.example\nEOF",
        "docker login --password-stdin <<'EOF'\ncat api/.env.example\nEOF",
        "bash -c 'echo ok # cat api/.env.example'",
    ],
)
def test_setup_scan_input_format_ignores_decoys(repo, body):
    from polyglot_ai.core.review import published

    _write(repo / "setup.sh", body + "\n")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "stdin data")
    sha = _git(repo, "rev-parse", "HEAD")
    assert not published.references(repo, ["api/.env.example"])
    report = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert not published.blocker(dict(report, commit=sha, excluded=1))


@pytest.mark.parametrize(
    "body",
    [
        "sh -c 'echo ready\nexec bash' <<'EOF'\ncat api/.env.example # private-marker\nEOF",
        "docker compose -f - up <<'EOF'\nservices: [api/.env.example, private-marker\nEOF",
        'docker build -f - . <<\'EOF\'\nCOPY ["api/.env.example", "private-marker"\nEOF',
        "cat <<'EOF' | custom-filter | docker compose -f - up\napi/.env.example # private-marker\nEOF",
    ],
)
def test_setup_scan_unresolved_input_is_private(repo, body):
    from polyglot_ai.core.review import published

    _write(repo / "setup.sh", body + "\n")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "ambiguous stdin")
    with pytest.raises(published.ship.ShipError) as error:
        published.references(repo, ["api/.env.example"])
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), ["api/.env.example"])
    assert result["setup_check"] == "incomplete"
    assert "private-marker" not in str(result) + str(error.value)


@pytest.mark.parametrize(
    "words,mode",
    [
        (["docker", "build", "-f", "-", "."], "DOCKERFILE"),
        (["docker", "compose", "-f", "-", "up"], "CONFIGURATION"),
        (["kubectl", "apply", "-f", "-"], "CONFIGURATION"),
        (["docker", "login", "--password-stdin"], "DATA"),
        (["sh", "-c", "exec bash # read input"], "SCRIPT"),
        (["sh", "-c", "echo ready\nexec bash"], "UNKNOWN"),
    ],
)
def test_setup_scan_shared_input_classification(words, mode):
    from polyglot_ai.core.review.shell_execution import resolve_execution

    assert resolve_execution(words).stdin.name == mode


@pytest.mark.parametrize(
    "body,active",
    [
        ("FROM alpine\nRUN <<EOF\ncp api/.env.example .env\nEOF\n", True),
        ("FROM alpine\nRUN <<-EOF\n\tcp api/.env.example .env\n\tEOF\n", True),
        (
            "FROM alpine\nRUN --mount=type=cache,target=/c bash -eu <<'EOF'\ncp api/.env.example .env\nEOF\n",
            True,
        ),
        ("FROM alpine\nRUN --mount=src=api/.env.example,target=/cfg <<EOF\ncat /cfg\nEOF\n", True),
        # The block is a file written into the image, or data for another program.
        ("FROM alpine\nCOPY <<EOF /app/README\ncp api/.env.example .env\nEOF\n", False),
        ("FROM alpine\nRUN cat <<EOF > /notes\ncp api/.env.example .env\nEOF\n", False),
        ("FROM alpine\nRUN python3 <<EOF\nprint('api/.env.example')\nEOF\n", False),
        # A block line that looks like an instruction is still block text.
        ("FROM alpine\nCOPY <<EOF /app/notes\nCOPY api/.env.example /x\nEOF\n", False),
    ],
)
def test_setup_scan_dockerfile_heredoc_blocks(repo, body, active):
    from polyglot_ai.core.review import published

    _write(repo / "Dockerfile", body)
    _git(repo, "add", "Dockerfile")
    _git(repo, "commit", "-qm", "block")
    sha = _git(repo, "rev-parse", "HEAD")
    expected = ["api/.env.example (referenced by Dockerfile)"] if active else []
    assert published.references(repo, ["api/.env.example"]) == expected
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == ", ".join(expected)


def test_setup_scan_unterminated_dockerfile_heredoc_is_incomplete(repo):
    from polyglot_ai.core.review import published

    _write(repo / "Dockerfile", "FROM alpine\nRUN <<EOF\ncp api/.env.example .env\n")
    _git(repo, "add", "Dockerfile")
    _git(repo, "commit", "-qm", "open block")
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), ["api/.env.example"])
    assert result["setup_check"] == "incomplete"


@pytest.mark.parametrize("source", ["Dockerfile", "build.sh"])
@pytest.mark.parametrize(
    "instruction",
    [
        "RUN --mount=type=cache,target=/cache \\\n    <<EOF\ncat api/.env.example\nEOF",
        "RUN --mount=type=cache,target=/cache \\\n# comment\n    bash <<'EOF'\ncat api/.env.example\nEOF",
        "COPY api/.env.example <<EOF /app/\nCOPY ignored/.env.example /x\nEOF",
        "ADD <<'DOC' api/.env.example /app/\nignored/.env.example\nDOC",
        "COPY --chown=app <<A api/.env.example <<B /dest/\nignored/.env.example\nA\nCOPY ignored/.env.example /x\nB",
        "RUN <<A cat >/tmp/a && <<B sh\ncat ignored/.env.example\nA\ncat api/.env.example\nB",
        "RUN <<'A' bash && <<-B cat > /notes\ncat api/.env.example\nA\n\tcat ignored/.env.example\n\tB",
        "RUN <<'EOF' bash -eu\ncat api/.env.example\nEOF",
        "RUN <<EOF\n#!/usr/bin/env bash\ncat api/.env.example\nEOF",
        "RUN echo '<<EOF'\nCOPY api/.env.example /env",
        'RUN ["echo", "<<EOF"]\nCOPY api/.env.example /env',
        'RUN echo "<<NOT_A_BLOCK" && cat api/.env.example',
        "RUN <<EOF cat >/tmp/out\ncat ignored/.env.example\nEOF\nCOPY api/.env.example /env",
        "RUN <<EOF python3\nprint('ignored/.env.example')\nEOF\nCOPY api/.env.example /env",
        "RUN <<EOF\n#!/usr/bin/env python3\nprint('ignored/.env.example')\nEOF\nCOPY api/.env.example /env",
        "RUN --mount=src=api/.env.example,target=/config <<EOF cat >/tmp/out\ncat ignored/.env.example\nEOF",
    ],
)
def test_setup_scan_docker_logical_heredocs(repo, source, instruction):
    from polyglot_ai.core.review import published

    text = "FROM alpine\n" + instruction + "\n"
    if source == "build.sh":
        text = "docker build -f - . <<'DOCKER'\n" + text + "DOCKER\n"
    _write(repo / source, text)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "logical Dockerfile instructions")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example", "ignored/.env.example"]
    expected = f"api/.env.example (referenced by {source})"
    assert published.references(repo, targets) == [expected]
    _write(repo / source, "")
    result = published.inspect_commit(repo, sha, targets)
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == expected
    assert expected in published.blocker(dict(result, commit=sha, excluded=2))


@pytest.mark.parametrize("op", ["RUN <<A cat && <<B bash", "COPY <<A <<B /app/"])
def test_setup_scan_missing_second_docker_terminator_is_private(repo, op):
    from polyglot_ai.core.review import published

    _write(repo / "Dockerfile", f"FROM alpine\n{op}\ntext\nA\nprivate-marker api/.env.example\n")
    _git(repo, "add", "Dockerfile")
    _git(repo, "commit", "-qm", "unterminated second block")
    with pytest.raises(published.ship.ShipError, match="Unterminated Dockerfile") as error:
        published.references(repo, ["api/.env.example"])
    report = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), ["api/.env.example"])
    assert report["setup_check"] == "incomplete"
    assert "private-marker" not in str(error.value) + str(report)


def test_setup_scan_docker_backtick_continuation_before_heredoc(repo):
    from polyglot_ai.core.review import published

    _write(
        repo / "Dockerfile",
        "# escape=`\nFROM alpine\nRUN --mount=type=cache,target=/cache `\n  <<-SH\n\tcat api/.env.example\n\tSH\n",
    )
    _git(repo, "add", "Dockerfile")
    _git(repo, "commit", "-qm", "alternative escape")
    for revision in (None, _git(repo, "rev-parse", "HEAD")):
        assert published.references(repo, ["api/.env.example"], revision) == [
            "api/.env.example (referenced by Dockerfile)"
        ]


@pytest.mark.parametrize("source", ["Dockerfile", "build.sh"])
@pytest.mark.parametrize(
    "instruction",
    [
        "RUN <<END:SCRIPT\ncat api/.env.example\nEND:SCRIPT",
        "RUN <<E'OF'\ncat api/.env.example\nEOF",
        'RUN <<-E"N"D:1 bash\n\tcat api/.env.example\n\tEND:1',
        "RUN <<A:1 cat && <<B'2' sh\ncat ignored/.env.example\nA:1\ncat api/.env.example\nB2",
        "COPY /api/.env.example <<R'EA'DME /app/\nCOPY ignored/.env.example /x\nREADME",
        "ADD ../api/.env.example <<README /app/\nignored/.env.example\nREADME",
        'COPY ["/../../api/.env.example","/env"]',
        "RUN --mount=src=/api/.env.example,target=/config cat /config",
        "ONBUILD RUN <<EOF\ncat api/.env.example\nEOF\nFROM base",
        "ONBUILD COPY <<DOC /app/notes\nCOPY ignored/.env.example /x\nDOC\nCOPY api/.env.example /env",
        "RUN <<EOF\n#!/usr/bin/env python3\nopen('api/.env.example').read()\nprint('ignored/.env.example')\nEOF",
        "RUN <<'END:CODE' python3 -u\nfrom pathlib import Path\nPath('api', '.env.example').read_text()\nEND:CODE",
        "RUN python3 <<EOF\nopen('api/.env.example').read()\nEOF",
        "RUN <<EOF python3\nfrom pathlib import Path\n(Path('api') / '.env.example').read_text()\nEOF",
        "RUN <<EOF node\nconsole.log('ready'); fs.readFileSync('api/.env.example');\nEOF",
        "RUN <<EOF node\nconst fs=require('fs'); fs.readFileSync('api/.env.example');\nconsole.log('ignored/.env.example');\nEOF",
        "RUN <<EOF\n#!/usr/bin/env node\nrequire('fs').readFileSync('api/.env.example');\nEOF",
    ],
)
def test_setup_scan_docker_extended_inputs(repo, source, instruction):
    from polyglot_ai.core.review import published

    text = "FROM alpine AS base\n" + instruction + "\n"
    if source == "build.sh":
        text = "docker build -f - . <<'DOCKER'\n" + text + "DOCKER\n"
    _write(repo / source, text)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "extended instructions")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example", "ignored/.env.example"]
    expected = f"api/.env.example (referenced by {source})"
    notes = []
    assert published.references(repo, targets, advisories=notes) == [expected]
    assert notes == []
    _write(repo / source, "")
    check = published.inspect_commit(repo, sha, targets)
    assert check["setup_check"] == "checked" and check["missing_inputs"] == expected
    assert not check["setup_advisory"]


@pytest.mark.parametrize("source", ["Dockerfile", "build.sh"])
@pytest.mark.parametrize(
    "trigger",
    [
        "RUN <<E'OF'\ncat api/.env.example\nEOF",
        "COPY /api/.env.example <<DOC /app/\nCOPY ignored/.env.example /x\nDOC",
        "ADD ../api/.env.example /app/template",
    ],
)
def test_setup_scan_docker_onbuild_advisory(repo, source, trigger):
    from polyglot_ai.core.review import published

    text = "FROM alpine AS base\nONBUILD " + trigger + "\n"
    targets = ["api/.env.example", "ignored/.env.example"]
    if source == "build.sh":
        text = "docker build -f - context <<'DOCKER'\n" + text + "DOCKER\n"
        targets = ["context/" + t for t in targets]
    _write(repo / source, text)
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "deferred")
    sha = _git(repo, "rev-parse", "HEAD")
    notes = []
    assert not published.references(repo, targets, advisories=notes)
    assert notes == [f"{targets[0]} (deferred ONBUILD in {source})"]
    _write(repo / source, "")
    record = dict(published.inspect_commit(repo, sha, targets), commit=sha, excluded=2)
    assert record["setup_advisory"] == notes[0]
    assert "downstream" in published.summary(record)
    assert "Documentation only" not in published.summary(record)
    assert not published.blocker(record)


@pytest.mark.parametrize(
    "body",
    [
        "RUN <<EOF\n#!/usr/bin/ruby\nFile.read('api/.env.example') # private-marker\nEOF",
        "ONBUILD RUN <<END:SCRIPT\ncat api/.env.example # private-marker",
    ],
)
def test_setup_scan_docker_unresolved_interpreter_or_block(repo, body):
    from polyglot_ai.core.review import published

    _write(repo / "Dockerfile", "FROM alpine\n" + body + "\n")
    _git(repo, "add", "Dockerfile")
    _git(repo, "commit", "-qm", "unsupported")
    with pytest.raises(published.ship.ShipError) as error:
        published.references(repo, ["api/.env.example"])
    sha = _git(repo, "rev-parse", "HEAD")
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert result["setup_check"] == "incomplete"
    assert "private-marker" not in str(error.value) + str(result)


@pytest.mark.parametrize(
    "body,active",
    [
        ("import shutil\nshutil.copy('api/.env.example', '.env')", True),
        ("import shutil\nshutil.copyfile(src='api/.env.example', dst='.env')", True),
        ("from shutil import move\nmove('api/.env.example', '.env')", True),
        ("import os\nos.rename('api/.env.example', '.env')", True),
        ("import os\nos.replace('api/.env.example', '.env')", True),
        ("import os\nif os.path.exists('api/.env.example'): pass", True),
        (
            "from pathlib import Path\nimport shutil\nshutil.copy(Path('api') / '.env.example', '.env')",
            True,
        ),
        # A string method that shares a name with a file call is not file access.
        ("print('see api/.env.example'.replace('see ', ''))", False),
        ("names = ['a']\nnames.remove('api/.env.example')", False),
        # The shell fills in the value, or the script is Python 2: read it line by line.
        ("x = $COUNT\nopen('api/.env.example')", True),
        ("print 'ready'\nshutil.copy('api/.env.example', '.env')", True),
        ("if True:\nopen('api/.env.example')", True),
        ("x = $COUNT\nprint('copy api/.env.example to .env')", False),
        ("x = $COUNT\n# open('api/.env.example')", False),
    ],
)
def test_setup_scan_python_heredoc_file_calls(repo, body, active):
    from polyglot_ai.core.review import published

    _write(repo / "setup.sh", "python3 <<EOF\n" + body + "\nEOF\n")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "python")
    sha = _git(repo, "rev-parse", "HEAD")
    expected = ["api/.env.example (referenced by setup.sh)"] if active else []
    assert published.references(repo, ["api/.env.example"]) == expected
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == ", ".join(expected)


def test_setup_scan_unparseable_python_block_is_read_by_line_and_private(repo):
    from polyglot_ai.core.review import published

    body = "RUN <<EOF python3\nopen('api/.env.example' # private-marker\nEOF"
    _write(repo / "Dockerfile", "FROM alpine\n" + body + "\n")
    _git(repo, "add", "Dockerfile")
    _git(repo, "commit", "-qm", "broken python")
    sha = _git(repo, "rev-parse", "HEAD")
    expected = "api/.env.example (referenced by Dockerfile)"
    assert published.references(repo, ["api/.env.example"]) == [expected]
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert result["setup_check"] == "checked" and result["missing_inputs"] == expected
    assert "private-marker" not in str(result)


@pytest.mark.parametrize("source", ["setup.sh", "Dockerfile"])
@pytest.mark.parametrize(
    "script,required",
    [
        ("x = $COUNT\nprint(open('api/.env.example').read())", True),
        (
            "p='api/.env.example' if flag else 'other'\nmode='w' if flag else 'r'\nopen(p,mode)",
            False,
        ),
        (
            "p='api/.env.example' if flag else 'other'\nmode='r' if not flag else 'w'\nopen(p,mode)",
            False,
        ),
        (
            "p='api/.env.example' if flag else 'other'\nflag=False\nmode='w' if flag else 'r'\nopen(p,mode)",
            True,
        ),
        ("x=$((1+1))\np='api/.env.example'\nif False:\n p='other'\nopen(p)", True),
        ("p='api/.env.example'\nfor x in []:\n p='other'\nopen(p)", True),
        ("p='api/.env.example'\nfor x in [1]:\n p='other'\nopen(p)", False),
        ("p='api/.env.example'\nfor x in dynamic:\n p='other'\nopen(p)", True),
        ("for name in ['other','api/.env.example']:\n open(name)", True),
        ("p='api/.env.example'\nwhile False:\n p='other'\nopen(p)", True),
        ("for i in range(2):\n continue\n open('api/.env.example')", False),
        ("for i in [1]:\n break\nelse:\n open('api/.env.example')", False),
        ("for i in []:\n break\nelse:\n open('api/.env.example')", True),
        ("while True:\n try:\n  break\n finally:\n  p='api/.env.example'\nopen(p)", True),
        ("def f():\n return\n open('api/.env.example')\nf()", False),
        ("def f():\n try:\n  return\n finally:\n  open('api/.env.example')\nf()", True),
        (
            "def f():\n try:\n  raise ValueError()\n finally:\n  return\n open('api/.env.example')\nf()",
            False,
        ),
        (
            "p='other'\ntry:\n try:\n  raise ValueError()\n finally:\n  p='api/.env.example'\nexcept ValueError:\n open(p)",
            True,
        ),
        (
            "p='api/.env.example'\ntry:\n try:\n  raise ValueError()\n finally:\n  p='other'\nexcept ValueError:\n open(p)",
            False,
        ),
        (
            "try:\n raise ValueError()\nexcept ValueError:\n pass\nelse:\n open('api/.env.example')",
            False,
        ),
        ("enabled=False\nif (enabled:=True): pass\nif enabled: open('api/.env.example')", True),
        ("enabled=True\nif (enabled:=False): pass\nif enabled: open('api/.env.example')", False),
        ("if (p:='api/.env.example'):\n open(p)", True),
        ("open(p:='api/.env.example')", True),
        (
            "import subprocess\nargs=['cp']\nargs.append('other' if flag else 'base')\nargs.append('api/.env.example')\nsubprocess.run(args)",
            False,
        ),
        (
            "import fileinput\nfiles=[]\nfiles.append('api/.env.example')\nfileinput.input(files)",
            True,
        ),
        (
            "import subprocess\nargs=['cat']\nargs.append('api/.env.example')\nsubprocess.run(args)",
            True,
        ),
        (
            "import subprocess\nargs=['cat','other']\nargs[1]='api/.env.example'\nsubprocess.run(args)",
            True,
        ),
        (
            "import subprocess\nargs=['cat','api/.env.example']\nargs[-1]='other'\nsubprocess.run(args)",
            False,
        ),
        (
            "import subprocess\nargs=['cat']\nother=args\nother.extend(['api/.env.example'])\nsubprocess.run(args)",
            True,
        ),
        ("import subprocess\nargs=['cat']\nargs+=['api/.env.example']\nsubprocess.run(args)", True),
        (
            "import subprocess\nargs=['cat','api/.env.example']\nargs.pop()\nsubprocess.run(args)",
            False,
        ),
        (
            "import subprocess\nargs=['cat','other']\nargs.insert(1,'api/.env.example')\nsubprocess.run(args)",
            True,
        ),
        (
            "from pathlib import Path\nread,*rest=[Path('api/.env.example').read_text,1]\nread()",
            True,
        ),
        (
            "from pathlib import Path\n*rest,read=[1,Path('api/.env.example').read_text]\nread()",
            True,
        ),
        (
            "from pathlib import Path\nwrite,*rest=[Path('api/.env.example').write_text]\nwrite('data')",
            False,
        ),
        ("open('api/.env.example' if flag else 'other','w' if flag else 'r')", False),
        ("open('api/.env.example' if flag else 'other',mode='r' if not flag else 'w')", False),
        ("open('api/.env.example' if flag else 'other','r' if flag else 'w')", True),
        ("open('api/.env.example' if flag else 'other','w' if different else 'r')", True),
        (
            "import subprocess,os\nsubprocess.run(['cp',os.getenv('SRC','other'),'api/.env.example'])",
            False,
        ),
        ("import subprocess\nsubprocess.run(['mv',src,'api/.env.example'])", False),
        ("x=${COUNT:-1+1}\np='api/.env.example'\nif False:\n p='other'\nopen(p)", True),
        ("print 'ready'\nif False:\n open('api/.env.example')", False),
        ("from pathlib import Path\nread=Path('api/.env.example').read_text\nread()", True),
        (
            "from pathlib import Path\np=Path('api/.env.example')\nr=p.read_bytes\np=Path('other')\nr()",
            True,
        ),
        ("from pathlib import Path\np=Path('api/.env.example')\nr=p.open\nr('w')", False),
        ("from pathlib import Path\nr=Path('api/.env.example').read_text\nr=print\nr()", False),
        (
            "import os\nflags=os.O_CREAT\nflags, mode=os.O_RDONLY,0o600\nos.open('api/.env.example',flags,mode)",
            True,
        ),
        (
            "import os\nflags=os.O_RDONLY\nflags, mode=os.O_CREAT,0o600\nos.open('api/.env.example',flags,mode)",
            False,
        ),
        ("p,q='api/.env.example','other'\np,q=q,p\nopen(q)", True),
        (
            "import os\nflags=os.O_CREAT\nflags, mode=get_settings()\nos.open('api/.env.example',flags,mode)",
            True,
        ),
        (
            "import subprocess, os\nsubprocess.run(['cp','api/.env.example',os.getenv('OUT','out')],check=True)",
            True,
        ),
        ("import subprocess\ncmd=['cp','base','api/.env.example']\nsubprocess.run(cmd)", False),
        ("import subprocess\ncmd=['cat',other,'api/.env.example']\nsubprocess.run(cmd)", True),
        ("p='api/.env.example'\ntry:\n int('1')\nexcept ValueError:\n p='other'\nopen(p)", True),
        ("try:\n f()\nexcept ValueError:\n p='api/.env.example'\nelse:\n p='other'\nopen(p)", True),
        (
            "try:\n p='api/.env.example'\n f()\nexcept ValueError:\n pass\nelse:\n p='other'\nopen(p)",
            True,
        ),
        (
            "try:\n p='api/.env.example'\nexcept ValueError:\n pass\nfinally:\n p='other'\nopen(p)",
            False,
        ),
        (
            "if flag:\n p='api/.env.example'\n mode='w'\nelse:\n p='other'\n mode='r'\nopen(p,mode)",
            False,
        ),
        (
            "if flag:\n p='api/.env.example'\n mode='r'\nelse:\n p='other'\n mode='w'\nopen(p,mode)",
            True,
        ),
        ("p,mode=('api/.env.example','w') if flag else ('other','r')\nopen(p,mode)", False),
        (
            "import os\nif flag:\n p,flags='api/.env.example',os.O_CREAT\nelse:\n p,flags='other',os.O_RDONLY\nos.open(p,flags)",
            False,
        ),
        ("x = ${COUNT:-1}\nopen(\n 'api/.env.example'\n)", True),
        ("print 'legacy'\nopen(\n 'api/.env.example',\n 'w'\n)", False),
        ("print 'legacy'\nopen(\n 'api/.env.example'\n)", True),
        ("p='api/.env.example'\nif False:\n p='other'\nopen(p)", True),
        ("p='other'\nif False:\n p='api/.env.example'\nopen(p)", False),
        ("p='api/.env.example'\nif flag:\n p='other'\nopen(p)", True),
        ("if flag:\n p='api'\nelse:\n p='other'\nopen(Path(p)/'.env.example')", True),
        ("p='api/.env.example' if flag else 'other'\nopen(p)", True),
        ("from pathlib import Path\np: Path = Path('api/.env.example')\np.read_text()", True),
        ("from pathlib import Path\np: Path = Path('api/.env.example')\np.write_text('a')", False),
        ("import shutil\ncp=shutil.copy\ncp('api/.env.example','out')", True),
        ("import shutil as s\ncp=s.copy\ncp('base','api/.env.example')", False),
        ("from shutil import copy as cp\nif flag:\n cp=print\ncp('api/.env.example','out')", True),
        ("import fileinput\nprint(next(fileinput.input('api/.env.example')))", True),
        ("from fileinput import input as lines\nlines(files=['other','api/.env.example'])", True),
        ("import fileinput as f\nf.FileInput(files=('api/.env.example',))", True),
        ("import os\nflags=os.O_CREAT|os.O_WRONLY\nos.open('api/.env.example',flags)", False),
        ("import os\nflags=os.O_CREAT\nflags=os.O_RDONLY\nos.open('api/.env.example',flags)", True),
        (
            "import os\nflags=os.O_CREAT\nif flag:\n flags=os.O_RDONLY\nos.open('api/.env.example',flags)",
            True,
        ),
        (
            "import os\nflags=os.O_CREAT\nif flag:\n flags=os.O_CREAT|os.O_APPEND\nos.open('api/.env.example',flags)",
            False,
        ),
        ("x = $COUNT\nprint('ready'); open('api/.env.example')", True),
        ("print open('api/.env.example').read()", True),
        ("x = $COUNT\nprint('api/.env.example')", False),
        ("print 'api/.env.example'", False),
        ("from shutil import copy as cp\ncp('api/.env.example','.env')", True),
        ("import os as fs\nfs.stat('api/.env.example')", True),
        ("from os.path import exists as present\nprint(present('api/.env.example'))", True),
        ("import os.path as paths\npaths.isfile('api/.env.example')", True),
        (
            "from shutil import copyfile as cp\nx = $COUNT\ncp(src='api/.env.example', dst='.env')",
            True,
        ),
        ("from shutil import copy as cp\nx = $COUNT\ncp('base', 'api/.env.example')", False),
        ("import shutil as sh\nsh.copy2(src='base',dst='api/.env.example')", False),
        ("import shutil\nshutil.copy('defaults.txt','api/.env.example')", False),
        ("import shutil\nshutil.copystat('base','api/.env.example')", True),
        ("from os import replace as mv\nmv('api/.env.example','other')", True),
        ("import os as fs\nfs.rename('src','api/.env.example')", False),
        ("from pathlib import Path as P\np=P('api') / '.env.example'\np.write_text('new')", False),
        ("from pathlib import Path as P\nprint((P('api') / '.env.example').read_text())", True),
        ("from pathlib import Path\nprint(Path('api/.env.example').name)", False),
        ("from pathlib import Path\nPath('api/.env.example').open(mode='wb')", False),
        ("from pathlib import Path\nPath('api/.env.example').open('r+')", True),
        (
            "from pathlib import Path\nPath('api/.env.example').write_text(open('base').read())",
            False,
        ),
        ("from pathlib import Path\nPath('out').write_text(open('api/.env.example').read())", True),
        ("import os as fs\nfs.open('api/.env.example',fs.O_WRONLY|fs.O_CREAT)", False),
        ("import os\nos.open('api/.env.example',os.O_WRONLY)", True),
        ("import io as f\nf.open('api/.env.example',mode='a+')", False),
        ("open('api/.env.example','w').write('generated')", False),
        ("open(file='api/.env.example',mode='x+')", False),
        ("open('api/.env.example', 'rb+')", True),
        ("open('api/.env.example', mode=chosen_mode)", True),
        ("x = $COUNT\nprint(open('api/.env.example','w'))", False),
        ("x = $COUNT\nprint('ready'); open('api/.env.example','a')", False),
        ("from shutil import copy as cp\ncp = print\ncp('api/.env.example')", False),
        ("from shutil import copy as cp\ndef f(cp):\n    cp('api/.env.example')", False),
        ("from shutil import copy as cp\ndef f():\n    cp('api/.env.example', 'out')", True),
    ],
)
def test_setup_scan_python_access_roles(repo, source, script, required):
    from polyglot_ai.core.review import published

    header = "FROM alpine\nRUN " if source == "Dockerfile" else "COUNT=1\n"
    _write(repo / source, header + "python3 <<EOF\n" + script + "\nEOF\n")
    # The alternate branch is satisfied. Only api/ is missing.
    _write(repo / "other/.env.example", "TOKEN=change-me")
    _git(repo, "add", source, "other/.env.example")
    _git(repo, "commit", "-qm", "Python access")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = ["api/.env.example"]
    expected = [f"api/.env.example (referenced by {source})"] if required else []
    assert published.references(repo, targets) == expected
    _write(repo / source, "")
    result = published.inspect_commit(repo, sha, targets)
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == ", ".join(expected)
    assert bool(published.blocker(dict(result, commit=sha, excluded=1))) is required


def test_setup_scan_python_source_and_destination_are_distinct(repo):
    from polyglot_ai.core.review import published
    from polyglot_ai.core.review.python_access import FileAccess, inspect_python

    script = "from shutil import copyfile as cp\ncp(src='src/.env.example',dst='out/.env.example')\nopen('existing/.env.example','r+')"
    assert inspect_python(script).accesses == [
        ("src/.env.example", FileAccess.READ),
        ("out/.env.example", FileAccess.WRITE),
        ("existing/.env.example", FileAccess.READ_WRITE),
    ]
    _write(
        repo / "build.sh",
        "docker build -f - . <<'BUILD'\nFROM python\nRUN <<PY python3\n" + script + "\nPY\nBUILD\n",
    )
    _git(repo, "add", "build.sh")
    _git(repo, "commit", "-qm", "inline script")
    for tree in (None, _git(repo, "rev-parse", "HEAD")):
        assert published.references(
            repo, ["src/.env.example", "out/.env.example", "existing/.env.example"], tree
        ) == [
            "existing/.env.example (referenced by build.sh)",
            "src/.env.example (referenced by build.sh)",
        ]


@pytest.mark.parametrize("prefix", ["x = $COUNT", "x = ${COUNT}", "print 'legacy'"])
def test_setup_scan_python_fallback_preserves_argument_roles(prefix):
    from polyglot_ai.core.review.python_access import inspect_python

    script = "\n".join(
        [
            "from shutil import copy as cp",
            prefix,
            "print(open('api/.env.example').read())",
            "print('ready'); cp('other/.env.example', 'out/.env.example')",
            "text = 'literal/.env.example'",
            "print(text.replace('literal','example'))",
        ]
    )
    result = inspect_python(script)
    assert [path for path, access in result.accesses if access.requires_input] == [
        "api/.env.example",
        "other/.env.example",
    ]


def test_setup_scan_python_multiline_fallback():
    from polyglot_ai.core.review.python_access import inspect_python, FileAccess

    script = "import shutil as files\nx = $COUNT\nfiles.copyfile(\n src='src/.env.example',\n dst='dst/.env.example',\n)"
    assert inspect_python(script).accesses == [
        ("src/.env.example", FileAccess.READ),
        ("dst/.env.example", FileAccess.WRITE),
    ]


@pytest.mark.parametrize("source", ["setup.sh", "Dockerfile"])
def test_setup_scan_python_unresolved_binding_is_incomplete(repo, source):
    from polyglot_ai.core.review import published

    header = "FROM alpine\nRUN " if source == "Dockerfile" else ""
    _write(
        repo / source,
        header + "python3 <<EOF\np='api/.env.example'\nopen(p,  # private-marker\nEOF\n",
    )
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "unresolved access")
    sha = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(ship.ShipError, match="Could not parse setup file"):
        published.references(repo, ["api/.env.example"])
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert result["setup_check"] == "incomplete"
    assert "private-marker" not in str(result)
    assert published.blocker(dict(result, commit=sha, excluded=1))


def test_setup_scan_python_branch_inputs_and_bound_expansion():
    from polyglot_ai.core.review.python_access import FileAccess, inspect_python

    script = "if flag:\n p='api/.env.example'\nelse:\n p='app/.env.example'\nopen(p)"
    assert inspect_python(script).accesses == [
        ("api/.env.example", FileAccess.READ),
        ("app/.env.example", FileAccess.READ),
    ]
    with pytest.raises(ValueError, match="expansion"):
        # Independent expressions still exceed the path expansion budget.
        parts = ", ".join(f"'a' if flag{i} else 'b'" for i in range(7))
        inspect_python(f"open(Path({parts}))")
    # A repeated variable has only two outcomes, not 2**7.
    result = inspect_python("p = 'a' if flag else 'b'\nopen(Path(p,p,p,p,p,p,p,'.env.example'))")
    assert len(result.accesses) == 2


@pytest.mark.parametrize(
    "flags,required",
    [
        ("flags=os.O_WRONLY\nflags |= os.O_CREAT", False),
        ("flags=os.O_CREAT\nflags &= ~os.O_CREAT", True),
        ("flags=os.O_CREAT if flag else os.O_RDONLY", True),
        ("flags=os.O_CREAT if flag else os.O_WRONLY|os.O_CREAT", False),
    ],
)
def test_setup_scan_python_updated_flags(flags, required):
    from polyglot_ai.core.review.python_access import inspect_python

    result = inspect_python(f"import os\n{flags}\nos.open('api/.env.example', flags)")
    assert result.accesses
    assert any(role.requires_input for _, role in result.accesses) is required


def test_setup_scan_python_unknown_directory_only_blocks_inputs():
    from polyglot_ai.core.review.python_access import inspect_python

    script = "from pathlib import Path\np = Path(root) / '.env.example'\n"
    assert not inspect_python(script + "print(p.name)\np.write_text('output')").accesses
    with pytest.raises(ValueError, match="Unresolved"):
        inspect_python(script + "p.read_text()")


@pytest.mark.parametrize("source", ["setup.sh", "Dockerfile"])
def test_setup_scan_python_state_overflow_names_the_template(repo, source):
    from polyglot_ai.core.review import published

    header = "FROM alpine\nRUN " if source == "Dockerfile" else ""
    branches = "".join(f"if flag{i}:\n x{i}='a'\nelse:\n x{i}='b'\n" for i in range(7))
    _write(
        repo / source,
        header + "python3 <<EOF\n" + branches + "open('api/.env.example') # private-marker\nEOF\n",
    )
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "too many states")
    sha = _git(repo, "rev-parse", "HEAD")
    # Too many states to follow: every template literal is named instead.
    expected = f"api/.env.example (referenced by {source})"
    assert published.references(repo, ["api/.env.example"]) == [expected]
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert result["setup_check"] == "checked" and result["missing_inputs"] == expected
    assert "private-marker" not in str(result)
    assert published.blocker(dict(result, commit=sha, excluded=1))


def test_setup_scan_python_equivalent_states_collapse():
    from polyglot_ai.core.review.python_access import inspect_python, FileAccess

    script = "if choose():\n p='api/.env.example'\nelse:\n p='api/.env.example'\n" * 80
    assert inspect_python(script + "open(p)").accesses == [("api/.env.example", FileAccess.READ)]


def test_setup_scan_python_unrepairable_control_flow():
    from polyglot_ai.core.review.python_access import inspect_python

    with pytest.raises(ValueError, match="control flow"):
        inspect_python("x = ???\np='api/.env.example'\nif False:\n p='other'\nopen(p)")


def test_setup_scan_python_nested_exception_snapshot():
    from polyglot_ai.core.review.python_access import inspect_python, FileAccess

    result = inspect_python(
        "p='other'\ntry:\n if flag:\n  p='api/.env.example'\n  f()\n  p='other'\nexcept ValueError:\n open(p)"
    )
    assert result.accesses == [("api/.env.example", FileAccess.READ)]


@pytest.mark.parametrize(
    "head", ["for i in [0]:", "while flag:", "class Setup:", "with context():"]
)
def test_setup_scan_python_nested_statement_budget(head):
    from polyglot_ai.core.review.python_access import inspect_python

    with pytest.raises(ValueError, match="work limit"):
        inspect_python(head + "\n" + " pass\n" * 65537 + "open('api/.env.example')")


@pytest.mark.parametrize(
    "script",
    [
        "match value:\n case _: open('api/.env.example')",
        "import subprocess\nargs=['cat','other']\nargs[i]='api/.env.example'\nsubprocess.run(args)",
        "args=[]\nwhile flag:\n args.append('api/.env.example')",
    ],
)
def test_setup_scan_python_unsupported_or_unbounded_names_the_template(repo, script):
    from polyglot_ai.core.review import published

    _write(repo / "setup.sh", "python3 <<EOF\n" + script + " # private-marker\nEOF\n")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "unsupported")
    sha = _git(repo, "rev-parse", "HEAD")
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == "api/.env.example (referenced by setup.sh)"
    assert "private-marker" not in str(result)
    assert published.blocker(dict(result, commit=sha, excluded=1))


T_COPY = "shutil.copy('api/.env.example', '.env')"


@pytest.mark.parametrize(
    "script,outcome",
    [
        # A default argument is one of the values the parameter can hold.
        (
            "import shutil\ndef setup(src='api/.env.example'):\n shutil.copy(src, '.env')\nsetup()",
            True,
        ),
        ("import shutil\ndef setup(*, src='api/.env.example'):\n shutil.copy(src, '.env')", True),
        (
            "import shutil\ndef setup(a, src='api/.env.example', dst='.env'):\n shutil.copy(src, dst)",
            True,
        ),
        ("import shutil\ndef setup(dst='api/.env.example'):\n shutil.copy('base', dst)", False),
        ("def show(name='api/.env.example'):\n print(name)", False),
        # Code the tracker cannot follow no longer hides a plain reference.
        ("import sys, shutil\nargs = ['-q']\nargs.extend(sys.argv[1:])\n" + T_COPY, True),
        ("import os, shutil\npaths = ['a']\npaths += os.listdir('.')\n" + T_COPY, True),
        (
            "import os, shutil\n"
            + "".join(f"if os.environ.get('F{n}'):\n v{n} = True\n" for n in range(7))
            + T_COPY,
            True,
        ),
        ("import sys, shutil\nmatch sys.argv[1]:\n case 'a':\n  pass\n" + T_COPY, True),
        ("import os\nmatch x:\n case _:\n  os.system('cp api/.env.example .env')", True),
        # In that reading a printed path is still only text...
        ("match x:\n case _:\n  print('copy api/.env.example to .env')", False),
        # ...and a template joined to something unknown stays unresolved.
        ("match x:\n case _:\n  open(base / 'api/.env.example')", None),
        ("match x:\n case _:\n  open(f'{root}/api/.env.example')", None),
    ],
)
def test_setup_scan_python_defaults_and_flat_fallback(repo, script, outcome):
    from polyglot_ai.core.review import published

    _write(repo / "setup.sh", "python3 <<'EOF'\n" + script + "\nEOF\n")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "python fallback")
    sha = _git(repo, "rev-parse", "HEAD")
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    if outcome is None:
        assert result["setup_check"] == "incomplete"
        return
    expected = "api/.env.example (referenced by setup.sh)" if outcome else ""
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == expected


@pytest.mark.parametrize(
    "files,active",
    [
        # A variable in front of the path: the folder is unknown, the tail is not.
        ({"setup.sh": 'cp "${ROOT}/api/.env.example" .env'}, True),
        ({"setup.sh": 'cp "$(dirname "$0")/api/.env.example" .env'}, True),
        ({"setup.sh": 'cp "$(git rev-parse --show-toplevel)/api/.env.example" .env'}, True),
        ({"setup.sh": 'DIR=api\ncp "$DIR/.env.example" .env'}, True),
        ({"Makefile": "env:\n\tcp $(ROOT)/api/.env.example .env"}, True),
        ({"setup.sh": 'cp "${ROOT}/web/.env.example" .env'}, False),
        ({"setup.sh": 'cp "$ROOT/notapi/.env.example" .env'}, False),
        # The script moves into a folder and names the template from there.
        ({"setup.sh": "cd api && cp .env.example .env"}, True),
        ({"setup.sh": "cd api\ncp .env.example .env"}, True),
        ({"setup.sh": "(cd api; cp .env.example .env)"}, True),
        ({"setup.sh": "pushd api\ncp .env.example .env\npopd"}, True),
        ({"setup.sh": 'cd "$APP"\ncp .env.example .env'}, True),
        ({"setup.sh": "cd services\ncd ../api\ncp .env.example .env"}, True),
        ({"setup.sh": "cd web && cp .env.example .env"}, False),
        ({"setup.sh": "if cd api; then cp .env.example .env; fi"}, True),
        ({"setup.sh": 'cp "$HOME/.env.example" .env'}, False),
        (
            {
                ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n      - run: cp .env.example .env\n  b:\n    steps:\n      - run: ls\n        working-directory: api\n"
            },
            False,
        ),
        (
            {
                ".github/workflows/ci.yml": "defaults:\n  run:\n    working-directory: api\njobs:\n  a:\n    steps:\n      - run: cp .env.example .env\n"
            },
            True,
        ),
        ({"setup.sh": "cp .env.example .env\ncd api"}, False),
        ({"Makefile": "env:\n\tcd api && cp .env.example .env"}, True),
        ({"package.json": '{"scripts": {"setup": "cd api && cp .env.example .env"}}'}, True),
        (
            {
                ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: cp .env.example .env\n        working-directory: api\n"
            },
            True,
        ),
        (
            {
                ".github/workflows/ci.yml": "jobs:\n  t:\n    defaults:\n      run:\n        working-directory: ./api\n    steps:\n      - run: cp .env.example .env\n"
            },
            True,
        ),
        (
            {
                ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: cp .env.example .env\n        working-directory: ${{ matrix.app }}\n"
            },
            True,
        ),
        (
            {
                ".github/workflows/ci.yml": "jobs:\n  t:\n    steps:\n      - run: cp .env.example .env\n        working-directory: web\n"
            },
            False,
        ),
        ({".gitlab-ci.yml": "test:\n  script:\n    - cd api\n    - cp .env.example .env\n"}, True),
        ({"Dockerfile": "FROM x\nCOPY . /app\nWORKDIR /app/api\nRUN cp .env.example .env"}, True),
        ({"Dockerfile": "FROM x\nWORKDIR /app\nCOPY web/.env.example .env"}, False),
        (
            {"setup.sh": "python3 <<'EOF'\nimport os\nos.chdir('api')\nopen('.env.example')\nEOF"},
            True,
        ),
    ],
)
def test_setup_scan_moved_directory_and_variable_prefix(repo, files, active):
    from polyglot_ai.core.review import published

    for name, text in files.items():
        _write(repo / name, text + "\n")
    # Keep alternative paths tracked so only api/ can block the commit.
    for name in (".env.example", "web/.env.example", "notapi/.env.example"):
        _write(repo / name, "TOKEN=change-me")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "moved")
    sha = _git(repo, "rev-parse", "HEAD")
    source = next(iter(files))
    expected = [f"api/.env.example (referenced by {source})"] if active else []
    for revision in (None, sha):
        assert published.references(repo, ["api/.env.example"], revision) == expected
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == ", ".join(expected)


@pytest.mark.parametrize(
    "script,active",
    [
        # Values the tracker does not carry across a call or a definition.
        ("import shutil\ndef cp(src):\n shutil.copy(src, '.env')\ncp('api/.env.example')", True),
        (
            "import shutil\ndef cp(src):\n shutil.copy(src, '.env')\ncp(src='api/.env.example')",
            True,
        ),
        ("import shutil\ndef cp(*a):\n shutil.copy(*a)\ncp(*['api/.env.example', '.env'])", True),
        (
            "import shutil\ndef main():\n shutil.copy(SRC, '.env')\nSRC = 'api/.env.example'\nmain()",
            True,
        ),
        ("def tpl():\n return 'api/.env.example'\nopen(tpl())", True),
        ("def tpl():\n return Path('api') / '.env.example'\nopen(tpl())", True),
        ("class C:\n SRC = 'api/.env.example'\n def go(self):\n  return open(self.SRC)", True),
        ("class C:\n def __init__(self):\n  self.src = 'api/.env.example'", True),
        (
            "class C:\n def go(self):\n  self.read('api/.env.example')\n def read(self, p):\n  open(p)",
            True,
        ),
        ("data = [open(f).read() for f in ['api/.env.example']]", True),
        ("import os\nos.symlink('api/.env.example', '.env')", True),
        # Still only text, or only an output.
        ("print('api/.env.example')", False),
        ("name = 'api/.env.example'\nprint(name)", False),
        ("def show(name='api/.env.example'):\n print(name)", False),
        ("import os\nos.symlink('base', 'api/.env.example')", False),
        ("def f(cp):\n cp('api/.env.example')", False),
    ],
)
def test_setup_scan_python_literals_that_leave_the_tracker(repo, script, active):
    from polyglot_ai.core.review import published

    _write(repo / "setup.sh", "python3 <<'EOF'\n" + script + "\nEOF\n")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "escaped literal")
    sha = _git(repo, "rev-parse", "HEAD")
    expected = "api/.env.example (referenced by setup.sh)" if active else ""
    result = published.inspect_commit(repo, sha, ["api/.env.example"])
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == expected


def test_setup_scan_escaped_python_literal_with_unknown_folder_is_incomplete(repo):
    from polyglot_ai.core.review import published

    script = "def tpl():\n return base / 'api/.env.example'\nprint(tpl())"
    _write(repo / "setup.sh", "python3 <<'EOF'\n" + script + "\nEOF\n")
    _git(repo, "add", "setup.sh")
    _git(repo, "commit", "-qm", "unknown folder")
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), ["api/.env.example"])
    assert result["setup_check"] == "incomplete"


@pytest.mark.parametrize(
    "source,body,required",
    [
        ("setup.sh", "cd api\npython3 <<'EOF'\nopen('.env.example')\nEOF", "api/.env.example"),
        ("setup.sh", "cd api && python3 <<'EOF'\nopen('.env.example')\nEOF", "api/.env.example"),
        ("setup.sh", "cd api\nsh <<'EOF'\ncat .env.example\nEOF", "api/.env.example"),
        ("setup.sh", "cd api\n(cd ../web && true)\ncat .env.example", "api/.env.example"),
        ("setup.sh", "pushd api\npushd ../web\npopd\ncat .env.example", "api/.env.example"),
        ("setup.sh", "cd api\necho $(cat .env.example)", "api/.env.example"),
        ("setup.sh", "cd api\ncat .env.example", "api/.env.example"),
        ("setup.sh", "cat .env.example\ncd api", ".env.example"),
        ("setup.sh", 'cat "$ROOT/$SERVICE/api/.env.example"', "api/.env.example"),
        ("setup.sh", 'cat "${ROOT}/${SERVICE}/web/.env.example"', "web/.env.example"),
        ("setup.sh", 'cat "$(pwd)/$SERVICE/api/.env.example"', "api/.env.example"),
        ("setup.sh", 'cat "$HOME/$SERVICE/api/.env.example"', None),
        (
            ".gitlab-ci.yml",
            "job:\n  before_script: [cd api]\n  script: [cat .env.example]",
            "api/.env.example",
        ),
        (
            ".gitlab-ci.yml",
            "default:\n  before_script: [cd api]\njob:\n  script: cat .env.example",
            "api/.env.example",
        ),
        (
            ".gitlab-ci.yml",
            "job:\n  before_script: [cd api]\n  script: [ls]\n  after_script: [cat .env.example]",
            ".env.example",
        ),
        (
            ".github/workflows/ci.yml",
            "defaults:\n  run:\n    working-directory: api\njobs:\n  test:\n    steps:\n      - run: cat .env.example\n        working-directory: web",
            "web/.env.example",
        ),
        (
            ".github/workflows/ci.yml",
            "defaults:\n  run:\n    working-directory: api\njobs:\n  test:\n    defaults:\n      run:\n        working-directory: web\n    steps:\n      - run: cat .env.example",
            "web/.env.example",
        ),
        (
            "Dockerfile",
            "FROM base AS build\nWORKDIR api\nFROM build AS other\nFROM other\nRUN cat .env.example",
            "api/.env.example",
        ),
        (
            "Dockerfile",
            "FROM base AS build\nWORKDIR api\nFROM alpine\nRUN cat .env.example",
            ".env.example",
        ),
        (
            "Dockerfile",
            "FROM base AS build\nWORKDIR api\nFROM build\nCOPY .env.example /app/",
            ".env.example",
        ),
        (
            "Dockerfile",
            "FROM alpine AS base\nCOPY . /app\nWORKDIR /app/api\nFROM base\nRUN cat .env.example",
            "api/.env.example",
        ),
        (
            "Dockerfile",
            "FROM base\nWORKDIR api\nRUN --mount=type=bind,src=.env.example,target=/tmp/env cat /tmp/env",
            ".env.example",
        ),
    ],
)
def test_setup_scan_directory_precedence(repo, source, body, required):
    _assert_setup_paths(repo, source, body, [required] if required else [])


@pytest.mark.parametrize(
    "script,required",
    [
        (
            "import os, subprocess\nos.chdir('api')\nsubprocess.run(['cat','.env.example'])",
            "api/.env.example",
        ),
        ("from os import chdir as move\nmove('api')\nopen('.env.example')", "api/.env.example"),
        ("import os\nos.chdir('api')\nos.system('cat .env.example')", "api/.env.example"),
        (
            "import os,subprocess\nos.chdir('api')\nsubprocess.run(['cp','.env.example','out'],cwd='../web')",
            "web/.env.example",
        ),
        ("import os\nopen('.env.example')\nos.chdir('api')", ".env.example"),
        (
            "import os\nos.chdir('web')\nos.chdir('../api')\nopen('.env.example')",
            "api/.env.example",
        ),
        (
            "def load(p): return open(p)\nload('api/.env.example')\nopen('api/.env.example','w')",
            "api/.env.example",
        ),
        ("match 1:\n case 1: open('my api/.env.example')", "my api/.env.example"),
        (
            "import os\nmatch 1:\n case 1: os.system('cat \"my api/.env.example\"')",
            "my api/.env.example",
        ),
        ("import os\nos.symlink('.env.example','api/.env')", "api/.env.example"),
        ("import os\nos.symlink('../api/.env.example','web/.env')", "api/.env.example"),
        (
            "import os\nos.chdir('web')\nos.symlink(src='.env.example',dst='../api/.env')",
            "api/.env.example",
        ),
    ],
)
def test_setup_scan_python_directory_and_file_roles(repo, script, required):
    _assert_setup_paths(repo, "setup.sh", "python3 <<'EOF'\n" + script + "\nEOF", [required])


def _assert_setup_paths(repo, source, body, required):
    from polyglot_ai.core.review import published

    _write(repo / source, body + "\n")
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "setup paths")
    sha = _git(repo, "rev-parse", "HEAD")
    targets = [".env.example", "api/.env.example", "web/.env.example", "my api/.env.example"]
    expected = [f"{name} (referenced by {source})" for name in required]
    assert published.references(repo, targets) == expected
    _write(repo / source, "")
    result = published.inspect_commit(repo, sha, targets)
    assert result["setup_check"] == "checked"
    assert result["missing_inputs"] == ", ".join(expected)


@pytest.mark.parametrize(
    "source,body",
    [
        (
            "Dockerfile",
            "FROM alpine AS base\nCOPY . /app\nWORKDIR /app/api\nFROM base\nRUN cat .env.example",
        ),
        ("setup.sh", 'ROOT=.\nSERVICE=api\ncat "$ROOT/$SERVICE/.env.example"'),
    ],
)
def test_setup_scan_inherited_or_dynamic_directory(repo, source, body):
    from polyglot_ai.core.review import published

    _write(repo / source, body + "\n")
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "inherited folder")
    for revision in (None, _git(repo, "rev-parse", "HEAD")):
        assert published.references(repo, ["api/.env.example"], revision) == [
            f"api/.env.example (referenced by {source})"
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,expected",
    [
        ("No tests executed!", "incomplete"),
        ("FAILURES!", "failed"),
        ("1 failed in 0.08s", "failed"),
        ("1 deselected, 1 error in 0.04s", "failed"),
        ("1 xfailed, 1 error in 0.05s", "failed"),
        ("=== 1 failed, 2 passed in 0.08s ===", "failed"),
        ("test title contains 1 failed in 0.08s", "passed"),
    ],
)
async def test_clean_copy_checks_complete_output_before_clipping(repo, message, expected):
    from polyglot_ai.core.review import published

    _write(
        repo / "check.py",
        "print('build\\n'*1100)\n"
        f"print({message!r})\n"
        "print('done\\n'*1800)\nprint('OK (5 tests, 8 assertions)')\n",
    )
    _git(repo, "add", "check.py")
    _git(repo, "commit", "-qm", "long log")
    sha = _git(repo, "rev-parse", "HEAD")
    cmd = f'"{ship.Path(sys.executable).as_posix()}" check.py'
    assert await published.clean_check(repo, sha, cmd, lambda: True) == expected


@pytest.mark.parametrize(
    "source,body,expected",
    [
        ("scripts/create_env.py", 'lines = (ROOT / ".env.example").read_text()', ".env.example"),
        (
            "scripts/setup.py",
            'from pathlib import Path\ntemplate = Path(".env.example")\nprint(template.read_text())',
            ".env.example",
        ),
        (
            "scripts/setup.py",
            'template = ".env.example"\nwith open(template) as f:\n    print(f.read())',
            ".env.example",
        ),
        (
            "services/setup.py",
            'Path(__file__).with_name(".env.sample").read_text()',
            "services/.env.sample",
        ),
        (
            "compose.yaml",
            "services:\n  api:\n    env_file: config/.env.template",
            "config/.env.template",
        ),
        ("package.json", '{"scripts":{"setup":"cp api/.env.example .env"}}', "api/.env.example"),
    ],
)
def test_commit_discovers_missing_templates_without_exclusions(repo, source, body, expected):
    from polyglot_ai.core.review import published

    _write(repo / source, body)
    _write(repo / expected, "TOKEN=private-local-only")
    _git(repo, "add", source)
    _git(repo, "commit", "-qm", "setup only")
    sha = _git(repo, "rev-parse", "HEAD")
    record = dict(published.inspect_commit(repo, sha, []), commit=sha)
    assert record["missing_inputs"] == f"{expected} (referenced by {source})"
    assert expected in published.blocker(record)
    assert "private-local-only" not in str(record)
    _write(repo / expected, "TOKEN=change-me")
    _git(repo, "add", expected)
    _git(repo, "commit", "-qm", "include template")
    head = _git(repo, "rev-parse", "HEAD")
    check = published.inspect_commit(repo, head, [])
    assert not published.blocker(dict(check, commit=head))
    assert published.inspect_commit(repo, sha, [])["missing_inputs"] == record["missing_inputs"]


def test_commit_discovery_preserves_doc_advisories_and_private_paths(repo):
    from polyglot_ai.core.review import published

    _write(repo / "README.md", "Copy .env.sample before setup.")
    _write(repo / "install.sh", "cat /private/account/.env.example\n# mention .env.template")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "documentation")
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), [])
    assert not result["missing_inputs"] and "private" not in str(result)
    assert ".env.sample" in result["setup_advisory"]
    assert ".env.template" in result["setup_advisory"]


def test_discovery_ignores_examples_and_outputs_but_checks_other_folders(repo):
    from polyglot_ai.core.review import published

    _write(
        repo / "generate.py",
        'from pathlib import Path\ntarget = Path("new/.env.example")\ntarget.write_text("sample")',
    )
    _write(repo / "constants.py", 'TEMPLATES = {".env.sample", ".env.template"}')
    _write(repo / "index.js", '/*\nreadFile("notes/.env.example")\n*/')
    _write(repo / "tests/test_setup.py", 'open("fixture/.env.example")')
    _write(repo / "setup.py", 'open("generated/.env.example", "w")')
    _write(repo / "setup.sh", "cd web && cp .env.example .env")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "missing web input")
    check = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), ["api/.env.example"])
    assert check["missing_inputs"] == "web/.env.example (referenced by setup.sh)"


@pytest.mark.parametrize(
    "expression,expected,other",
    [
        ('Path(__file__).with_name(".env.example")', "scripts/.env.example", ".env.example"),
        ('Path(__file__).parent / ".env.example"', "scripts/.env.example", ".env.example"),
        (
            'Path(__file__).resolve().parent.parent / ".env.example"',
            ".env.example",
            "scripts/.env.example",
        ),
        ('Path(".env.example")', ".env.example", "scripts/.env.example"),
    ],
)
def test_template_assignment_uses_its_actual_directory(repo, expression, expected, other):
    from polyglot_ai.core.review import published

    script = "scripts/setup.py"
    _write(
        repo / script,
        f"from pathlib import Path\ntemplate = {expression}\nprint(template.read_text())\n",
    )
    _write(repo / other, "KEY=placeholder")
    _git(repo, "add", script, other)
    _git(repo, "commit", "-qm", "unrelated template")
    sha = _git(repo, "rev-parse", "HEAD")
    assert (
        published.inspect_commit(repo, sha, [])["missing_inputs"]
        == f"{expected} (referenced by {script})"
    )
    _write(repo / expected, "KEY=placeholder")
    _git(repo, "add", expected)
    _git(repo, "commit", "-qm", "correct template")
    assert not published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), [])["missing_inputs"]


def test_template_discovery_retains_known_read_beside_dynamic_and_output_paths(repo):
    from polyglot_ai.core.review import published

    _write(
        repo / "scripts/setup.py",
        """from pathlib import Path
required = Path(__file__).with_name(".env.sample")
required.read_text()
(ROOT / ".env.example").read_text()
output = Path(__file__).with_name(".env.template")
output.write_text("example")
""",
    )
    _git(repo, "add", "scripts/setup.py")
    _git(repo, "commit", "-qm", "multiple paths")
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), [])
    assert "scripts/.env.sample" in result["missing_inputs"]
    assert ".env.example" in result["missing_inputs"]
    assert ".env.template" not in result["missing_inputs"]


@pytest.mark.parametrize(
    "body,expected",
    [
        (
            'import os\nos.chdir(Path(__file__).parent)\nprint(Path(".env.example").read_text())',
            "scripts/.env.example",
        ),
        (
            'import os\nbase = Path(__file__).parent\nos.chdir(base)\nopen(".env.example")',
            "scripts/.env.example",
        ),
        (
            'import os\nos.chdir("config")\nos.chdir(Path(__file__).resolve().parents[1])\nopen(".env.example")',
            ".env.example",
        ),
        (
            'import os\nos.chdir("config")\nprint(Path(".env.example").read_text())',
            "config/.env.example",
        ),
        (
            'base=Path(__file__).parent / "config"\nprint((base / ".env.example").read_text())',
            "scripts/config/.env.example",
        ),
        (
            'template = Path(__file__).resolve().parents[1] / ".env.example"\nprint(template.read_text())',
            ".env.example",
        ),
        ('print((Path(__file__).parents[0] / ".env.example").read_text())', "scripts/.env.example"),
    ],
)
def test_resolved_template_expression_takes_precedence(repo, body, expected):
    from polyglot_ai.core.review import published

    script = "scripts/setup.py"
    _write(repo / script, "from pathlib import Path\n" + body + "\n")
    _git(repo, "add", script)
    _git(repo, "commit", "-qm", "missing template")

    def missing():
        return published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), [])["missing_inputs"]

    assert missing() == f"{expected} (referenced by {script})"
    _write(repo / expected, "KEY=placeholder")
    _git(repo, "add", expected)
    _git(repo, "commit", "-qm", "correct template")
    assert missing() == ""


def test_resolving_one_expression_preserves_unresolved_read_on_same_line(repo):
    from polyglot_ai.core.review import published

    _write(
        repo / "scripts/setup.py",
        """from pathlib import Path
base = Path(__file__).parent / "config"
print("✓", (base / ".env.example").read_text(), (ROOT / ".env.sample").read_text())
""",
    )
    _write(repo / "scripts/config/.env.example", "KEY=placeholder")
    _git(repo, "add", "scripts")
    _git(repo, "commit", "-qm", "mixed template references")
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), [])
    assert result["missing_inputs"] == ".env.sample (referenced by scripts/setup.py)"


@pytest.mark.parametrize(
    "directory", ["os.path.dirname(__file__)", "parent(__file__)", "Path(__file__).parent"]
)
@pytest.mark.parametrize(
    "source",
    [
        'Path(".env.example").resolve()',
        'Path(".env.example").absolute()',
        'Path(os.path.abspath(".env.example"))',
        'Path().resolve() / ".env.example"',
        'Path("").resolve() / ".env.example"',
        'Path(os.getcwd()) / ".env.example"',
        'P(here()) / ".env.example"',
        'Path.cwd() / ".env.example"',
        'P.cwd() / ".env.example"',
        'Path(".").resolve() / ".env.example"',
    ],
)
def test_template_absolute_path_survives_later_chdir(repo, directory, source):
    from polyglot_ai.core.review import published

    _write(
        repo / "scripts/setup.py",
        f"""import os
from os.path import dirname as parent
from pathlib import Path, Path as P
from os import getcwd as here
os.chdir({directory})
template = {source}
os.chdir("config")
print(template.read_text())
Path(".env.template").resolve().write_text("output")
""",
    )
    _write(repo / "scripts/config/.env.example", "KEY=placeholder")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "wrong template")
    result = published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), [])
    assert result["missing_inputs"] == "scripts/.env.example (referenced by scripts/setup.py)"
    _write(repo / "scripts/.env.example", "KEY=placeholder")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "right template")
    assert not published.inspect_commit(repo, _git(repo, "rev-parse", "HEAD"), [])["missing_inputs"]


def test_template_empty_path_is_relative_until_evaluated():
    from polyglot_ai.core.review.template_references import python_inputs

    paths, _ = python_inputs(
        """import pathlib, os
os.chdir("scripts")
relative = pathlib.Path()
absolute = pathlib.Path.cwd()
os.chdir("config")
(relative / ".env.example").read_text()
(absolute / ".env.sample").read_text()
(absolute / ".env.template").write_text("output")
""",
        "setup.py",
    )
    assert set(paths) == {"scripts/config/.env.example", "scripts/.env.sample"}

"""The reviewer's map of where changed code is used.

Small projects are written to disk, indexed with the app's own index and
changed; pinned is what the map then says: callers of a changed
function, a removed name still in use, importers of a changed file,
definitions no test names, names too common to list, and that nothing
the AI may not read gets in.
"""

from __future__ import annotations

import difflib
from pathlib import Path

import pytest

from polyglot_ai.core.indexer import ProjectIndexer
from polyglot_ai.core.review.loop_changes import Changes, FileChange
from polyglot_ai.core.review.loop_impact import _is_test, _read_patch, impact_map

BEFORE = {
    "src/upload.py": (
        "def retry_upload(job):\n"
        "    return send(job)\n"
        "\n"
        "\n"
        "def upload_once(job):\n"
        "    return send(job)\n"
        "\n"
        "\n"
        "def untouched(job):\n"
        "    return job\n"
    ),
    "src/api.py": (
        "from src.upload import retry_upload, upload_once\n"
        "\n"
        "\n"
        "def handle(job):\n"
        "    upload_once(job)\n"
        "    return retry_upload(job)\n"
    ),
    "src/jobs.py": "import src.upload\n\n\ndef nightly(job):\n    return src.upload.untouched(job)\n",
    "tests/test_upload.py": (
        "from src.upload import retry_upload\n\n\ndef test_retry():\n    assert retry_upload(1)\n"
    ),
    "README.md": "retry_upload is documented here.\n",
}


def _project(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return tmp_path


def _change(root: Path, after: dict[str, str | None], before: dict[str, str] = BEFORE) -> Changes:
    """Write ``after`` to disk and describe it the way the loop's tracker does."""
    changes = Changes()
    for name, text in after.items():
        old = before.get(name)
        path = root / name
        if text is None:
            path.unlink()
            status = "deleted"
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
            status = "modified" if old is not None else "added"
        diff = difflib.unified_diff(
            (old or "").splitlines(keepends=True),
            (text or "").splitlines(keepends=True),
            "a/" + name if old is not None else "/dev/null",
            "b/" + name if text is not None else "/dev/null",
        )
        changes.files.append(FileChange(status, name))
        changes.patches[name] = f"diff --git a/{name} b/{name}\n" + "".join(diff)
    return changes


def _indexed(root: Path) -> ProjectIndexer:
    index = ProjectIndexer()
    index._build_sync(root)
    return index


def test_callers_of_a_changed_function_are_listed_with_their_lines(tmp_path):
    root = _project(tmp_path, BEFORE)
    index = _indexed(root)
    changes = _change(
        root,
        {
            "src/upload.py": BEFORE["src/upload.py"].replace(
                "def retry_upload(job):\n    return send(job)",
                "def retry_upload(job):\n    for _ in range(5):\n        send(job)",
            )
        },
    )

    text = impact_map(root, changes, index)

    assert "- retry_upload (src/upload.py:1): used in 3 other file(s)" in text
    assert "  src/api.py:6: return retry_upload(job)" in text
    assert "  tests/test_upload.py:5: assert retry_upload(1)" in text
    # What didn't change isn't in the map, though the same file defines it.
    assert "upload_once (src/upload.py" not in text and "untouched (" not in text
    assert text.endswith(
        "Files that import the changed files:\n"
        "- src/upload.py ← src/api.py, src/jobs.py, tests/test_upload.py"
    )
    # Documentation that names it is somewhere to look too.
    assert "  README.md:1: retry_upload is documented here." in text
    assert "not proof of a" in text  # it says what kind of evidence this is
    assert "no test file names" not in text  # a test does name it


def test_a_removed_function_still_called_elsewhere_is_called_out(tmp_path):
    root = _project(tmp_path, BEFORE)
    index = _indexed(root)
    changes = _change(
        root,
        {
            "src/upload.py": BEFORE["src/upload.py"].replace(
                "def upload_once(job):\n    return send(job)\n\n\n", ""
            )
        },
    )

    text = impact_map(root, changes, index)

    assert "Removed or renamed, but the old name is still used" in text
    assert "- def upload_once (was in src/upload.py): still named in 1 file(s)" in text
    assert "  src/api.py:5: upload_once(job)" in text


def test_a_rename_that_updated_every_caller_leaves_nothing_to_call_out(tmp_path):
    root = _project(tmp_path, BEFORE)
    index = _indexed(root)
    changes = _change(
        root,
        {
            "src/upload.py": BEFORE["src/upload.py"].replace("upload_once", "upload_single"),
            "src/api.py": BEFORE["src/api.py"].replace("upload_once", "upload_single"),
        },
    )

    text = impact_map(root, changes, index)

    assert "Removed or renamed" not in text
    # The index was built before the change: the changed files are read as they are now.
    assert "upload_once" not in text


def test_a_function_moved_within_its_file_was_not_removed(tmp_path):
    root = _project(tmp_path, BEFORE)
    index = _indexed(root)
    moved = "def upload_once(job):\n    return send(job)\n\n\n" + BEFORE["src/upload.py"].replace(
        "def upload_once(job):\n    return send(job)\n\n\n", ""
    )
    text = impact_map(root, _change(root, {"src/upload.py": moved}), index)
    assert "Removed or renamed" not in text


def test_one_of_two_definitions_removed_is_not_a_removed_name(tmp_path):
    """Defined twice (a fallback, an overload): one goes, the name is still there."""
    files = dict(BEFORE)
    files["src/upload.py"] = (
        "if FAST:\n"
        "    def upload_once(job):\n"
        "        return send(job)\n"
        "else:\n"
        "    pass\n"
        "\n"
        "\n"
        "def upload_once(job, slow=True):\n"
        "    return send(job)\n"
    )
    root = _project(tmp_path, files)
    index = _indexed(root)
    after = {
        "src/upload.py": files["src/upload.py"].replace(
            "    def upload_once(job):\n        return send(job)\n", "    pass\n"
        )
    }
    assert "Removed or renamed" not in impact_map(root, _change(root, after, before=files), index)


def test_a_changed_signature_in_a_file_that_cant_be_read_is_not_a_removal(tmp_path):
    """Its current text is withheld, so only the patch says the name is still defined."""
    files = dict(BEFORE)
    key = "KEY = '-----BEGIN RSA PRIVATE KEY-----\\nabc\\n-----END RSA PRIVATE KEY-----'\n"
    files["src/upload.py"] = BEFORE["src/upload.py"] + key
    root = _project(tmp_path, files)
    index = _indexed(root)
    after = {
        "src/upload.py": files["src/upload.py"].replace(
            "def upload_once(job):", "def upload_once(job, times=1):"
        )
    }
    assert "Removed or renamed" not in impact_map(root, _change(root, after, before=files), index)


def test_a_caller_added_in_this_round_is_found_though_the_index_is_older(tmp_path):
    root = _project(tmp_path, BEFORE)
    index = _indexed(root)  # built before the builder's edits
    changes = _change(
        root,
        {
            "src/upload.py": BEFORE["src/upload.py"].replace("return job\n", "return job or 0\n"),
            "src/new_caller.py": "def later(job):\n    return untouched(job)\n",
        },
    )

    text = impact_map(root, changes, index)

    assert "  src/new_caller.py:2: return untouched(job)" in text


def test_a_longer_name_that_contains_it_is_not_a_use(tmp_path):
    files = dict(BEFORE)
    files["src/later.py"] = "def retry_upload_later(job):\n    return my_retry_upload(job)\n"
    root = _project(tmp_path, files)
    index = _indexed(root)
    after = {"src/upload.py": BEFORE["src/upload.py"].replace("send(job)", "send(job, 1)", 1)}

    text = impact_map(root, _change(root, after, before=files), index)

    assert "retry_upload (src/upload.py:1)" in text and "src/later.py" not in text


def test_a_changed_file_holding_a_secret_is_not_quoted(tmp_path):
    root = _project(tmp_path, BEFORE)
    index = _indexed(root)
    key = "KEY = '-----BEGIN RSA PRIVATE KEY-----\\nabc\\n-----END RSA PRIVATE KEY-----'\n"
    changes = _change(
        root,
        {
            "src/upload.py": BEFORE["src/upload.py"].replace("send(job)", "send(job, 1)", 1),
            "src/keys.py": "x = retry_upload\n" + key,
        },
    )

    text = impact_map(root, changes, index)

    assert "retry_upload (src/upload.py:1)" in text
    assert "src/keys.py" not in text and "PRIVATE KEY" not in text


def test_what_the_index_answers(tmp_path):
    root = _project(tmp_path, BEFORE)
    index = _indexed(root)
    assert index.importers("src/upload.py") == ["src/api.py", "src/jobs.py", "tests/test_upload.py"]
    assert index.importers("src/api.py") == []
    # A file that is gone can still be asked about: who imported it?
    assert index.importers("src/upload.py") == _indexed(root).importers("src/upload.py")
    assert index.files_with("retry_upload") == [
        "README.md",
        "src/api.py",
        "src/upload.py",
        "tests/test_upload.py",
    ]
    assert index.files_with("no_such_name_anywhere") == []
    assert index.files_with("_") == []  # nothing to look for


def test_a_deleted_file_names_what_went_with_it_and_who_imported_it(tmp_path):
    root = _project(tmp_path, BEFORE)
    index = _indexed(root)

    text = impact_map(root, _change(root, {"src/upload.py": None}), index)

    assert "- def retry_upload (was in src/upload.py): still named in" in text
    assert "  src/api.py:1: from src.upload import retry_upload, upload_once" in text
    assert "- src/upload.py ← src/api.py, src/jobs.py, tests/test_upload.py" in text


def test_a_changed_function_no_test_names_is_said(tmp_path):
    root = _project(tmp_path, BEFORE)
    index = _indexed(root)
    changes = _change(
        root,
        {
            "src/upload.py": BEFORE["src/upload.py"].replace(
                "def untouched(job):\n    return job", "def untouched(job):\n    return job or 0"
            )
        },
    )

    text = impact_map(root, changes, index)

    assert "- untouched (src/upload.py:9): used in 1 other file(s)" in text
    assert "Changed definitions that no test file names: untouched (src/upload.py:9)" in text


def test_a_name_used_everywhere_is_counted_not_listed(tmp_path):
    files = dict(BEFORE)
    files["src/upload.py"] = "def run(job):\n    return job\n"
    for i in range(90):
        files[f"src/mod{i}.py"] = f"def caller{i}(x):\n    return run(x)\n"
    root = _project(tmp_path, files)
    index = _indexed(root)
    changes = _change(root, {"src/upload.py": "def run(job):\n    return job or 0\n"}, before=files)

    text = impact_map(root, changes, index)

    assert "- run (src/upload.py:1): the name appears in 90 files, too common to list" in text
    assert "src/mod1.py:" not in text


def test_a_long_list_is_cut_and_tests_are_never_the_part_left_out(tmp_path):
    files = dict(BEFORE)
    for i in range(20):
        files[f"src/mod{i:02}.py"] = f"def caller{i}(x):\n    return retry_upload(x)\n"
    root = _project(tmp_path, files)
    index = _indexed(root)
    after = {"src/upload.py": BEFORE["src/upload.py"].replace("send(job)", "send(job, 1)", 1)}

    text = impact_map(root, _change(root, after, before=files), index)
    listed = [line for line in text.splitlines() if line.startswith("  ")]

    assert "used in 23 other file(s)" in text  # 20 modules, the API, a test, the README
    assert sum("retry_upload" in line for line in listed) == 6
    assert any(line.startswith("  tests/test_upload.py:") for line in listed)
    assert "  … and " in text
    # A deep review is shown more of them.
    deep = impact_map(root, _change(root, after, before=files), index, deep=True)
    assert sum(line.startswith("  src/mod") for line in deep.splitlines()) > 6


def test_files_the_ai_may_not_read_stay_out_of_the_map(tmp_path):
    files = dict(BEFORE)
    files[".env"] = "NOTE=retry_upload\n"
    files["src/keys.py"] = (
        "retry_upload = 1\nKEY = '-----BEGIN RSA PRIVATE KEY-----\\nabc\\n-----END RSA PRIVATE KEY-----'\n"
    )
    root = _project(tmp_path, files)
    index = _indexed(root)
    after = {"src/upload.py": BEFORE["src/upload.py"].replace("send(job)", "send(job, 1)", 1)}

    text = impact_map(root, _change(root, after, before=files), index)

    assert ".env" not in text and "src/keys.py" not in text and "PRIVATE KEY" not in text


def test_nothing_to_show_is_an_empty_map(tmp_path):
    root = _project(tmp_path, {"notes.txt": "hello\n", "src/a.py": "x = 1\n"})
    index = _indexed(root)
    changes = _change(root, {"notes.txt": "hello there\n"}, before={"notes.txt": "hello\n"})
    assert impact_map(root, changes, index) == ""
    assert impact_map(root, Changes(), index) == ""


def test_other_languages_are_read_by_their_declarations(tmp_path):
    files = {
        "web/api.js": "export function fetchJobs(page) {\n  return get('/jobs', page);\n}\n",
        "web/page.js": (
            "import { fetchJobs } from './api';\n\n"
            "export default function Page() {\n  const jobs = fetchJobs(1);\n  return jobs;\n}\n"
        ),
    }
    root = _project(tmp_path, files)
    index = _indexed(root)
    changes = _change(
        root,
        {"web/api.js": files["web/api.js"].replace("get('/jobs', page)", "get('/v2/jobs', page)")},
        before=files,
    )

    text = impact_map(root, changes, index)

    assert "- fetchJobs (web/api.js:1): used in 1 other file(s)" in text
    assert "  web/page.js:4: const jobs = fetchJobs(1);" in text
    assert "- web/api.js ← web/page.js" in text


def test_a_patch_is_read_by_line():
    patch = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1,5 +1,5 @@\n def keep():\n-    return 1\n+    return 2\n \n"
        "-def gone(x):\n+def came(x):\n     pass\n"
        "@@ -20,2 +20,3 @@\n context\n+    const local = 1\n+const TOP = 2\n"
    )
    found = _read_patch(patch)
    assert found.touched == {2, 4, 21, 22}
    assert found.removed == {"gone": "def"}
    assert found.added == {"came", "TOP"}  # an indented const is a local


@pytest.mark.parametrize(
    ("path", "is_test"),
    [
        ("tests/test_upload.py", True),
        ("src/upload_test.go", True),
        ("web/page.test.js", True),
        ("web/__tests__/page.js", True),
        ("src/latest.py", False),
        ("src/contest/models.py", False),
    ],
)
def test_which_files_count_as_tests(path, is_test):
    assert _is_test(path) is is_test


def test_unrelated_edits_do_not_hide_real_or_new_callers(tmp_path):
    root = _project(tmp_path, BEFORE)
    index = _indexed(root)
    after = {"src/upload.py": BEFORE["src/upload.py"].replace("send(job)", "send(job, 1)", 1)}
    after.update({f"z/unused{i}.py": "x = 1\n" for i in range(85)})
    after["z/new.py"] = "retry_upload(job)\n"
    text = impact_map(root, _change(root, after), index)
    assert "used in 4 other file(s)" in text and "too common" not in text
    assert "src/api.py:6" in text and "z/new.py:1" in text


def test_token_matches_alone_do_not_make_a_name_common(tmp_path):
    files = dict(BEFORE)
    files.update({f"src/unrelated{i}.py": "retry_upload_later()\n" for i in range(85)})
    root = _project(tmp_path, files)
    index = _indexed(root)
    after = {"src/upload.py": BEFORE["src/upload.py"].replace("send(job)", "send(job, 1)", 1)}
    text = impact_map(root, _change(root, after), index)
    assert "used in 3 other file(s)" in text and "too common" not in text


def test_skipped_test_file_makes_test_search_inconclusive(tmp_path, monkeypatch):
    from polyglot_ai.core.review import loop_impact

    root = _project(tmp_path, BEFORE)
    index = _indexed(root)
    monkeypatch.setattr(loop_impact, "MAX_READS", 3)
    after = {"src/upload.py": BEFORE["src/upload.py"].replace("send(job)", "send(job, 1)", 1)}
    text = impact_map(root, _change(root, after), index)
    assert "src/api.py:6" in text
    assert "Incomplete search" in text and "inconclusive for retry_upload" in text
    assert "no test file names" not in text


def test_excluded_files_are_never_read_or_named_in_the_map(tmp_path, monkeypatch):
    from polyglot_ai.core.review import loop_impact

    root = _project(tmp_path, BEFORE)
    index = _indexed(root)
    after = {
        "src/upload.py": BEFORE["src/upload.py"].replace("send(job)", "send(job, 1)", 1),
        "src/new.py": "retry_upload(job)\n",
    }
    changes = _change(root, after)
    excluded = frozenset({"src/new.py", "src/api.py", "tests/test_upload.py"})
    read = loop_impact.read_source

    def guarded(path, root):
        assert path.relative_to(root).as_posix() not in excluded
        return read(path, root)

    monkeypatch.setattr(loop_impact, "read_source", guarded)
    text = impact_map(root, changes, index, excluded=excluded)
    assert all(path not in text for path in excluded)
    assert "src/jobs.py" in text and "no test file names" not in text
    assert not impact_map(root, changes, index, excluded=excluded | {"src/upload.py"})

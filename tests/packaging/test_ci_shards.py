"""The split CI run must still run every test file exactly once."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci_shard.py"


def _module():
    spec = importlib.util.spec_from_file_location("ci_shard", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _every_test_file():
    return sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").rglob("test_*.py"))


@pytest.mark.parametrize("total", [1, 2, 3, 5])
def test_every_test_file_is_in_exactly_one_part(total):
    parts = _module().shards(total)
    assert len(parts) == total
    assert sorted(name for part in parts for name in part) == _every_test_file()
    assert all(parts), "an empty part would make pytest run nothing"


def test_the_split_is_stable_and_uses_forward_slashes():
    module = _module()
    assert module.shards(3) == module.shards(3)
    assert not any("\\" in name for part in module.shards(3) for name in part)


def test_no_test_file_is_named_in_a_way_the_split_would_miss():
    # pytest also collects *_test.py; the split only deals out test_*.py.
    assert not list((ROOT / "tests").rglob("*_test.py"))


def test_the_command_prints_one_part_and_rejects_a_bad_index():
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "2", "3"], capture_output=True, text=True, check=True
    )
    assert run.stdout.split() == _module().shards(3)[1]
    for arguments in (["0", "3"], ["4", "3"], ["x", "3"], []):
        bad = subprocess.run([sys.executable, str(SCRIPT), *arguments], capture_output=True)
        assert bad.returncode == 2


def test_the_workflow_runs_every_part_it_declares():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    declared = re.findall(r"os: (\S+), shard: (\d+), shards: (\d+)", workflow)
    assert declared, "the cross-platform job no longer declares its parts"
    by_os: dict[str, list[tuple[int, int]]] = {}
    for os_name, shard, total in declared:
        by_os.setdefault(os_name, []).append((int(shard), int(total)))
    for os_name, rows in by_os.items():
        totals = {total for _, total in rows}
        assert len(totals) == 1, os_name
        assert sorted(shard for shard, _ in rows) == list(range(1, totals.pop() + 1)), os_name
    assert "scripts/ci_shard.py ${{ matrix.shard }} ${{ matrix.shards }} --run" in workflow
    assert "pytest $files" not in workflow


def test_run_passes_each_path_directly_and_propagates_pytest_exit(monkeypatch):
    module = _module()
    files = ["tests/core/test_agent_policy.py", "tests/with spaces/test_other.py"]
    monkeypatch.setattr(module, "shards", lambda total: [files, ["tests/test_unused.py"], []])
    calls = []

    def run(args, *, cwd):
        calls.append((args, cwd))
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(module.subprocess, "run", run)
    assert module.main(["ci_shard.py", "1", "3", "--run"]) == 1
    assert module.main(["ci_shard.py", "3", "3", "--run"]) == 2
    assert module.main(["ci_shard.py", "1", "3", "--typo"]) == 2
    assert calls == [
        ([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *files], ROOT)
    ]

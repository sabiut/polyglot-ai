"""The Codex Desktop migration must never publish an incomplete directory."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from polyglot_ai import migration

FILES = {"polyglot.db": "conversations", "nested/settings.json": "{}", "z.txt": "last"}


@pytest.fixture
def dirs(tmp_path):
    old = tmp_path / "codex-desktop"
    for name, text in FILES.items():
        (old / name).parent.mkdir(parents=True, exist_ok=True)
        (old / name).write_text(text)
    return old, tmp_path / "polyglot-ai"


@pytest.fixture
def no_direct_rename(dirs, monkeypatch):
    """Renaming the legacy directory fails, as it does across filesystems."""
    old, _new = dirs
    real = Path.rename

    def rename(self, target):
        if self == old:
            raise OSError("Invalid cross-device link")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", rename)


def _contents(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): p.read_text() for p in root.rglob("*") if p.is_file()}


def test_rename_moves_everything(dirs):
    old, new = dirs
    migration._migrate_directory(old, new, "data")
    assert _contents(new) == FILES and not old.exists()


def test_partial_copy_is_not_published_and_the_next_run_recovers(
    dirs, no_direct_rename, monkeypatch
):
    old, new = dirs

    def partial_copy(src, dst, **_kwargs):
        shutil.copy(Path(src) / "z.txt", Path(dst) / "z.txt")
        raise OSError("No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(migration.shutil, "copytree", partial_copy)
        migration._migrate_directory(old, new, "data")
    assert not new.exists()
    assert _contents(old) == FILES
    assert list(new.parent.iterdir()) == [old]  # no staging left either

    migration._migrate_directory(old, new, "data")
    assert _contents(new) == FILES
    assert list(new.parent.iterdir()) == [new]


def test_a_sibling_named_like_a_staging_directory_is_never_removed(dirs, no_direct_rename):
    """It may be the user's own backup; the migration removes only what it made."""
    old, new = dirs
    backup = new.parent / ".polyglot-ai.migrating-backup"
    backup.mkdir()
    (backup / "keep.txt").write_text("keep")
    migration._migrate_directory(old, new, "data")  # copies
    assert _contents(new) == FILES
    assert sorted(new.parent.iterdir()) == sorted([backup, new])
    migration._migrate_directory(old, new, "data")  # an ordinary later startup
    assert _contents(backup) == {"keep.txt": "keep"}


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_copy_keeps_dangling_links(dirs, no_direct_rename):
    old, new = dirs
    (old / "SingletonLock").symlink_to("host-1234")
    migration._migrate_directory(old, new, "data")
    assert os.readlink(new / "SingletonLock") == "host-1234"
    assert not old.exists()


def test_an_existing_destination_is_left_alone(dirs):
    old, new = dirs
    new.mkdir()
    (new / "polyglot.db").write_text("current")
    migration._migrate_directory(old, new, "data")
    assert _contents(new) == {"polyglot.db": "current"}
    assert _contents(old) == FILES


_START = "from polyglot_ai.app import migrate_then_setup_logging as go; go()"
_START_WITH_A_FAILING_COPY = f"""
from pathlib import Path
from polyglot_ai import migration

def fail(*args, **kwargs):
    raise OSError("No space left on device")

Path.rename = fail
migration.shutil.copytree = fail
{_START}
"""


def _start(home: Path, code: str, **extra: str) -> subprocess.CompletedProcess:
    """Run the real startup steps in a process with its own home."""
    dropped = ("XDG_DATA_HOME", "POLYGLOT_AI_DATA_DIR")
    env = {k: v for k, v in os.environ.items() if k not in dropped}
    env.update(
        HOME=str(home),
        PATH=str(home / "no-bin"),  # no zenity: a failure must not open a dialog
        QT_QPA_PLATFORM="offscreen",
        PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring",
        PYTHONPATH=os.pathsep.join(p for p in sys.path if p),
        **extra,
    )
    return subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120
    )


@pytest.fixture
def share(tmp_path):
    """A home's ``.local/share`` holding legacy data."""
    share = tmp_path / ".local" / "share"
    (share / "codex-desktop").mkdir(parents=True)
    (share / "codex-desktop" / "polyglot.db").write_text("conversations")
    return share


linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux data directory")


@linux_only
def test_startup_migrates_before_logging_creates_the_data_directory(tmp_path, share):
    done = _start(tmp_path, _START)
    assert done.returncode == 0, done.stderr
    assert (share / "polyglot-ai" / "polyglot.db").read_text() == "conversations"
    assert not (share / "codex-desktop").exists()
    log = (share / "polyglot-ai" / "logs" / "polyglot-ai.log").read_text()
    assert log.count("Migrated data directory") == 1


@linux_only
def test_a_failed_migration_stops_startup_and_the_next_start_recovers(tmp_path, share):
    failed = _start(tmp_path, _START_WITH_A_FAILING_COPY)
    assert failed.returncode == 13, failed.stderr
    assert "No space left on device" in failed.stderr
    assert str(share / "codex-desktop") in failed.stderr
    assert _contents(share) == {"codex-desktop/polyglot.db": "conversations"}
    assert not (share / "polyglot-ai").exists()

    done = _start(tmp_path, _START)
    assert done.returncode == 0, done.stderr
    assert (share / "polyglot-ai" / "polyglot.db").read_text() == "conversations"


@linux_only
def test_a_failed_migration_does_not_stop_a_copy_with_its_own_data_directory(tmp_path, share):
    done = _start(tmp_path, _START_WITH_A_FAILING_COPY, POLYGLOT_AI_DATA_DIR=str(tmp_path / "own"))
    assert done.returncode == 0, done.stderr
    assert "Failed to migrate data" in (tmp_path / "own/logs/polyglot-ai.log").read_text()
    assert not (share / "polyglot-ai").exists()

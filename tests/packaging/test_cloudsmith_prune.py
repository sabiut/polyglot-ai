"""The release job's Cloudsmith prune step.

The repository once filled its 50 GB allowance and uploads were
refused; this step keeps the newest few releases and deletes the rest.
It deletes published packages, so what it selects is pinned here.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_SCRIPT = _REPO_ROOT / ".github" / "scripts" / "cloudsmith_prune.py"

_spec = importlib.util.spec_from_file_location("cloudsmith_prune", _SCRIPT)
prune = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prune)

REPO = "acme/apps"


def _pkg(version, fmt="deb", distro="ubuntu", release="noble", name="polyglot-ai", size=10**9):
    slug = f"{name}-{version}-{distro}-{release}"
    return {
        "name": name,
        "version": version,
        "format": fmt,
        "slug_perm": slug,
        "filename": f"{name}_{version}.{fmt}",
        "size": size,
        "distro": {"slug": distro},
        "distro_version": {"slug": release},
    }


def _release(version):
    """One release as the workflow publishes it: a deb and an rpm, two targets each."""
    return [
        _pkg(version, "deb", "ubuntu", "noble"),
        _pkg(version, "deb", "debian", "trixie"),
        _pkg(f"{version}-1.fc45", "rpm", "fedora", "45"),
        _pkg(f"{version}-1.fc45", "rpm", "fedora", "44"),
    ]


class _Api:
    """A fake Cloudsmith: serves the package list, records deletions."""

    def __init__(self, packages, delete_status=204):
        self.packages = list(packages)
        self.delete_status = delete_status
        self.deleted: list[str] = []
        self.keys: set = set()

    def __call__(self, method, url, api_key):
        self.keys.add(api_key)
        if method == "GET":
            page = int(url.rsplit("page=", 1)[1])
            size = prune._PAGE_SIZE
            chunk = self.packages[(page - 1) * size : page * size]
            if not chunk and page > 1:
                return 404, b'{"detail": "Invalid page."}', {}
            return 200, json.dumps(chunk).encode(), {}
        slug = url.rstrip("/").rsplit("/", 1)[1]
        if self.delete_status >= 400:
            return self.delete_status, b'{"detail": "You do not have permission."}', {}
        self.deleted.append(slug)
        return self.delete_status, b"", {}


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(prune.time, "sleep", lambda _s: None)


class TestVersions:
    def test_deb_and_rpm_versions_are_the_same_release(self):
        assert prune.release_of("0.18.31") == "0.18.31"
        assert prune.release_of("0.18.31-1.fc45") == "0.18.31"
        assert prune.release_of("v0.18.32") == "0.18.32"

    def test_releases_sort_numerically(self):
        releases = ["0.18.9", "0.18.10", "0.16.0", "0.19.0", "0.18.2"]
        assert sorted(releases, key=prune.sort_key) == [
            "0.16.0",
            "0.18.2",
            "0.18.9",
            "0.18.10",
            "0.19.0",
        ]

    def test_prerelease_sorts_below_its_release(self):
        assert prune.sort_key("0.19.0rc1") < prune.sort_key("0.19.0")
        assert prune.sort_key("0.18.99") < prune.sort_key("0.19.0rc1")


class TestPlan:
    PACKAGES = [p for v in ("0.18.8", "0.18.9", "0.18.10", "0.18.11") for p in _release(v)]

    def test_keeps_the_newest_releases_and_every_copy_of_them(self):
        kept, doomed = prune.plan(self.PACKAGES, keep=2)
        assert kept == {"polyglot-ai": ["0.18.11", "0.18.10"]}
        assert {prune.release_of(p["version"]) for p in doomed} == {"0.18.8", "0.18.9"}
        assert len(doomed) == 8  # deb x2 + rpm x2 for each of the two old releases

    def test_the_incoming_release_takes_one_of_the_slots(self):
        kept, doomed = prune.plan(self.PACKAGES, keep=2, incoming="v0.18.12")
        assert kept == {"polyglot-ai": ["0.18.12", "0.18.11"]}
        assert {prune.release_of(p["version"]) for p in doomed} == {
            "0.18.8",
            "0.18.9",
            "0.18.10",
        }

    def test_republishing_a_kept_release_changes_nothing(self):
        assert prune.plan(self.PACKAGES, keep=2, incoming="0.18.11") == prune.plan(
            self.PACKAGES, keep=2
        )

    def test_backfilling_an_old_release_does_not_delete_it(self):
        kept, doomed = prune.plan(self.PACKAGES, keep=2, incoming="v0.18.8")
        assert kept == {"polyglot-ai": ["0.18.11", "0.18.10", "0.18.8"]}
        assert {prune.release_of(p["version"]) for p in doomed} == {"0.18.9"}

    def test_fewer_releases_than_the_limit_deletes_nothing(self):
        assert prune.plan(self.PACKAGES, keep=10)[1] == []

    def test_each_package_name_is_pruned_on_its_own(self):
        packages = self.PACKAGES + [_pkg("0.1.0", name="helper"), _pkg("0.2.0", name="helper")]
        kept, doomed = prune.plan(packages, keep=1)
        assert kept == {"polyglot-ai": ["0.18.11"], "helper": ["0.2.0"]}
        assert [p["version"] for p in doomed if p["name"] == "helper"] == ["0.1.0"]

    def test_keep_must_be_positive(self):
        with pytest.raises(ValueError):
            prune.plan(self.PACKAGES, keep=0)


class TestRun:
    PACKAGES = [p for v in ("0.18.27", "0.18.28", "0.18.29", "0.18.30") for p in _release(v)]

    def test_deletes_only_the_old_releases(self, monkeypatch, capsys):
        monkeypatch.setenv("CLOUDSMITH_API_KEY", "k")
        api = _Api(self.PACKAGES)
        code = prune.main([REPO, "--keep", "3", "--incoming", "v0.18.31"], request=api)
        assert code == 0
        assert len(api.deleted) == 8
        assert all("0.18.27" in slug or "0.18.28" in slug for slug in api.deleted)
        assert api.keys == {"k"}
        out = capsys.readouterr().out
        assert "keeping polyglot-ai: 0.18.31, 0.18.30, 0.18.29" in out
        assert "Deleting 8 packages (8.0 GB) from 2 releases: 0.18.27 … 0.18.28" in out

    def test_dry_run_deletes_nothing(self, monkeypatch, capsys):
        monkeypatch.setenv("CLOUDSMITH_API_KEY", "k")
        api = _Api(self.PACKAGES)
        assert prune.main([REPO, "--keep", "1", "--dry-run"], request=api) == 0
        assert api.deleted == []
        assert "Would delete 12 packages" in capsys.readouterr().out

    def test_nothing_to_prune(self, monkeypatch, capsys):
        monkeypatch.setenv("CLOUDSMITH_API_KEY", "k")
        api = _Api(self.PACKAGES)
        assert prune.main([REPO, "--keep", "5", "--incoming", "0.18.31"], request=api) == 0
        assert api.deleted == []
        assert "Nothing to prune." in capsys.readouterr().out

    def test_without_a_key_nothing_is_deleted(self, monkeypatch, capsys):
        monkeypatch.delenv("CLOUDSMITH_API_KEY", raising=False)
        api = _Api(self.PACKAGES)
        assert prune.main([REPO, "--keep", "1"], request=api) == 1
        assert api.deleted == []
        assert "CLOUDSMITH_API_KEY is not set" in capsys.readouterr().out

    def test_a_key_that_may_not_delete_stops_at_the_first_refusal(self, monkeypatch, capsys):
        monkeypatch.setenv("CLOUDSMITH_API_KEY", "k")
        calls = []
        api = _Api(self.PACKAGES, delete_status=403)

        def counting(method, url, key):
            calls.append(method)
            return api(method, url, key)

        assert prune.main([REPO, "--keep", "1"], request=counting) == 1
        assert calls.count("DELETE") == 1
        assert "not allowed to delete" in capsys.readouterr().out

    def test_a_package_already_gone_is_not_a_failure(self, monkeypatch):
        monkeypatch.setenv("CLOUDSMITH_API_KEY", "k")
        api = _Api(self.PACKAGES, delete_status=404)

        def gone(method, url, key):
            if method == "DELETE":
                return 404, b'{"detail": "Not found."}', {}
            return api(method, url, key)

        assert prune.main([REPO, "--keep", "1"], request=gone) == 0

    def test_listing_failure_is_reported_and_deletes_nothing(self, monkeypatch, capsys):
        monkeypatch.setenv("CLOUDSMITH_API_KEY", "k")

        def broken(method, url, key):
            return 401, b'{"detail": "Invalid token."}', {}

        assert prune.main([REPO], request=broken) == 1
        assert "HTTP 401 Invalid token." in capsys.readouterr().out

    def test_reads_every_page(self, monkeypatch):
        many = [_pkg(f"0.1.{i}") for i in range(prune._PAGE_SIZE + 7)]
        assert len(prune.list_packages(REPO, None, _Api(many))) == prune._PAGE_SIZE + 7

    def test_exactly_one_full_page(self):
        many = [_pkg(f"0.1.{i}") for i in range(prune._PAGE_SIZE)]
        assert len(prune.list_packages(REPO, None, _Api(many))) == prune._PAGE_SIZE

    def test_rate_limited_calls_are_retried(self, monkeypatch):
        monkeypatch.setenv("CLOUDSMITH_API_KEY", "k")
        api = _Api(self.PACKAGES)
        seen = {"n": 0}

        def flaky(method, url, key):
            if method == "DELETE":
                seen["n"] += 1
                if seen["n"] == 1:
                    return 429, b"", {"Retry-After": "1"}
            return api(method, url, key)

        assert prune.main([REPO, "--keep", "3"], request=flaky) == 0
        assert len(api.deleted) == 4


class TestWorkflows:
    """Both publish workflows prune before they push."""

    @pytest.mark.parametrize("workflow", ["release.yml", "publish-existing-release.yml"])
    def test_prune_runs_before_the_first_push(self, workflow):
        text = (_REPO_ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
        assert "cloudsmith_prune.py" in text
        assert "--keep 5" in text
        assert text.index("cloudsmith_prune.py") < text.index("cloudsmith push deb")
        # The script lives in the repository, so the job must check it out,
        # and before the packages arrive: checkout empties the workspace.
        job = text[text.index("Cloudsmith") :]
        assert "actions/checkout@v4" in job

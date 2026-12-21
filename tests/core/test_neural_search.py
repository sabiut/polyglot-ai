"""Deep search integration without network or model downloads."""

import hashlib
import os
import sys
import threading
from pathlib import Path

import pytest

from polyglot_ai.core.ai.context import ContextBuilder
from polyglot_ai.core.embeddings import MiniLM, NeuralSearch, _artifact
from polyglot_ai.core.indexer import ProjectIndexer


class Encoder:
    version = "test-model"

    def __init__(self):
        self.inputs = []

    def encode(self, texts):
        self.inputs.extend(texts)
        return [[3, 0] if "shipping" in t or "delivery" in t else [0, 7] for t in texts]


def project(tmp_path, encoder, wait=5):
    root = tmp_path / "project"
    root.mkdir(exist_ok=True)
    neural = NeuralSearch(tmp_path / "cache", lambda _: encoder, wait=wait)
    index = ProjectIndexer(neural=neural)
    index._build_sync(root)
    return index


def test_only_deep_uses_embeddings_and_selects_matching_lines(tmp_path):
    encoder = Encoder()
    root = tmp_path / "project"
    root.mkdir()
    (root / "account.py").write_text("balance = 456")
    (root / "cart.py").write_text("# padding\n" * 1320 + "def shipping_cost(): return 7123")
    idx = project(tmp_path, encoder)
    builder = ContextBuilder(root)
    builder.set_indexer(idx)
    for mode in ["off", "minimal", "smart"]:
        assert "7123" not in builder.build_augmented_prompt("delivery", mode=mode)
    assert not encoder.inputs and idx.neural.model is None
    prompt = builder.build_augmented_prompt("delivery", mode="deep")
    assert "7123" in prompt and "balance = 456" not in prompt
    assert idx.query("delivery", deep=True) == [("cart.py", 24.0)]


def test_persistent_cache_is_versioned_and_changes_are_revalidated(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    path = root / "fees.py"
    path.write_text("shipping = 45")
    encoder = Encoder()
    assert project(tmp_path, encoder).query("delivery", deep=True)
    encoder.inputs.clear()
    assert project(tmp_path, encoder).query("delivery", deep=True)
    assert encoder.inputs == ["delivery"]
    encoder.version = "next-model"
    index = project(tmp_path, encoder)
    assert index.query("delivery", deep=True)
    assert any("shipping" in t for t in encoder.inputs)
    path.write_text("balance = 1")
    index.update_file(path)
    assert not index.query("delivery", deep=True)
    path.write_text("shipping = 100")
    index.update_file(path)
    assert index.query("delivery", deep=True)
    path.unlink()
    index.remove_file(path)
    assert not index.query("delivery", deep=True)


def test_ignored_secret_and_replaced_files_never_reach_encoder(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / ".polyglotignore").write_text("private.py")
    (root / "private.py").write_text("shipping = 1")
    (root / "token.py").write_text('AWS_SECRET_ACCESS_KEY = "AKIAIOSFODNN7EXAMPLEKEY9"')
    path = root / "changed.py"
    path.write_text("shipping = 2")
    (root / "ok.py").write_text("balance = 1")
    encoder = Encoder()
    index = project(tmp_path, encoder)
    path.unlink()
    path.symlink_to(root / "private.py")
    assert not index.query("delivery", deep=True)
    assert len(encoder.inputs) == 2
    assert "balance" in encoder.inputs[0]


def test_failed_model_keeps_code_search_available(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "fees.py").write_text("shipping = 4")
    idx = project(tmp_path, Encoder())

    def offline(folder):
        raise OSError("Offline")

    idx.neural.factory = offline
    assert idx.query("shipping", deep=True) == idx.query("shipping")
    assert "Unavailable" in idx.neural.status


def test_inflight_job_cannot_publish_after_project_switch(tmp_path):
    gate, started = threading.Event(), threading.Event()

    class Slow(Encoder):
        def encode(self, texts):
            started.set()
            assert gate.wait(5)
            return super().encode(texts)

    root = tmp_path / "project"
    root.mkdir()
    (root / "fees.py").write_text("shipping = 4")
    idx = project(tmp_path, Slow(), wait=0)
    assert idx.query("shipping", deep=True)
    job = idx.neural._job
    assert started.wait(5)
    other = tmp_path / "other"
    other.mkdir()
    (other / "fees.py").write_text("balance = 42")
    idx._build_sync(other)
    gate.set()
    assert job.wait(5)
    assert not idx.neural._batches
    idx.neural.wait = 5
    assert not idx.query("delivery", deep=True)


def test_bad_download_is_never_installed(tmp_path, monkeypatch):
    import httpx
    import contextlib

    def download(*args, **kwargs):
        return contextlib.nullcontext(
            httpx.Response(
                200, content=b"invalid", request=httpx.Request("GET", "https://example.org")
            )
        )

    monkeypatch.setattr(httpx, "stream", download)
    with pytest.raises(ValueError, match="checksum"):
        _artifact(tmp_path, "model.onnx", "wrong")
    assert not list(tmp_path.iterdir())


def _minilm_sources():
    """Look only for public model files, leaving the app's isolated data dir alone."""
    from polyglot_ai.constants import DATA_DIR

    override = os.environ.get("POLYGLOT_TEST_MINILM_DIR")
    if override:
        yield Path(override).expanduser()
        return
    yield DATA_DIR / "models" / "minilm"
    # HOME may be a temporary directory for the entire pytest process.
    if os.name == "posix":
        import pwd

        try:
            home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        except (KeyError, OSError):
            return
        base = "Library/Application Support" if sys.platform == "darwin" else ".local/share"
        yield home / base / "polyglot-ai/models/minilm"


def _stage_minilm(destination):
    from polyglot_ai.core import embeddings

    artifacts = {
        "model_quint8_avx2.onnx": embeddings._MODEL,
        "tokenizer.json": embeddings._TOKENIZER,
    }
    for folder in dict.fromkeys(_minilm_sources()):
        try:
            files = {name: (folder / name).read_bytes() for name in artifacts}
        except OSError:
            continue
        if all(
            hashlib.sha256(files[name]).hexdigest() == digest for name, digest in artifacts.items()
        ):
            destination.mkdir()
            for name, data in files.items():
                (destination / name).write_bytes(data)
            return destination
    if os.environ.get("POLYGLOT_TEST_MINILM_DIR"):
        pytest.fail("POLYGLOT_TEST_MINILM_DIR must contain both verified MiniLM files")
    pytest.skip(
        "No verified local MiniLM files found. Set POLYGLOT_TEST_MINILM_DIR to supply them."
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX account home lookup")
def test_isolated_home_stages_verified_model_only(tmp_path, monkeypatch):
    import pwd
    from types import SimpleNamespace
    from polyglot_ai import constants
    from polyglot_ai.core import embeddings

    monkeypatch.delenv("POLYGLOT_TEST_MINILM_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "isolated"))
    monkeypatch.setattr(constants, "DATA_DIR", tmp_path / "isolated/data")
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(tmp_path)))
    base = "Library/Application Support" if sys.platform == "darwin" else ".local/share"
    source = tmp_path / base / "polyglot-ai/models/minilm"
    source.mkdir(parents=True)
    (source / "model_quint8_avx2.onnx").write_bytes(b"weights")
    (source / "tokenizer.json").write_bytes(b"tokens")
    (source / "index.sqlite").write_bytes(b"private")
    monkeypatch.setattr(embeddings, "_MODEL", hashlib.sha256(b"weights").hexdigest())
    monkeypatch.setattr(embeddings, "_TOKENIZER", hashlib.sha256(b"tokens").hexdigest())

    staged = _stage_minilm(tmp_path / "staged")
    assert {p.name for p in staged.iterdir()} == {"model_quint8_avx2.onnx", "tokenizer.json"}
    assert (staged / "model_quint8_avx2.onnx").read_bytes() == b"weights"
    assert not constants.DATA_DIR.exists()


def test_explicit_minilm_directory_rejects_corrupt_files(tmp_path, monkeypatch):
    monkeypatch.setenv("POLYGLOT_TEST_MINILM_DIR", str(tmp_path))
    (tmp_path / "model_quint8_avx2.onnx").write_bytes(b"bad")
    (tmp_path / "tokenizer.json").write_bytes(b"bad")
    with pytest.raises(pytest.fail.Exception, match="verified MiniLM"):
        _stage_minilm(tmp_path / "staged")
    assert not (tmp_path / "staged").exists()


def test_local_minilm_semantic_smoke(tmp_path):
    """Exercise real weights only if already installed. Never fetch during tests."""
    folder = _stage_minilm(tmp_path / "minilm")
    root = tmp_path / "project"
    root.mkdir()
    (root / "cart.py").write_text(
        'def calculate_invoice_total():\n    """Add shipping fees and sales tax."""\n    pass'
    )
    (root / "record.py").write_text(
        'def persist_data():\n    """Write records to disk."""\n    pass'
    )
    index = project(tmp_path, MiniLM(folder))
    assert not index.query("cost of delivery")
    assert index.query("cost of delivery", deep=True)[0][0] == "cart.py"
    assert index.query("save information", deep=True)[0][0] == "record.py"


def test_hub_with_many_related_identifiers_cannot_displace_exact_filename(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "delivery.py").write_text("fee = 42")
    (root / "hub.py").write_text("def shipping_alpha_beta_gamma_delta_epsilon_zeta_theta(): pass")
    idx = project(tmp_path, Encoder())
    monkeypatch.setattr(
        idx, "_related", lambda terms: [(term, 1) for term in idx._vectors["hub.py"]]
    )
    assert idx.query("delivery", deep=True)[0][0] == "delivery.py"

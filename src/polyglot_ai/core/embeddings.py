"""Local Deep search. Only public model artifacts are downloaded."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from polyglot_ai.core.context_files import read_source

logger = logging.getLogger(__name__)
_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
_URL = f"https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/{_REVISION}"
_TOKENIZER = "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037"
_MODEL = "b941bf19f1f1283680f449fa6a7336bb5600bdcd5f84d10ddc5cd72218a0fd21"


def _artifact(folder, name, digest):
    path = folder / Path(name).name
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
        return path
    import httpx

    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as out:
        tmp = Path(out.name)
    try:
        with httpx.stream("GET", f"{_URL}/{name}", follow_redirects=True, timeout=30) as res:
            res.raise_for_status()
            with tmp.open("wb") as out:
                for chunk in res.iter_bytes():
                    out.write(chunk)
                    if out.tell() > 24_000_000:
                        raise ValueError("Unexpected embedding artifact size")
        if hashlib.sha256(tmp.read_bytes()).hexdigest() != digest:
            raise ValueError("Embedding artifact checksum mismatch")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


class MiniLM:
    version = _MODEL + "-chunks-v1"

    def __init__(self, folder):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        ort.disable_telemetry_events()
        self.tokenizer = Tokenizer.from_file(str(_artifact(folder, "tokenizer.json", _TOKENIZER)))
        self.tokenizer.enable_truncation(max_length=256)
        self.tokenizer.enable_padding()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        self.session = ort.InferenceSession(
            str(_artifact(folder, "onnx/model_quint8_avx2.onnx", _MODEL)),
            opts,
            providers=["CPUExecutionProvider"],
        )

    def encode(self, texts):
        import numpy as np

        batch = self.tokenizer.encode_batch(texts)
        ids = np.asarray([t.ids for t in batch], dtype=np.int64)
        mask = np.asarray([t.attention_mask for t in batch], dtype=np.int64)
        hidden = self.session.run(
            None, {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
        )[0]
        return (hidden * mask[..., None].astype("float32")).sum(axis=1) / mask.sum(axis=1)[:, None]


def _chunks(rel, text):
    """Represent code as natural-language identifiers, comments and string words."""
    words, start = [], 1
    prefix = " ".join(re.findall(r"\w+", rel.replace("_", " ")))[:120]
    for line, raw in enumerate(text.splitlines(), 1):
        raw = re.sub(r"([a-z])([A-Z])", r"\1 \2", raw[:500])
        tokens = re.findall(r"[^\W_]{2,}", raw)
        if not tokens:
            continue
        if not words:
            start = line
        words.extend(tokens[:32])
        if len(words) >= 110:
            yield start, prefix + " " + " ".join(words)
            words = []
    if words:
        yield start, prefix + " " + " ".join(words)


def _unit(matrix, count):
    import numpy as np

    values = np.asarray(matrix, dtype="<f4")
    if values.ndim != 2 or len(values) != count:
        raise ValueError("Invalid embedding shape")
    norms = np.linalg.norm(values, axis=1, keepdims=True)
    if not np.all(np.isfinite(norms) & (norms > 0)):
        raise ValueError("Invalid embedding values")
    return values / norms


class NeuralSearch:
    """Build in batches in the background. A query can use completed batches immediately."""

    def __init__(self, folder, factory=MiniLM, wait=1.5):
        self.folder = folder
        self.factory = factory
        self.wait = wait
        self.model = None
        self._lock = threading.Lock()
        self._job = None
        self._load_lock = threading.Lock()
        self._batches = []
        self._retry = 0
        self.status = "Idle"

    def invalidate(self):
        with self._lock:
            self._job = None
            self._batches.clear()
            self.status = "Awaiting Deep search"

    def start(self, root, files):
        with self._lock:
            if time.monotonic() < self._retry:
                return None
            if self._job is None:
                self._job = threading.Event()
                self.status = "Preparing local model"
                threading.Thread(
                    target=self._build,
                    args=(self._job, root, files),
                    name="deep-index",
                    daemon=True,
                ).start()
            return self._job

    def current(self, job):
        with self._lock:
            return self._job is job

    def search(self, job, query, limit):
        if job is None:
            return {}
        with self._lock:
            cold = not self._batches
        if cold:
            job.wait(self.wait)
        with self._lock:
            if self._job is not job or not self._batches:
                return {}
            batches = tuple(self._batches)
        try:
            vector = _unit(self.model.encode([query]), 1)[0]
            hits = {}
            for locations, matrix in batches:
                for (rel, line), score in zip(locations, matrix @ vector):
                    if score >= 0.30 and (rel not in hits or score > hits[rel][0]):
                        hits[rel] = (float(score), line)
            return dict(sorted(hits.items(), key=lambda x: (-x[1][0], x[0]))[:limit])
        except Exception:
            self._failed(job)
            return {}

    def _failed(self, job):
        logger.warning("Local neural search unavailable, using code search", exc_info=True)
        with self._lock:
            if self._job is job:
                self._retry = time.monotonic() + 60
                self._job = None
                self._batches.clear()
                self.status = "Unavailable · using code search"

    def _build(self, job, root, files):
        try:
            with self._load_lock:
                if self._job is not job:
                    return
                if self.model is None:
                    self.model = self.factory(self.folder / "models" / "minilm")
            cache = self.folder / "code-index"
            cache.mkdir(mode=0o700, parents=True, exist_ok=True)
            key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()
            with contextlib.closing(sqlite3.connect(cache / (key + ".vectors"))) as db:
                db.execute("CREATE TABLE IF NOT EXISTS vectors(id TEXT PRIMARY KEY, data BLOB)")
                db.execute("CREATE TEMP TABLE live(id TEXT PRIMARY KEY)")
                self._index(job, root, files, db)
        except Exception:
            self._failed(job)
        finally:
            job.set()

    def _index(self, job, root, files, db):
        import numpy as np

        locations, vectors, pending = [], [], {}
        total = 0

        def flush():
            nonlocal total
            if pending:
                matrix = _unit(self.model.encode(list(pending.values())), len(pending))
                db.executemany(
                    "INSERT OR REPLACE INTO vectors VALUES(?,?)",
                    [(k, v.tobytes()) for k, v in zip(pending, matrix)],
                )
                pending.clear()
            if not locations:
                return
            values = np.stack(
                [
                    np.frombuffer(
                        db.execute("SELECT data FROM vectors WHERE id=?", (k,)).fetchone()[0],
                        dtype="<f4",
                    )
                    for k in vectors
                ]
            )
            db.commit()
            with self._lock:
                if self._job is job:
                    total += len(locations)
                    self._batches.append((locations.copy(), values))
                    self.status = f"Indexing · {total:,} code chunks"
            locations.clear()
            vectors.clear()

        for rel in files:
            if self._job is not job:
                return
            text = read_source(root / rel, root)
            if not text:
                continue
            for line, chunk in _chunks(rel, text):
                if self._job is not job:
                    return
                k = hashlib.sha256((self.model.version + "\0" + chunk).encode()).hexdigest()
                db.execute("INSERT OR IGNORE INTO live VALUES(?)", (k,))
                if not db.execute("SELECT 1 FROM vectors WHERE id=?", (k,)).fetchone():
                    pending[k] = chunk
                locations.append((rel, line))
                vectors.append(k)
                if len(pending) >= 12 or len(locations) >= 256:
                    flush()
        flush()
        with self._lock:
            if self._job is job:
                db.execute("DELETE FROM vectors WHERE id NOT IN (SELECT id FROM live)")
                db.commit()
                self.status = f"Ready · {total:,} code chunks"

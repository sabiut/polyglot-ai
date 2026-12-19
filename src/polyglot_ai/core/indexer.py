"""Local code search with incremental BM25 statistics and symbol locations."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path

from polyglot_ai.core.context_files import ignored, may_descend, may_enter_context, read_source

logger = logging.getLogger(__name__)
_STOP = set(
    "the how does why what can for and from are with please this that work works when where which into project implement show explain".split()
)
_DECL = re.compile(
    r"^\s*(?:export\s+)?(?:public\s+|private\s+|static\s+|async\s+)*(?:class|fn|function|func|interface|struct|def|const|void|let)\s+(\w+)",
    re.M,
)


def _tokenize(text):
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return [w for w in re.findall(r"[a-z][a-z0-9]+", text.lower()) if w not in _STOP]


def _analyse(path, text):
    symbols, imports = [], []
    if path.suffix == ".py":
        try:
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    symbols.append((node.name, node.lineno, node.end_lineno))
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
                elif isinstance(node, ast.Import):
                    imports.extend(a.name for a in node.names)
        except (SyntaxError, RecursionError, ValueError):
            pass
    if not symbols:
        for i, line in enumerate(text.splitlines(), 1):
            match = _DECL.match(line)
            if match:
                symbols.append((match[1], i, i + 70))
        imports.extend(re.findall(r"""(?:from\s+|require\()["']([^"']+)""", text))
    return Counter(_tokenize(text)), symbols, imports


class ProjectIndexer:
    def __init__(self, cache_dir: Path | None = None, *, neural=None):
        self.neural = neural
        self._cache_dir = cache_dir
        self._project_root = None
        self._lock = threading.RLock()
        self._generation = 0
        self._files = set()
        self._tf = {}
        self._symbols = {}
        self._imports = {}
        self._df = Counter()
        self._length = {}
        self._total = 0
        self._vectors = {}
        self._postings = {}
        self.build_seconds = 0
        self.reused = 0

    @property
    def _doc_count(self):
        return len(self._files)

    @property
    def is_ready(self):
        return bool(self._files)

    async def build_index(self, project_root):
        self._generation += 1
        generation = self._generation
        await asyncio.to_thread(self._build_sync, project_root, generation)

    def _build_sync(self, project_root, generation=None):
        with self._lock:
            if generation is not None and generation != self._generation:
                return
            if self.neural:
                self.neural.invalidate()
            started = time.monotonic()
            self.reused = 0
            self._project_root = project_root
            for rel in list(self._files):
                self._drop(rel)
            db = None
            try:
                if self._cache_dir:
                    self._cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    key = hashlib.sha256(str(project_root.resolve()).encode()).hexdigest()
                    db = sqlite3.connect(self._cache_dir / (key + ".sqlite"))
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS files(path PRIMARY KEY, digest, metadata)"
                    )
                    db.execute("CREATE TEMP TABLE live(path PRIMARY KEY)")
                for path in self._walk_files(project_root):
                    if generation is not None and generation != self._generation:
                        return
                    text = read_source(path, project_root)
                    if not text:
                        continue
                    rel = path.relative_to(project_root).as_posix()
                    if db:
                        digest = hashlib.sha256(text.encode()).hexdigest()
                        row = db.execute(
                            "SELECT metadata FROM files WHERE path=? AND digest=?", (rel, digest)
                        ).fetchone()
                        db.execute("INSERT INTO live VALUES(?)", (rel,))
                        if row:
                            self.reused += 1
                            self._put(rel, *json.loads(row[0]))
                            continue
                    meta = _analyse(path, text)
                    self._put(rel, *meta)
                    if db:
                        db.execute(
                            "INSERT OR REPLACE INTO files VALUES(?,?,?)",
                            (rel, digest, json.dumps(meta)),
                        )
                if db:
                    db.execute("DELETE FROM files WHERE path NOT IN (SELECT path FROM live)")
                    db.commit()
            except (sqlite3.Error, OSError, ValueError):
                if not self._cache_dir:
                    raise
                logger.warning("Project cache unavailable, rebuilding in memory", exc_info=True)
                self._cache_dir = None
                self._build_sync(project_root, generation)
            finally:
                if db:
                    db.close()
                self.build_seconds = time.monotonic() - started

    should_index = staticmethod(may_enter_context)

    def _walk_files(self, root):
        for folder, dirs, names in os.walk(root):
            base = Path(folder)
            dirs[:] = sorted(
                d for d in dirs if may_descend(base / d) and not ignored(base / d, root)
            )
            for name in sorted(names):
                path = base / name
                if self.should_index(path, root):
                    yield path

    def _drop(self, rel):
        if rel in self._files:
            self._files.remove(rel)
            for word in self._vectors.pop(rel):
                self._postings[word].remove(rel)
                if not self._postings[word]:
                    del self._postings[word]
            for term in self._tf.pop(rel):
                self._df[term] -= 1
                if not self._df[term]:
                    del self._df[term]
            self._total -= self._length.pop(rel)
            del self._symbols[rel], self._imports[rel]

    def _put(self, rel, tf, symbols, imports):
        self._drop(rel)
        self._tf[rel] = tf
        self._files.add(rel)
        self._symbols[rel] = symbols
        self._imports[rel] = imports
        # Sparse local embeddings: each file is a context for the identifiers
        # in its API. Related terms can be found through shared contexts even
        # when a target module contains none of the user's query words.
        concepts = Counter(_tokenize(Path(rel).stem))
        for name, _, _ in symbols:
            concepts.update(_tokenize(name))
        for module in imports:
            concepts.update(_tokenize(module.split(".")[-1]))
        self._vectors[rel] = set(concepts)
        for word in concepts:
            self._postings.setdefault(word, set()).add(rel)
        self._df.update(tf.keys())
        self._length[rel] = sum(tf.values())
        self._total += self._length[rel]

    def update_file(self, path):
        with self._lock:
            root = self._project_root
            if not root or not path.is_relative_to(root):
                return
            if path.name in (".gitignore", ".polyglotignore"):
                self._build_sync(root)
                return
            if self.neural:
                self.neural.invalidate()
            rel = path.relative_to(root).as_posix()
            text = read_source(path, root)
            if text:
                self._put(rel, *_analyse(path, text))
            else:
                self._drop(rel)

    def remove_file(self, path):
        with self._lock:
            root = self._project_root
            if not root or not path.is_relative_to(root):
                return
            if path.name in (".gitignore", ".polyglotignore"):
                self._build_sync(root)
                return
            if self.neural:
                self.neural.invalidate()
            rel = path.relative_to(root).as_posix()
            if rel in self._files:
                self._drop(rel)
            else:
                for name in list(self._files):
                    if name.startswith(rel + "/"):
                        self._drop(name)

    def _related(self, terms):
        """Cosine similarity of binary term vectors in project document space."""
        matches = Counter()
        for term in terms:
            contexts = self._postings.get(term, ())
            if not contexts or len(contexts) > 200:
                continue
            links = Counter(
                word for rel in contexts for word in self._vectors[rel] if word not in terms
            )
            for word, count in links.items():
                others = self._postings[word]
                if len(others) > 200 or len(others) == count:
                    continue
                matches[word] += count / math.sqrt(len(contexts) * len(others))
        return sorted(matches.items(), key=lambda pair: (-pair[1], pair[0]))[:12]

    def query(self, text, top_k=5, *, active="", recent=(), deep=False, anchors=None):
        hits = {}
        if deep and self.neural and text.strip():
            with self._lock:
                job = (
                    self.neural.start(self._project_root, sorted(self._files))
                    if self._files
                    else None
                )
            hits = self.neural.search(job, text, top_k)
        with self._lock:
            if hits and not self.neural.current(job):
                hits = {}
            terms = set(_tokenize(text))
            query_lower = text.lower()
            recent = set(recent)
            scores = {}
            mean = max(1, self._total / max(1, self._doc_count))
            for rel, tf in self._tf.items():
                norm = 0.3 + 0.9 * self._length[rel] / mean
                score = 0
                for w in terms.intersection(tf):
                    idf = math.log((self._doc_count + 1) / (self._df[w] + 0.5))
                    score += idf * 2.2 * tf[w] / (tf[w] + norm)
                stem = Path(rel).stem
                stem_terms = set(_tokenize(stem))
                score += 9 * len(terms.intersection(stem_terms))
                if len(stem_terms) > 1 and stem_terms <= terms:
                    score += 14
                if stem.lower() in terms:
                    score += 10
                if any(
                    len(name) > 4 and name.lower() in query_lower
                    for name, _, _ in self._symbols[rel]
                ):
                    score += 16
                if "test" not in text.lower() and ("tests/" in rel or stem.startswith("test_")):
                    score *= 0.36
                if rel.endswith((".md", ".html", ".svg", ".xml")):
                    score *= 0.45
                if rel in recent and score:
                    score += 3
                if rel == active:
                    score += 7
                if score:
                    scores[rel] = score
            for rel, (similarity, line) in hits.items():
                if rel not in self._files:
                    continue
                bonus = 32 * (similarity - 0.25)
                if "test" not in query_lower and (
                    "tests/" in rel or Path(rel).stem.startswith("test_")
                ):
                    bonus *= 0.36
                if anchors is not None and (not scores.get(rel) or bonus > scores[rel]):
                    anchors[rel] = line
                scores[rel] = scores.get(rel, 0) + bonus
            ranked = sorted(scores, key=lambda f: (-scores[f], f))
            if deep:
                # Multiple graph paths to a central module are correlated evidence.
                # Bound their combined effect below an exact filename match.
                graph = Counter()
                for word, weight in self._related(terms):
                    for rel in self._postings[word]:
                        graph[rel] += 3 * weight
                # Include direct dependencies and reverse importers of the strongest matches.
                for seed in ranked[:2]:
                    for rel in self._files:
                        if rel != seed and (
                            self._imports_file(seed, rel) or self._imports_file(rel, seed)
                        ):
                            graph[rel] += 6
                for rel, weight in graph.items():
                    scores[rel] = scores.get(rel, 0) + min(weight, 8)
            return sorted(scores.items(), key=lambda x: (-x[1], x[0]))[:top_k]

    def files_with(self, name):
        """Indexed files that contain every word of the identifier ``name``."""
        words = set(_tokenize(name))
        with self._lock:
            if not words:
                return []
            return sorted(rel for rel, tf in self._tf.items() if words <= tf.keys())

    def importers(self, rel):
        """Indexed files that import the file ``rel`` (which need not be indexed itself)."""
        with self._lock:
            return sorted(f for f in self._files if f != rel and self._imports_file(f, rel))

    def _imports_file(self, source, target):
        # as_posix: on Windows str() gives "src\\upload", which matched no import.
        module = Path(target).with_suffix("").as_posix().replace("/", ".")
        for imp in self._imports[source]:
            target_module = imp.replace("/", ".").strip(".")
            if target_module and (module == target_module or module.endswith("." + target_module)):
                return True
        return False

    def excerpt(self, rel, text, query, limit, line=None):
        """Prefer matching declarations and the strongest matching body lines."""
        if len(text) <= limit:
            return text
        lines = text.splitlines(keepends=True)
        terms = set(_tokenize(query))
        with self._lock:
            symbols = self._symbols.get(rel, ())

        def score(i):
            return len(terms.intersection(_tokenize(lines[i][:500])))

        anchor = max(range(len(lines)), key=score)
        best = score(anchor)
        for name, start, end in symbols:
            weight = 3 * len(terms.intersection(_tokenize(name))) + 10 * (
                len(name) > 3 and name.lower() in query.lower()
            )
            if weight > best and start <= len(lines):
                anchor, best = start - 1, weight
        if line:
            anchor = min(len(lines) - 1, max(0, line - 1))
        start = anchor
        before = 0
        while start and before + len(lines[start - 1]) < limit // 5:
            start -= 1
            before += len(lines[start])
        return f"[from line {start + 1}]\n" + "".join(lines[start:])[: limit - 32]

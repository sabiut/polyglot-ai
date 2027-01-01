"""List or run the test files for one part of a split test run.

    python scripts/ci_shard.py INDEX TOTAL [--run]

The suite takes longer than one job's time limit on the slower hosted
runners, so CI runs it in parts. Every test file lands in exactly one
part. Files are dealt out largest first to whichever part is lightest,
so the parts stay roughly even as files are added, and the result
depends only on the files themselves.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def shards(total: int, root: Path = ROOT) -> list[list[str]]:
    if total < 1:
        raise ValueError("TOTAL must be at least 1")
    files = sorted(
        (path for path in (root / "tests").rglob("test_*.py")),
        key=lambda path: (-path.stat().st_size, path.as_posix()),
    )
    parts: list[list[str]] = [[] for _ in range(total)]
    weights = [0] * total
    for path in files:
        lightest = weights.index(min(weights))
        parts[lightest].append(path.relative_to(root).as_posix())
        weights[lightest] += path.stat().st_size
    return [sorted(part) for part in parts]


def main(argv: list[str]) -> int:
    try:
        index, total = int(argv[1]), int(argv[2])
        if not 1 <= index <= total or argv[3:] not in ([], ["--run"]):
            raise ValueError
    except (IndexError, ValueError):
        print("usage: ci_shard.py INDEX TOTAL [--run]  (1 <= INDEX <= TOTAL)", file=sys.stderr)
        return 2
    files = shards(total)[index - 1]
    if argv[3:]:
        if not files:
            print("Empty test shard", file=sys.stderr)
            return 2
        # Keep paths as arguments. Bash word splitting retains Windows CRs
        # and breaks paths containing spaces.
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *files], cwd=ROOT
        ).returncode
    print("\n".join(files))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

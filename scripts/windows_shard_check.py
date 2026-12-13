#!/usr/bin/env python3
"""Shard the Windows fleet suite and prove the shards run the same tests as one job did.

GRPH-2456. The Windows "Fleet + CLI tests" job was the longest job in CI, so the fleet
suite runs as parallel shards. Splitting is by test FILE (stdlib only, no plugin), packed
greedily by file size so the legs are roughly even, and deterministic so every leg and the
check job derive the same partition independently.

  windows_shard_check.py files  <tests-dir> <shard>/<total>   print this shard's files
  windows_shard_check.py verify <ids-all.txt> <ids-shard>...  compare collected node ids

`verify` is the coverage guard: the ids `pytest --collect-only -q` lists for the whole
suite must equal the union of the ids each shard ran, with none run twice. Exit 1 names
the ids that went missing or ran more than once.
"""
from __future__ import annotations

import sys
from pathlib import Path


def test_files(tests_dir: Path) -> list[Path]:
    """Every file pytest would collect from `tests_dir` by its default patterns."""
    found = {p for pat in ("test_*.py", "*_test.py") for p in tests_dir.rglob(pat)}
    return sorted(found, key=lambda p: p.as_posix())


def partition(files: list[Path], total: int) -> list[list[Path]]:
    """Largest-first greedy packing by size; ties broken by name so it is deterministic."""
    bins: list[list[Path]] = [[] for _ in range(total)]
    loads = [0] * total
    for path in sorted(files, key=lambda p: (-p.stat().st_size, p.as_posix())):
        i = loads.index(min(loads))
        bins[i].append(path)
        loads[i] += path.stat().st_size
    return [sorted(b, key=lambda p: p.as_posix()) for b in bins]


def parse_shard(value: str) -> tuple[int, int]:
    index, _, total = value.partition("/")
    i, n = int(index), int(total)
    if not 1 <= i <= n:
        raise ValueError(f"shard {value!r} must be i/n with 1 <= i <= n")
    return i, n


def read_ids(path: Path) -> list[str]:
    """Node ids from `pytest --collect-only -q` output; the summary lines are not ids."""
    return [ln.strip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if "::" in ln]


def verify(all_ids: list[str], shard_ids: list[list[str]]) -> list[str]:
    problems: list[str] = []
    expected = set(all_ids)
    seen: dict[str, int] = {}
    for ids in shard_ids:
        for i in ids:
            seen[i] = seen.get(i, 0) + 1
    problems += [f"missing from every shard: {i}" for i in sorted(expected - seen.keys())]
    problems += [f"not in the full suite: {i}" for i in sorted(seen.keys() - expected)]
    problems += [f"run {n} times: {i}" for i, n in sorted(seen.items()) if n > 1]
    return problems


def main(argv: list[str]) -> int:
    # LF, never CRLF: on Windows a text-mode stdout writes "\r\n", and the workflow feeds this
    # output to pytest through `$(cat ...)`. Bash does not split on "\r", so every path but the
    # last would reach pytest as "tests/test_x.py\r" — file not found, on every leg.
    sys.stdout.reconfigure(newline="\n")  # type: ignore[union-attr]
    if len(argv) == 3 and argv[0] == "files":
        i, n = parse_shard(argv[2])
        for path in partition(test_files(Path(argv[1])), n)[i - 1]:
            print(path.as_posix())
        return 0
    if len(argv) >= 3 and argv[0] == "verify":
        problems = verify(read_ids(Path(argv[1])), [read_ids(Path(p)) for p in argv[2:]])
        for line in problems:
            print(line)
        total = len(read_ids(Path(argv[1])))
        print(f"{total} ids in the full suite; {len(problems)} problem(s)")
        return 1 if problems else 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

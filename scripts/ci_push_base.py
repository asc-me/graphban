#!/usr/bin/env python3
"""What a push run on `main` compares with (GRPH-3551).

A push to `main` replaces a waiting run, so the run that does start may stand on top of
commits whose own runs were dropped. It must not compare with `github.event.before` (the
previous commit, which may never have been tested): it compares with the newest EARLIER main
commit whose CI run passed, so everything changed since then is covered by this one run.

Outputs (stdout, and `$GITHUB_OUTPUT` when set):

  base=<sha>     what the path filter, the stamp check and the fleet plan compare with.
                 Empty when nothing passing could be read on `main`.
  all=true       every suite must run: `main` push, and the last passing commit is unreadable.
  covers=<sha>   `main` only: the attestation also covers every commit in `covers..HEAD`.

A push to any other branch (`stable`) is unchanged: base is `--before`, `all` is false.
Run on a pull request the script prints nothing useful and exits 0.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Callable, Iterable

MAIN_REF = "refs/heads/main"


def gh_runs(repo: str, branch: str) -> list[dict]:
    """Passing push runs of the CI workflow on `branch`, newest first. Raises on failure."""
    out = subprocess.run(
        ["gh", "api", f"repos/{repo}/actions/workflows/ci.yml/runs"
         f"?branch={branch}&event=push&status=success&per_page=100"],
        capture_output=True, text=True, check=True, timeout=120).stdout
    return list(json.loads(out).get("workflow_runs") or [])


def is_ancestor(sha: str, head: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", sha, head],
                          capture_output=True).returncode == 0


def last_passing(runs: Iterable[dict], head: str,
                 ancestor: Callable[[str, str], bool] = is_ancestor) -> str:
    """Newest run that concluded `success` on a commit strictly before `head`; '' if none."""
    for run in runs:
        sha = str(run.get("head_sha") or "")
        if run.get("conclusion") != "success" or not sha or sha == head:
            continue
        if ancestor(sha, head):
            return sha
    return ""


def resolve(*, ref: str, before: str, head: str, runs: Callable[[], list[dict]],
            ancestor: Callable[[str, str], bool] = is_ancestor) -> dict[str, str]:
    if ref != MAIN_REF:
        return {"base": before, "all": "false", "covers": ""}
    try:
        base = last_passing(runs(), head, ancestor)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        base = ""
    if not base:
        return {"base": "", "all": "true", "covers": ""}
    return {"base": base, "all": "false", "covers": base}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ref", required=True)
    ap.add_argument("--before", default="")
    ap.add_argument("--head", required=True)
    ap.add_argument("--repo", default="")
    args = ap.parse_args(argv)
    result = resolve(ref=args.ref, before=args.before, head=args.head,
                     runs=lambda: gh_runs(args.repo, "main"))
    lines = [f"{k}={v}" for k, v in result.items()]
    print("\n".join(lines))
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

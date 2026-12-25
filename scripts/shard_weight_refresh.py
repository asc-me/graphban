#!/usr/bin/env python3
"""Warn when a pull request adds an unweighted backend test, and file one refresh.

GRPH-2771. `test_every_test_file_has_a_weight` used to fail the suite once main
had more than 25 backend test files with no measured shard weight. That count is
main's, so a pull request that only added a file went red for it. This step names
the pull request's own new unweighted files and, when main is past the limit,
finds or files one maintenance item. It exits 0 either way: a stale table must
not fail CI.

The item is filed with `GRAPHBAN_GATE_KEY`, the credential CI already uses to
attest. The server lets that key only find or file this one kind of item.

Called from a step in the `ci` gate job, after the checkout (`fetch-depth: 0`).
An empty `--base` means a push, not a pull request: there are no "new" files.

GRPH-2908. For a pull request, `--base` is the base recorded on the PR event,
which can predate main's current tip. It names the PR's own new files only.
GRPH-3086. A pushed commit can be behind main's tip too, by the time its run gets
here, so its own tree is not counted as main either. For both kinds of run, main's
count comes from main's tip, fetched here from `--main-remote` /
`--main-branch`. If that tip cannot be read, main is not judged and nothing is
filed: a stale base once refiled a refresh that had already merged.

    GRAPHBAN_URL=... GRAPHBAN_GATE_KEY=... python3 scripts/shard_weight_refresh.py \
        --base "$BASE_SHA" --head "$HEAD_SHA" --main-remote origin --main-branch main
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import subprocess
import time
import urllib.error
import urllib.request

#: Must match `items.SHARD_WEIGHT_TITLE`. The server recognises the call by this
#: title plus the `shard-weight` tag, then stores the canonical row.
TITLE = "Refresh backend shard weights"
TAGS = ["bug", "maintenance", "shard-weight"]


#: Where the fetched main tip is kept. A private ref, deleted before each fetch,
#: so a failed fetch cannot leave an older tip to be read as current.
MAIN_TIP_REF = "refs/shard-weight/main-tip"

#: The summary line when the item the ledger named is finished but not merged.
AWAITING_MERGE = ("{key} is done and waiting to land on main, so no second refresh "
                  "item was filed.")

#: The summary line when main's tip could not be read.
MAIN_NOT_JUDGED = ("Main was not judged: could not read the current tip of main "
                   "({why}). No refresh item was looked up or filed.")


class Unreadable(Exception):
    """The base or head commit could not be read. Not a judgement of the weights."""


def load_sharding():
    """`backend/tests/sharding.py` by path. The runner has no installed app."""
    root = pathlib.Path(__file__).resolve().parents[1]
    path = root / "backend" / "tests" / "sharding.py"
    spec = importlib.util.spec_from_file_location("graphban_tests_sharding", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, text=True)


def _commit_exists(sha: str) -> bool:
    return _git(["cat-file", "-e", f"{sha}^{{commit}}"]).returncode == 0


def _files_at(sha: str) -> list[str]:
    """Direct children `backend/tests/test_*.py`, as `tests/<name>` (what the table uses)."""
    got = _git(["ls-tree", "-r", "--name-only", sha, "--", "backend/tests"])
    if got.returncode != 0:
        raise Unreadable(
            "could not read the base tree, so this run did not judge shard weights")
    out: list[str] = []
    for line in got.stdout.splitlines():
        path = pathlib.PurePosixPath(line.strip())
        if (path.parent.as_posix() == "backend/tests"
                and path.name.startswith("test_") and path.name.endswith(".py")):
            out.append(f"tests/{path.name}")
    return out


def _weights_at(sha: str) -> dict:
    """The committed Postgres table at `sha`. A missing file is an empty table.

    Not `shard_weights_sqlite.json`: the freshness check reads the Postgres table.
    """
    got = _git(["show", f"{sha}:backend/tests/shard_weights.json"])
    if got.returncode != 0:
        return {}
    try:
        data = json.loads(got.stdout)
    except json.JSONDecodeError as exc:
        raise Unreadable(
            "could not read the base tree, so this run did not judge shard weights"
        ) from exc
    return data if isinstance(data, dict) else {}


def fetch_main_tip(remote: str, branch: str) -> tuple[str | None, str | None]:
    """`(sha, None)` for main's current tip, or `(None, why)` if it cannot be read.

    Fetched into `MAIN_TIP_REF`, which is deleted first: a remote-tracking ref
    from the checkout could be older than main and must not stand in for it.
    """
    remote = (remote or "").strip()
    branch = (branch or "").strip()
    if not remote or not branch:
        return None, "no main remote or branch was given"
    _git(["update-ref", "-d", MAIN_TIP_REF])
    got = _git(["fetch", "--no-tags", "--quiet", remote,
                f"+refs/heads/{branch}:{MAIN_TIP_REF}"])
    if got.returncode != 0:
        detail = (got.stderr or "").strip().splitlines()
        tail = f": {detail[-1]}" if detail else ""
        return None, f"git fetch {remote} {branch} failed{tail}"
    sha = _git(["rev-parse", "--verify", "--quiet", f"{MAIN_TIP_REF}^{{commit}}"])
    if sha.returncode != 0 or not sha.stdout.strip():
        return None, f"{remote}/{branch} did not resolve to a commit"
    return sha.stdout.strip(), None


def _main_count(main: str, sharding) -> dict:
    """Main's count and limit verdict, from the tree at `main` alone."""
    files = _files_at(main)
    weights = _weights_at(main)
    v = sharding.pr_weight_verdict(files, files, weights, weights)
    return {"main_unweighted_count": v["main_unweighted_count"],
            "main_over_limit": v["main_over_limit"]}


def judge(base: str, head: str, sharding, *, main: str | None = None,
          main_error: str | None = None):
    """The verdict for this run. Raises `Unreadable` rather than guessing.

    An unreadable base must not be treated as "every file is new", and must not
    file off a count taken from the wrong tree.

    New files are named against `base`; a push has no `base` and names none. Main's
    count is taken from `main`, the current tip of main. With no `main` the verdict
    carries `main_judged: False` and is never over the limit, so nothing is filed
    off a PR's stale base (GRPH-2908) or an older pushed commit (GRPH-3086).
    """
    head = (head or "").strip() or "HEAD"
    base = (base or "").strip()
    if not _commit_exists(head):
        raise Unreadable(
            "could not read the base tree, so this run did not judge shard weights")
    head_files = _files_at(head)
    head_weights = _weights_at(head)
    # A push has no base sha. Compared with itself, no file is "new".
    base = base or head
    if not _commit_exists(base):
        raise Unreadable(
            "could not read the base tree, so this run did not judge shard weights")
    verdict = sharding.pr_weight_verdict(
        _files_at(base), head_files, _weights_at(base), head_weights)
    main = (main or "").strip()
    why = main_error
    if main and not _commit_exists(main):
        why = f"main tip {main} is not a readable commit"
        main = ""
    if not main:
        verdict.update(main_judged=False, main_over_limit=False,
                       main_unweighted_count=None,
                       main_error=why or "main's tip was not read")
        return verdict
    try:
        verdict.update(_main_count(main, sharding))
    except Unreadable:
        verdict.update(main_judged=False, main_over_limit=False,
                       main_unweighted_count=None,
                       main_error=f"could not read the tree at main tip {main}")
        return verdict
    verdict["main_judged"] = True
    return verdict


def outcome(verdict, *, ledger: bool, found, filed, error) -> tuple[str | None, str | None]:
    """`(item_key, file_note)` for a verdict and what the ledger call did.

    `file_note` is set only when a filing was required and did not happen. An
    already-open item, looked up because main is not over the limit, is named
    and is not a filing.
    """
    if not verdict.get("main_over_limit"):
        key = found.get("id") if isinstance(found, dict) else None
        return (str(key) if key else None), None
    if not ledger:
        return None, "GRAPHBAN_URL or GRAPHBAN_GATE_KEY is not set"
    if error:
        return None, str(error)
    if isinstance(filed, dict) and filed.get("id"):
        return str(filed["id"]), None
    return None, "the ledger returned no refresh item"


def publish(text: str, new_files) -> None:
    """Stdout warnings plus `$GITHUB_STEP_SUMMARY` when there is something to say."""
    for name in new_files or []:
        print(f"::warning title=Unweighted test file::{name}")
    if text:
        print(text)
        path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(text)
                if not text.endswith("\n"):
                    fh.write("\n")
    else:
        print("shard weights: nothing to report")


def call_tool(url: str, key: str, name: str, arguments: dict, *,
              timeout: float = 15.0) -> dict:
    """One MCP `tools/call`. Retries 5xx and transport errors. A 4xx is the answer."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": name, "arguments": arguments,
    }}).encode()
    last: Exception | None = None
    for n in range(5):
        try:
            req = urllib.request.Request(
                url.rstrip("/") + "/api/mcp", data=body,
                headers={"Content-Type": "application/json", "X-API-Key": key})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if 500 <= exc.code < 600:
                last = exc
                time.sleep(0.2 * (2 ** n))
                continue
            raise RuntimeError(f"{name}: HTTP {exc.code}") from exc
        except OSError as exc:
            last = exc
            time.sleep(0.2 * (2 ** n))
            continue
        result = payload.get("result") or {}
        if result.get("isError") or "error" in payload:
            detail = ((result.get("structuredContent") or {}).get("error")
                      or payload.get("error"))
            raise RuntimeError(f"{name}: {detail}")
        content = result.get("structuredContent")
        return content if isinstance(content, dict) else {}
    raise RuntimeError(f"{name}: {last}")


def find_open(url: str, key: str) -> dict | None:
    """An open refresh item, if the ledger already has one. Does not file.

    Tags are an OR on the server, so the match is the canonical title and a
    status other than `done`. Pages until the item or the end.
    """
    offset = 0
    while offset < 500:
        page = call_tool(url, key, "search_items", {
            "tags": ["shard-weight"], "query": TITLE, "limit": 25, "offset": offset,
        })
        for row in page.get("results") or []:
            if row.get("title") == TITLE and row.get("status") != "done":
                return row
        if not page.get("has_more"):
            return None
        offset += int(page.get("limit") or 25)
    return None


def _main(argv: list[str] | None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="",
                    help="pull request base sha; empty means a push")
    ap.add_argument("--head", default="",
                    help="head sha; defaults to HEAD")
    ap.add_argument("--main-remote", default="origin",
                    help="remote to fetch main's current tip from")
    ap.add_argument("--main-branch", default="main",
                    help="branch whose tip is main")
    args = ap.parse_args(argv)
    sharding = load_sharding()
    main_sha, main_error = fetch_main_tip(args.main_remote, args.main_branch)
    try:
        verdict = judge(args.base, args.head, sharding,
                        main=main_sha, main_error=main_error)
    except Unreadable as exc:
        print(f"::warning title=Shard weights not judged::{exc}")
        return 0
    if verdict.get("main_judged") is False:
        # Main's count is unknown. Neither file nor look up: an answer off the PR's
        # base or the pushed commit is the stale count this guards against (GRPH-2908).
        why = verdict.get("main_error") or "unknown"
        print(f"::warning title=Main shard weights not judged::{why}")
        text = sharding.weight_summary(verdict)
        note = MAIN_NOT_JUDGED.format(why=why)
        text = f"{text}\n{note}".strip() if text else note
        publish(text, verdict.get("new_unweighted") or [])
        return 0

    url = os.environ.get("GRAPHBAN_URL", "").strip()
    gate = os.environ.get("GRAPHBAN_GATE_KEY", "").strip()
    ledger = bool(url and gate)
    found = None
    filed = None
    error = None
    # File only when main is past the limit. Under it, a search names an item
    # that is already open and does not create one early.
    if verdict.get("main_over_limit"):
        if ledger:
            try:
                filed = call_tool(url, gate, "create_item", {
                    "title": TITLE, "tags": list(TAGS), "status": "next", "kind": "fix",
                })
            except Exception as exc:  # noqa: BLE001 — the summary names the miss
                error = exc
    elif ledger:
        try:
            found = find_open(url, gate)
        except Exception as exc:  # noqa: BLE001
            error = exc
    item_key, file_note = outcome(
        verdict, ledger=ledger, found=found, filed=filed, error=error)
    text = sharding.weight_summary(verdict, item_key=item_key, file_note=file_note)
    if item_key and isinstance(filed, dict) and filed.get("status") == "done":
        text = f"{text}\n{AWAITING_MERGE.format(key=item_key)}"
    if error and not verdict.get("main_over_limit"):
        # A failed lookup is not "no refresh item is open".
        extra = f"Could not look up an open refresh item: {error}."
        text = f"{text}\n{extra}".strip() if text else extra
    # Exit 0 even if a sabotage makes `failed` true. This step must not turn a
    # green suite red; `continue-on-error` on the workflow step is the other half.
    publish(text, verdict.get("new_unweighted") or [])
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except Exception as exc:  # noqa: BLE001 — a crash here must not fail the gate job
        print(f"::warning title=Shard weights not judged::{type(exc).__name__}: {exc}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Does every MCP tool emit the `outputSchema` it declares? (GRPH-495)

**The manifest is a contract read by something that cannot inspect the handler.** An agent
sees `outputSchema` and the tool description and has no other way to learn what comes back.
A declared-but-absent key does not error — `payload.get("graded")` returns `None`, which is
falsy — so a caller doing exactly what the description says gets a plausible wrong answer
forever, and nothing anywhere reads as missing.

That is not hypothetical. GRPH-485 shipped `graded` and `ungraded_reason` into
`answer_grill`'s schema AND into its description ("`graded: false` means the grader could not
be asked"), while the handler builds its dict by hand and returns neither. Green suite, green
CI, 23 calls in the test run, never once emitted. The only test looking at output schemas
(`test_api.py`) asserts that each one has `"type": "object"`.

WHY OBSERVED RATHER THAN STATIC. A static reading of `_call_tool` resolves 32 of 54 tools —
the rest return through service functions that build dicts from ORM rows. A ratchet that
silently skipped 22 tools would be the same defect wearing a badge, so this watches what the
suite actually sends.

WHY THE UNION OVER A RUN, NOT PER CALL. Measured before choosing: `heartbeat` legitimately
omits the whole item block on a call with nothing claimed, and `fleet_status` omits `seats`
for a caller that minted none. A per-call rule would force those to emit nulls, so the rule
is that each declared key must appear in *some* call. Two tools would fail an otherwise
tempting stricter rule, which is why it is not the rule.

FAILS CLOSED, three ways, because a probe that reports nothing must never read as a pass:
  - no probe data at all is a failure, not a skip;
  - a tool the run never exercised, or a declared key no call emitted, is a failure (on a
    full run only: a shard sees a slice of the calls), because an unexercised tool
    is exactly how a new one would sail past this;
  - the aggregate is written by workers and read by the controller, so a worker that died
    without writing takes the count down and trips the coverage check.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import tempfile

#: Set by the controller in `pytest_configure`; xdist workers inherit it through the
#: environment when execnet spawns them, which is how the two halves find each other.
ENV_DIR = "GB_SCHEMA_PROBE_DIR"

_seen: dict[str, set[str]] = {}
_installed = False


def install() -> None:
    """Wrap `_call_tool` so every MCP tool result is recorded. Idempotent."""
    global _installed
    if _installed:
        return
    from app import mcp_server

    original = mcp_server._call_tool

    def recording(db, name, args, key, *a, **kw):
        result = original(db, name, args, key, *a, **kw)
        if isinstance(result, dict):
            # Resolve the alias exactly as `_call_tool` does one line into its own body.
            # Without this the probe files calls under the name the caller used, and a tool
            # exercised only through its old name reads as never exercised — which is what
            # the first run of this ratchet reported about `report_graphban_issue`. A guard
            # that manufactures its own findings gets switched off.
            canonical = mcp_server.TOOL_ALIASES.get(name, name)
            _seen.setdefault(canonical, set()).update(result)
        return result

    mcp_server._call_tool = recording
    _installed = True


def dump() -> None:
    """Write this process's observations. Called from each worker's session finish."""
    directory = os.environ.get(ENV_DIR)
    if not directory:
        return
    path = pathlib.Path(directory) / f"{os.getpid()}.json"
    path.write_text(json.dumps({k: sorted(v) for k, v in _seen.items()}), encoding="utf-8")


def _declared() -> dict[str, set[str]]:
    from app import mcp_server

    return {name: set((schema or {}).get("properties") or {})
            for name, schema in mcp_server._OUTPUT_SCHEMAS.items()}


def report(full_run: bool) -> list[str]:
    """Aggregate every worker's observations and return failure lines (empty = conforms)."""
    directory = os.environ.get(ENV_DIR)
    files = sorted(pathlib.Path(directory).glob("*.json")) if directory else []
    return judge(files, _declared, full_run)


def judge(files, declared, full_run: bool) -> list[str]:
    """The verdict over observation `files` against `declared` (a dict, or a callable giving
    one — called only when there is something to judge, so a selection that recorded nothing
    never imports the app). Shared by `report` (one pytest process) and `merge` (the SQLite
    shards' observations combined in a later CI job, GRPH-1968)."""
    emitted: dict[str, set[str]] = {}
    for f in files:
        try:
            for name, keys in json.loads(f.read_text(encoding="utf-8")).items():
                emitted.setdefault(name, set()).update(keys)
        except (OSError, ValueError) as e:
            return [f"schema probe: could not read {f} ({e}) — treating as a failure, "
                    "because unreadable evidence is not evidence of conformance"]

    if not emitted:
        if not full_run:
            # A SELECTION that happens to call no MCP tool records nothing, and that means
            # nothing. Failing here made `pytest tests/test_prd_sync.py` exit 1 on a green
            # suite — a ratchet that cries on every subset run is one people switch off,
            # which is the failure this ratchet was written to prevent, committed by it.
            return []
        return ["schema probe: recorded nothing at all on a FULL run. Either no MCP tool ran "
                "or the probe failed to install — both are failures here, because a probe "
                "with no data would otherwise report a clean manifest."]

    if callable(declared):
        declared = declared()
    lines: list[str] = []
    for name in sorted(declared):
        if name not in emitted:
            if full_run:
                lines.append(f"  {name}: never exercised, so its schema is unverifiable. Add "
                             "a test that calls it — an unexercised tool is how a wrong "
                             "schema gets in.")
            continue
        # Declared-minus-emitted is a union over the WHOLE suite, so only a full run can
        # judge it. A shard or a selection sees whichever calls its slice makes: `heartbeat`
        # with nothing claimed omits the item block, and a shard that only heartbeats that
        # way read as a broken schema (GRPH-1528: one added shard weight re-balanced the
        # Postgres shards and turned one red). The SQLite shards' merge keeps the full check.
        missing = sorted(declared[name] - emitted[name]) if full_run else []
        if missing:
            lines.append(f"  {name}: declares {', '.join(missing)} — never emitted by any of "
                         f"the {len(emitted[name])} keys seen across this run.")

    if lines:
        head = [f"outputSchema conformance failed ({len(lines)} tool(s)) — the manifest "
                "promises a field the handler does not return:"]
        return head + lines
    return []


def make_dir() -> str:
    return tempfile.mkdtemp(prefix="gb-schema-probe-")


def claim_dir() -> str | None:
    """Make sure `ENV_DIR` names a directory. Returns the path this call made (which the
    caller must remove with `release_dir` when the session ends), or None when the
    environment already supplied one — CI's, or the controller's, inherited by a worker.
    A supplied directory is never ours to remove: the CI shards' merge job reads it."""
    if os.environ.get(ENV_DIR):
        return None
    path = make_dir()
    os.environ[ENV_DIR] = path
    return path


def release_dir(owned: str | None) -> None:
    """Remove a directory `claim_dir` made. A no-op for None (not ours)."""
    if not owned:
        return
    shutil.rmtree(owned, ignore_errors=True)
    if os.environ.get(ENV_DIR) == owned:
        del os.environ[ENV_DIR]


# ---- the SQLite shards, judged together (GRPH-1968) -----------------------------------
#
# The SQLite job was the one unsharded backend run, kept whole so this ratchet saw every
# call. Whole, it outgrew its 15-minute bound under the runners' normal load. It is now
# sharded like Postgres; each shard records what it saw and the MANIFEST it was judged
# against, and a later job merges them with `python3 tests/schema_probe.py merge`. The union
# over shards is the union over one process's workers — the rule was always "some call
# somewhere in the run", and pid-named files were already merged across processes — so the
# full check is the same check. The manifest travels with the observations so the merge job
# needs no install: plain python3, no app import.

#: The manifest's file in the probe directory. Not `*.json`, so `report`'s glob never reads
#: it as observations.
DECLARED_FILE = "declared.manifest"


def dump_declared() -> None:
    """Write the declared manifest beside the observations (controller only)."""
    directory = os.environ.get(ENV_DIR)
    if not directory:
        return
    path = pathlib.Path(directory) / DECLARED_FILE
    path.write_text(json.dumps({k: sorted(v) for k, v in _declared().items()}),
                    encoding="utf-8")


def merge(root: pathlib.Path, shards: int) -> list[str]:
    """Judge the shards' observations under `root` (one subdirectory per shard) as ONE full
    run. Fails closed: a missing shard, a shard without its manifest, or shards that disagree
    on the manifest is a failure, never a smaller union judged as if it were whole."""
    dirs = sorted(d for d in root.iterdir() if d.is_dir()) if root.is_dir() else []
    if len(dirs) != shards:
        return [f"schema probe: expected {shards} shard directories under {root}, found "
                f"{len(dirs)} ({', '.join(d.name for d in dirs) or 'none'}) — a missing "
                "shard's calls would read as tools never exercised, or worse, hide them"]
    manifests = []
    for d in dirs:
        try:
            manifests.append(json.loads((d / DECLARED_FILE).read_text(encoding="utf-8")))
        except (OSError, ValueError) as e:
            return [f"schema probe: shard {d.name} has no readable manifest ({e})"]
    if any(m != manifests[0] for m in manifests[1:]):
        return ["schema probe: the shards were judged against different manifests — they did "
                "not run the same commit, so their union is not one run"]
    files = sorted(f for d in dirs for f in d.glob("*.json"))
    declared = {k: set(v) for k, v in manifests[0].items()}
    return judge(files, declared, full_run=True)


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("merge", help="judge the CI shards' observations as one full run")
    m.add_argument("root", type=pathlib.Path)
    m.add_argument("--shards", type=int, required=True)
    args = ap.parse_args(argv)
    failures = merge(args.root, args.shards)
    for line in failures:
        print(line)
    if failures:
        return 1
    print(f"outputSchema conformance (GRPH-495): {args.shards} shards merged, every declared "
          "tool exercised and every declared key emitted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

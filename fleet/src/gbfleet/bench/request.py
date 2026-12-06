"""A bench request, run by an idle `--line` drain (GRPH-P108 D2 to D4, GRPH-2090).

The box records the request; this module is the drain's half. The unit of work is one task for
one pair (GRPH-2248): the drain plans the pairs the tier map names, asks the box for the next
pending task, skips a pair whose harness this machine cannot run with the reason `gbfleet
doctor` gives, runs that one task through `bench run --task`, and posts its outcome. Every
collaborator is a callable so the policy is testable without a server or a harness.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from typing import Callable

from ..client import ObservationRefused

#: Tiers whose cells are benchmarked (D3: cheap and frontier alike).
TIERS = ("cheap", "frontier")
HEARTBEAT_SECONDS = 60.0
LEASE_SECONDS = 300
#: One task's `bench run` is bounded; a hung child must not hold the line forever.
TASK_TIMEOUT = 20 * 60.0
#: Skip reason for a pair on the request that this drain's tier map does not name.
STALE_REASON = "no longer in this drain's tier map"


def pairs_of(matrix) -> list[tuple[str, str]]:
    """Distinct (harness, model) cells of the tier map, cheap and frontier, in matrix order."""
    out: list[tuple[str, str]] = []
    for row in getattr(matrix, "rows", ()) or ():
        if row.tier in TIERS and row.model and (row.harness, row.model) not in out:
            out.append((row.harness, row.model))
    return out


def _vendor_of(harness: str, matrix) -> str:
    from .. import matrix as matrix_mod

    return matrix_mod.vendor_of(harness, matrix)


def _pair(vendor: str, model: str, state: str, **kw) -> dict:
    return {"vendor": vendor, "model": model, "state": state, **kw}


#: A request's `suite` value for the quick sample; any other value is the full suite.
QUICK = "quick"


def suite_task_ids(client, project_id: str, *, quick: bool = False) -> list[str]:
    """The task ids `bench run --suite all` would plan: template tasks, then repo-suite tasks.

    Quick plans only each suite's fixed quick list: the template's `quick = true` tasks in
    suite.toml, then the repo suite's rows adopted with `quick: true`.
    """
    from . import run as run_mod

    tpl = run_mod.template_suite()
    ids = [t.id for t in (tpl.tasks if tpl else ()) if t.quick or not quick]
    ids += [str(r.get("id") or r.get("task_id"))
            for r in client.get_suite(project_id).get("tasks") or []
            if r.get("quick") is True or not quick]
    return ids


def plan_request(request: dict, *, agent_id: str, client, matrix, task_ids: list[str],
                 available: Callable[[str], str | None], line_id: str = "") -> None:
    """Put every pair the tier map names on the request with its tasks (D4).

    A pair whose harness cannot run here is posted `skipped` with doctor's reason, which skips
    every one of its tasks. A pair that already has tasks on the request is left as it is.
    """
    rid = request["id"]
    known = {(p["vendor"], p["model"]) for p in request.get("pairs") or [] if p.get("tasks")}
    cells = [(h, _vendor_of(h, matrix), m) for h, m in pairs_of(matrix)]
    if not cells:
        client.bench_request_progress(
            rid, agent_id, [], failure="the tier map names no harness and model pair to run",
            line_id=line_id)
        return
    fresh = [_pair(v, m, "pending", tasks=list(task_ids)) for _h, v, m in cells
             if (v, m) not in known]
    if fresh:
        client.bench_request_progress(rid, agent_id, fresh, line_id=line_id)
    for h, v, m in cells:
        reason = available(h)
        if reason and (v, m) not in known:
            client.bench_request_progress(
                rid, agent_id, [_pair(v, m, "skipped", skip_reason=reason, tasks=list(task_ids))],
                line_id=line_id)


def run_next_task(*, agent_id: str, client, matrix, line_id: str = "",
                  available: Callable[[str], str | None],
                  run_task: Callable[..., tuple[str, str, str]],
                  task_ids: Callable[[bool], list[str]],
                  heartbeat: Callable[[str, str, str, str], None] | None = None) -> bool:
    """Claim one task, run it, post its outcome. True when a task was claimed.

    `run_task(harness, model, task_id, heartbeat, quick=...)` returns `(outcome, detail,
    binary_version)`; `quick` is the request's mode, so the task posts into a quick baseline.
    A task whose pair this drain cannot run is not run: the pair is skipped with the reason, and
    every task of it with it. A failing task is an outcome, never a skip.
    """
    got = client.claim_bench_task(agent_id, line_id=line_id, lease_seconds=LEASE_SECONDS)
    req = got.get("request")
    if req is None:
        return False
    if not got.get("claimed") and not (req.get("pairs") or []):
        plan_request(req, agent_id=agent_id, client=client, matrix=matrix,
                     task_ids=task_ids(req.get("suite") == QUICK),
                     available=available, line_id=line_id)
        got = client.claim_bench_task(agent_id, line_id=line_id, lease_seconds=LEASE_SECONDS)
    if not got.get("claimed"):
        return False
    rid = req["id"]
    vendor, model = got["pair"]["vendor"], got["pair"]["model"]
    task_id = got["task"]["task_id"]
    harness = next((h for h, m in pairs_of(matrix) if (_vendor_of(h, matrix), m) == (vendor, model)),
                   None)
    if harness is None:
        _skip(client, rid, agent_id, vendor, model, STALE_REASON, line_id=line_id)
        return True
    reason = available(harness)
    if reason:
        _skip(client, rid, agent_id, vendor, model, reason, line_id=line_id)
        return True

    def beat() -> None:
        if heartbeat:
            heartbeat(rid, vendor, model, task_id)

    try:
        outcome, detail, version = run_task(harness, model, task_id, beat,
                                            quick=req.get("suite") == QUICK)
    except ObservationRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - one task's crash is its outcome, not the drain's end
        outcome, detail, version = "harness_error", f"{type(exc).__name__}: {exc}"[:300], ""
    client.bench_task_outcome(rid, agent_id, vendor, model, task_id, outcome,
                              detail=detail, binary_version=version)
    return True


def _skip(client, rid: str, agent_id: str, vendor: str, model: str, reason: str, *,
          line_id: str = "") -> None:
    client.bench_request_progress(rid, agent_id, [_pair(vendor, model, "skipped", skip_reason=reason)],
                                  line_id=line_id)


def make_task_runner(*, server: str, project: str, api_key: str, repo: str,
                     list_results: Callable[[], list[dict]],
                     popen=subprocess.Popen, sleep=time.sleep,
                     clock=time.monotonic) -> Callable[..., tuple[str, str, str]]:
    """`bench run --task ID` for one pair, as the CLI runs it, heartbeating the task lease.

    The outcome is read off the record the run posted for this model: `bench run` prints
    outcomes, not the record id. Per-task posts accumulate into one record (GRPH-2250), so the
    record id is no signal; the task's own entry is: one that is new or changed since the run
    started. A re-run that posted an identical entry is read from the newest record carrying
    it, when the run exited cleanly.
    """
    from ..cli import API_KEY_ENV

    def run(harness: str, model: str, task_id: str, heartbeat: Callable[[], None], *,
            quick: bool = False):
        def entries() -> list[tuple[dict, dict]]:
            return [(rec, o) for rec in list_results() if rec.get("model") == model
                    for o in rec.get("outcomes") or [] if o.get("task_id") == task_id]

        before = {(rec.get("id"), repr(sorted(o.items()))) for rec, o in entries()}
        adapter = f"{harness}:{model}" if model else harness
        argv = [sys.executable, "-c", "import sys; from gbfleet.cli import main; sys.exit(main())",
                "bench", "run", "--suite", "all", "--task", task_id, "--adapter", adapter,
                "--server", server, "--project", project, "--repo", repo]
        if quick:
            # Plans the quick list (planned = its size) and posts quick=true (GRPH-P113).
            argv.append("--quick")
        env = {**os.environ, API_KEY_ENV: api_key}
        # A file, not a pipe: nobody reads the pipe while this loop polls and heartbeats.
        sink = tempfile.TemporaryFile(mode="w+")
        proc = popen(argv, env=env, stdout=sink, stderr=subprocess.STDOUT, text=True)
        started, beat = clock(), clock()
        while proc.poll() is None:
            if clock() - started > TASK_TIMEOUT:
                proc.kill()
                sink.close()
                return "harness_error", f"bench run exceeded {TASK_TIMEOUT / 60:g} min", ""
            if clock() - beat >= HEARTBEAT_SECONDS:
                heartbeat()
                beat = clock()
            sleep(1.0)
        sink.seek(0)
        out = sink.read()
        sink.close()
        after = entries()
        fresh = [(rec, o) for rec, o in after if (rec.get("id"), repr(sorted(o.items()))) not in before]
        hit = fresh[0] if fresh else (after[0] if after and proc.returncode == 0 else None)
        if hit is not None:
            rec, o = hit
            return str(o.get("outcome") or "harness_error"), "", str(rec.get("binary_version") or "")
        tail = out.strip().splitlines()[-1:] or [""]
        return "harness_error", f"bench run exited {proc.returncode}: {tail[0]}"[:300], ""

    return run

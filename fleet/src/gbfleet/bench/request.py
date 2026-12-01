"""A bench request, run by an idle `--line` drain (GRPH-P108 D2 to D4, GRPH-2090).

The box records the request; this module is the drain's half. It claims the queued request,
works out the (harness, model) pairs the tier map names, skips a pair whose harness this
machine cannot run with the reason `gbfleet doctor` gives, runs `bench run --suite all` once per
remaining pair through the existing runner, and records each pair on the request. Every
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
#: A pair's `bench run` is bounded; a hung child must not hold the line forever.
PAIR_TIMEOUT = 4 * 3600.0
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


def run_request(request: dict, *, agent_id: str, client, matrix,
                available: Callable[[str], str | None],
                run_pair: Callable[[str, str], tuple[str | None, str]],
                heartbeat: Callable[[], None] | None = None) -> str:
    """Work one claimed request to its end. Returns `done`, `failed` or `lost`.

    `available(harness)` is None when the harness can run here, else doctor's reason.
    `run_pair(harness, model)` returns `(baseline_id, failure)`; one of them is empty.
    A pair already settled on a re-claimed request is kept, and only the rest run (D2).
    """
    rid = request["id"]
    settled = {(p["vendor"], p["model"]) for p in request.get("pairs") or []
               if p.get("state") in ("done", "failed", "skipped")}
    cells = [(h, _vendor_of(h, matrix), m) for h, m in pairs_of(matrix)]
    todo = [(h, v, m) for h, v, m in cells if (v, m) not in settled]
    # A pair already on a re-claimed request that this drain's tier map no longer names (a
    # tier-map edit, or another machine's map) is settled as skipped: the box marks the request
    # `done` only once every pair on it is settled, so leaving it would hold the request open.
    mine = {(v, m) for _h, v, m in cells}
    stale = []
    for p in request.get("pairs") or []:
        key = (p.get("vendor"), p.get("model"))
        if key not in settled and key not in mine and key not in {(s["vendor"], s["model"]) for s in stale}:
            stale.append(_pair(key[0], key[1], "skipped", skip_reason=STALE_REASON))
    if stale:
        client.bench_request_progress(rid, agent_id, stale)
    if not cells:
        client.bench_request_progress(
            rid, agent_id, [], failure="the tier map names no harness and model pair to run")
        return "failed"
    # Every pair is on the request up front, so the page shows what is coming (D4).
    fresh = [_pair(v, m, "pending") for _h, v, m in todo]
    if fresh:
        client.bench_request_progress(rid, agent_id, fresh)
    ran = 0
    for harness, vendor, model in todo:
        reason = available(harness)
        if reason:
            client.bench_request_progress(
                rid, agent_id, [_pair(vendor, model, "skipped", skip_reason=reason)])
            continue
        ran += 1
        client.bench_request_progress(rid, agent_id, [_pair(vendor, model, "running")])
        try:
            baseline, failure = run_pair(harness, model)
        except ObservationRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - one pair's crash must not stop the others
            baseline, failure = None, f"{type(exc).__name__}: {exc}"[:300]
        if baseline:
            pair = _pair(vendor, model, "done", baseline_id=baseline)
        else:
            pair = _pair(vendor, model, "failed", failure=failure or "bench run posted no baseline")
        client.bench_request_progress(rid, agent_id, [pair])
        if heartbeat:
            heartbeat()
    return "done"


def make_pair_runner(*, server: str, project: str, api_key: str, repo: str,
                     list_results: Callable[[], list[dict]],
                     heartbeat: Callable[[], None],
                     popen=subprocess.Popen, sleep=time.sleep,
                     clock=time.monotonic) -> Callable[[str, str], tuple[str | None, str]]:
    """`bench run --suite all` for one pair, as the CLI runs it, heartbeating the lease.

    The baseline id is the record that appeared on the box during the run for this
    vendor and model: `bench run` prints outcomes, not the record id.
    """
    from ..cli import API_KEY_ENV

    def run(harness: str, model: str) -> tuple[str | None, str]:
        known = {r.get("id") for r in list_results()}
        adapter = f"{harness}:{model}" if model else harness
        argv = [sys.executable, "-c", "import sys; from gbfleet.cli import main; sys.exit(main())",
                "bench", "run", "--suite", "all", "--adapter", adapter, "--server", server,
                "--project", project, "--repo", repo]
        env = {**os.environ, API_KEY_ENV: api_key}
        # A file, not a pipe: nobody reads the pipe while this loop polls and heartbeats.
        sink = tempfile.TemporaryFile(mode="w+")
        proc = popen(argv, env=env, stdout=sink, stderr=subprocess.STDOUT, text=True)
        started, beat = clock(), clock()
        while proc.poll() is None:
            if clock() - started > PAIR_TIMEOUT:
                proc.kill()
                sink.close()
                return None, f"bench run exceeded {PAIR_TIMEOUT / 3600:g}h"
            if clock() - beat >= HEARTBEAT_SECONDS:
                heartbeat()
                beat = clock()
            sleep(1.0)
        sink.seek(0)
        out = sink.read()
        sink.close()
        new = [r for r in list_results() if r.get("id") not in known
               and r.get("model") == model]
        if new:
            return new[0].get("id"), ""
        tail = out.strip().splitlines()[-1:] or [""]
        return None, f"bench run exited {proc.returncode}: {tail[0]}"[:300]

    return run

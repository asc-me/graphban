"""A bench request, run by an idle `--line` drain (GRPH-P108 D2 to D4, GRPH-2090).

The box records the request; this module is the drain's half. The unit of work is one task for
one pair (GRPH-2248): the drain plans the pairs the tier map names, asks the box for the next
pending task, skips a pair whose harness this machine cannot run with the reason `gbfleet
doctor` gives, runs that one task through `bench run --task`, and posts its outcome. Every
collaborator is a callable so the policy is testable without a server or a harness.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
from typing import Callable

from .. import observe
from ..client import NotPermitted, ObservationRefused

#: Tiers whose cells are benchmarked (D3: cheap and frontier alike; GRPH-P118: S too).
TIERS = ("cheap", "frontier", "s")
HEARTBEAT_SECONDS = 60.0
LEASE_SECONDS = 300
#: One task's `bench run` is bounded; a hung child must not hold the line forever.
TASK_TIMEOUT = 20 * 60.0
#: Skip reason for a pair on the request that this drain's tier map does not name.
STALE_REASON = "no longer in this drain's tier map"


def pairs_of(matrix) -> list[tuple[str, str]]:
    """Distinct (harness, model) cells of the tier map, cheap, frontier and S, in matrix order."""
    out: list[tuple[str, str]] = []
    for row in getattr(matrix, "rows", ()) or ():
        if row.tier in TIERS and row.model and (row.harness, row.model) not in out:
            out.append((row.harness, row.model))
    return out


def _vendor_of(harness: str, matrix, model: str) -> str:
    from .. import matrix as matrix_mod

    return matrix_mod.vendor_of(harness, matrix, model)


def no_tuning(harness: str):
    """The drain's tuning for a harness when it has none: every knob empty (GRPH-2265).

    `until` passes gbagent no `--turns`/`--window` when it delegates, so a line drain knows no
    tuning for it; a pair that needs some is skipped at plan time, not run into an exit 2.
    """
    from ..adapters import Tuning

    return Tuning()


def tuning_refusal(harness: str, tuning) -> str | None:
    """Why `harness` cannot run with `tuning` (the adapter's own MissingTuning text), else None."""
    from ..adapters import AdapterError, checked_tuning

    try:
        checked_tuning(harness, tuning)
    except AdapterError as exc:
        return str(exc)
    return None


def model_refusal(harness: str, model: str) -> str | None:
    """Why the harness's adapter will not run `model`: the listing `bench run` refuses on.

    The same `check_model` `resolve` calls for its "does not list a model named" exit 2, so the
    plan cannot skip a pair `bench run` would run, nor run one it would refuse (GRPH-2278). An
    adapter that cannot list its models refuses nothing here.
    """
    from ..adapters import model_refusal as refusal

    return refusal(harness, model)


def _why_not(harness: str, model: str, available: Callable[[str], str | None], tuning_for,
             models=model_refusal) -> str | None:
    """Doctor's reason this harness cannot run here, the tuning it is missing, or the model
    its adapter does not offer."""
    return (available(harness) or tuning_refusal(harness, tuning_for(harness))
            or models(harness, model))


def box_unavailable(client, project_id: str) -> dict[tuple[str, str], str]:
    """`{(harness, model): reason}` for each tier-map cell the box knows its harness no longer offers.

    Read from the box's tier map (GRPH-2280). Unknown or empty listings are never in it, and a
    read that fails is `{}`: the spawn-time check still refuses. The reason names the row and
    what the harness does offer. No replacement is chosen: a different model is a different
    measurement (GRPH-2281).
    """
    reader = getattr(client, "get_tier_map", None)
    if reader is None:
        return {}
    if not project_id:
        observe.emit("tier_map_unread", detail="no project id to read the tier map for")
        return {}
    try:
        got = reader(project_id)
    except (ObservationRefused, NotPermitted) as exc:
        # Not silent: a read that fails turns this check off, and whoever reads the log
        # should see that the box's availability was not consulted.
        observe.emit("tier_map_unread", project_id=project_id, detail=str(exc)[:300])
        return {}
    out: dict[tuple[str, str], str] = {}
    cells = got.get("cells") if isinstance(got, dict) else None
    for cell in cells if isinstance(cells, list) else []:
        if not isinstance(cell, dict):
            continue
        avail = cell.get("availability") or {}
        model = str(cell.get("effective_model") or "")
        if avail.get("status") != "unavailable" or not model:
            continue
        offered = ", ".join(str(m) for m in avail.get("offered") or []) or "none"
        out[(str(cell.get("harness") or ""), model)] = (
            f"{cell.get('harness')}/{cell.get('tier')} names {model!r}, which the harness no "
            f"longer offers on {avail.get('machine') or 'this machine'} (asked "
            f"{avail.get('asked_at') or 'unknown'}); it offers: {offered}")
    return out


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


def default_listing(harness: str):
    from ..adapters import model_listing

    return model_listing(harness)


def report_inventory(client, matrix, *, listing_for=default_listing,
                     machine: str | None = None, now=time.time) -> None:
    """Post each tier-map harness's own fresh model listing to the box, before planning (GRPH-2279).

    A harness that cannot be asked is posted with no models (unknown), never an empty list. A
    post that does not land is carried past: the plan uses the listing just taken, not the box's,
    and the spawn-time check still refuses a missing model.
    """
    from datetime import datetime, timezone

    host = machine or socket.gethostname()
    asked = datetime.fromtimestamp(now(), timezone.utc).isoformat()
    for harness in dict.fromkeys(h for h, _m in pairs_of(matrix)):
        got = listing_for(harness)
        if got is None:
            continue
        version, models = got
        try:
            client.post_model_inventory(
                project_id=client.project_id, machine=host, harness=harness,
                binary_version=version or "",
                models=None if models is None else sorted(models), asked_at=asked)
        except (ObservationRefused, NotPermitted):
            continue


def plan_request(request: dict, *, agent_id: str, client, matrix, task_ids: list[str],
                 available: Callable[[str], str | None], line_id: str = "",
                 tuning_for=no_tuning, models=model_refusal, listing_for=None) -> None:
    """Put every pair the tier map names on the request with its tasks (D4).

    A pair whose harness cannot run here is posted `skipped` with doctor's reason, which skips
    every one of its tasks; so is one whose adapter refuses the tuning `tuning_for` gives it
    (GRPH-2265: gbagent without --turns/--window), and one whose adapter lists its models and
    not this one (GRPH-2278), or that the box's tier map shows unavailable, with what the harness
    does offer (GRPH-2281). A pair that already has tasks on the request is left as it is.
    """
    rid = request["id"]
    if listing_for is not None:
        report_inventory(client, matrix, listing_for=listing_for)
    known = {(p["vendor"], p["model"]) for p in request.get("pairs") or [] if p.get("tasks")}
    cells = [(h, _vendor_of(h, matrix, m), m) for h, m in pairs_of(matrix)]
    if not cells:
        client.bench_request_progress(
            rid, agent_id, [], failure="the tier map names no harness and model pair to run",
            line_id=line_id)
        return
    gone = box_unavailable(client, request.get("project_id") or getattr(client, "project_id", "") or "")
    fresh = [_pair(v, m, "pending", tasks=list(task_ids)) for h, v, m in cells
             if (v, m) not in known and (h, m) not in gone]
    if fresh:
        client.bench_request_progress(rid, agent_id, fresh, line_id=line_id)
    for h, v, m in cells:
        reason = gone.get((h, m)) or _why_not(h, m, available, tuning_for, models)
        if reason and (v, m) not in known:
            client.bench_request_progress(
                rid, agent_id, [_pair(v, m, "skipped", skip_reason=reason, tasks=list(task_ids))],
                line_id=line_id)


def run_next_task(*, agent_id: str, client, matrix, line_id: str = "",
                  available: Callable[[str], str | None],
                  run_task: Callable[..., tuple],
                  task_ids: Callable[[bool], list[str]],
                  heartbeat: Callable[[str, str, str, str], None] | None = None,
                  tuning_for=no_tuning, models=model_refusal, listing_for=None) -> bool:
    """Claim one task, run it, post its outcome. True when a task was claimed.

    `run_task(harness, model, task_id, heartbeat, quick=...)` returns `(outcome, detail,
    binary_version, baseline_id)`; `quick` is the request's mode, so the task posts into a quick
    baseline. `baseline_id` is the record the task's entry was read from, "" when the run posted
    nothing; it goes on the outcome so the pair names its baseline (GRPH-2269).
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
                     available=available, line_id=line_id, tuning_for=tuning_for,
                     models=models, listing_for=listing_for)
        got = client.claim_bench_task(agent_id, line_id=line_id, lease_seconds=LEASE_SECONDS)
    if not got.get("claimed"):
        return False
    rid = req["id"]
    vendor, model = got["pair"]["vendor"], got["pair"]["model"]
    task_id = got["task"]["task_id"]
    harness = next((h for h, m in pairs_of(matrix) if (_vendor_of(h, matrix, m), m) == (vendor, model)),
                   None)
    if harness is None:
        _skip(client, rid, agent_id, vendor, model, STALE_REASON, line_id=line_id)
        return True
    reason = _why_not(harness, model, available, tuning_for, models)
    if reason:
        _skip(client, rid, agent_id, vendor, model, reason, line_id=line_id)
        return True

    def beat() -> None:
        if heartbeat:
            heartbeat(rid, vendor, model, task_id)

    try:
        outcome, detail, version, *rest = run_task(harness, model, task_id, beat,
                                                   quick=req.get("suite") == QUICK)
        baseline_id = str(rest[0] or "") if rest else ""
    except ObservationRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - one task's crash is its outcome, not the drain's end
        outcome, detail, version = "harness_error", f"{type(exc).__name__}: {exc}"[:300], ""
        baseline_id = ""
    # Named only when the run posted a record, so a pair keeps the one it has otherwise.
    extra = {"baseline_id": baseline_id} if baseline_id else {}
    client.bench_task_outcome(rid, agent_id, vendor, model, task_id, outcome,
                              detail=detail, binary_version=version, **extra)
    return True


def _skip(client, rid: str, agent_id: str, vendor: str, model: str, reason: str, *,
          line_id: str = "") -> None:
    client.bench_request_progress(rid, agent_id, [_pair(vendor, model, "skipped", skip_reason=reason)],
                                  line_id=line_id)


def result_detail(stdout: str, task_id: str, outcome: str) -> str:
    """The detail `bench run` printed for this task's result, "" when it printed none.

    The posted record carries outcomes without their detail, so the reason a task ended
    `never_registered` (the start error `bench/run.py` keeps) is read off the run's own
    `task: outcome (detail)` line, the one place it is said (GRPH-2277).
    """
    head = f"{task_id}: {outcome} ("
    for line in stdout.splitlines():
        line = line.strip()
        if line.startswith(head):
            # A multi-line reason prints past this line; its first line is kept.
            return line[len(head):].removesuffix(")")[:300]
    return ""


def make_task_runner(*, server: str, project: str, api_key: str, repo: str,
                     list_results: Callable[[], list[dict]],
                     popen=subprocess.Popen, sleep=time.sleep,
                     clock=time.monotonic,
                     tuning_for=no_tuning) -> Callable[..., tuple[str, str, str, str]]:
    """`bench run --task ID` for one pair, as the CLI runs it, heartbeating the task lease.

    The outcome is read off the record the run posted for this model: `bench run` prints
    outcomes, not the record id. Per-task posts accumulate into one record (GRPH-2250), so the
    record id is no signal; the task's own entry is: one that is new or changed since the run
    started. A re-run that posted an identical entry is read from the newest record carrying
    it, when the run exited cleanly. The run returns that record's id with the outcome, so the
    pair names the baseline it posted into (GRPH-2269).

    The harness's tuning (`tuning_for`, the same source the plan checked) goes on as `--turns`
    and `--window`. A run that posts nothing is recorded with the error it wrote on stderr:
    stdout is block-buffered to a file and stderr is not, so a merged tail is the plan's last
    line, not the refusal (GRPH-2265).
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
        tuning = tuning_for(harness)
        for flag, value in (("--turns", tuning.turns), ("--window", tuning.window)):
            if value:
                argv += [flag, str(value)]
        if quick:
            # Plans the quick list (planned = its size) and posts quick=true (GRPH-P113).
            argv.append("--quick")
        env = {**os.environ, API_KEY_ENV: api_key}
        # A file, not a pipe: nobody reads the pipe while this loop polls and heartbeats.
        sink = tempfile.TemporaryFile(mode="w+")
        errs = tempfile.TemporaryFile(mode="w+")
        proc = popen(argv, env=env, stdout=sink, stderr=errs, text=True)
        started, beat = clock(), clock()
        while proc.poll() is None:
            if clock() - started > TASK_TIMEOUT:
                proc.kill()
                sink.close()
                errs.close()
                return "harness_error", f"bench run exceeded {TASK_TIMEOUT / 60:g} min", "", ""
            if clock() - beat >= HEARTBEAT_SECONDS:
                heartbeat()
                beat = clock()
            sleep(1.0)
        sink.seek(0)
        out = sink.read()
        sink.close()
        errs.seek(0)
        err = errs.read()
        errs.close()
        after = entries()
        fresh = [(rec, o) for rec, o in after if (rec.get("id"), repr(sorted(o.items()))) not in before]
        hit = fresh[0] if fresh else (after[0] if after and proc.returncode == 0 else None)
        if hit is not None:
            rec, o = hit
            outcome = str(o.get("outcome") or "harness_error")
            return (outcome, result_detail(out, task_id, outcome),
                    str(rec.get("binary_version") or ""), str(rec.get("id") or ""))
        # The error the run wrote, else (a run that said nothing on stderr) stdout's last line.
        tail = err.strip().splitlines()[-1:] or out.strip().splitlines()[-1:] or [""]
        return "harness_error", f"bench run exited {proc.returncode}: {tail[0]}"[:300], "", ""

    return run

"""Baseline bench runs and their results (GRPH-P98 §4 and §6, GRPH-1856).

Two writes an agent key makes:

* `open_run` creates a scratch project for the run and mints one bound seat per task on it. It
  never creates an item or an agent on the source project (P98 D10).
* `post_result` stores one baseline record keyed by vendor, model, binary_version, suite id
  and suite version. It never writes `AttemptTelemetry` and is never read into a natural or
  probe rate: a baseline is shown beside the grid's cells under its own label (P98 D11).
"""
# area: fleet
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import AppError
from app.services.harness import CAPABILITY_LEAVES, FAMILIES, AttemptRefused

#: P98 §5. `never_registered` and `harness_error` are plumbing: counted, never scored.
#: `vendor_refused` is the same for the score (the model was never measured) and a
#: different outcome, so a 403 is not stored as a harness failure (GRPH-2629).
OUTCOMES = ("never_registered", "no_branch", "check_red", "check_green", "timed_out",
            "harness_error", "bounce", "sign_off", "vendor_refused")
PLUMBING = ("never_registered", "harness_error", "vendor_refused")
#: Live limit for `open_run` and `adopt_tasks`. The request block below used to rebind
#: this name to 500, so a change here never took effect; that limit is now
#: `MAX_REQUEST_TASKS`. 500 is the value those two functions have actually enforced.
MAX_TASKS = 500
#: The column widths in `bench_runs` / `bench_baselines`: a longer value is refused by name
#: rather than reaching Postgres as a truncation error.
FIELD_MAX = {"vendor": 32, "model": 64, "binary_version": 32, "suite_id": 64,
             "suite_version": 32, "adapter": 32, "gbfleet_version": 32}


def _text(body: dict, field: str, *, required: bool = True) -> str:
    value = body.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise AttemptRefused(f"{field} is required", status=422)
        return ""
    if not isinstance(value, str):
        raise AttemptRefused(f"{field} must be a string", status=422)
    value = value.strip()
    limit = FIELD_MAX.get(field)
    if limit is not None and len(value) > limit:
        raise AttemptRefused(f"{field} must be at most {limit} characters", status=422)
    return value


def _identity(body: dict) -> dict:
    """The fields every bench write names. A missing one is refused by name."""
    from app.services.fleet import canonical_vendor

    out = {f: _text(body, f) for f in ("vendor", "model", "suite_id", "suite_version")}
    # The same fold natural cells use (`claude` is `anthropic`), so a baseline posted by an
    # adapter name lands on the company's cell.
    out["vendor"] = canonical_vendor(out["vendor"])
    out["binary_version"] = _text(body, "binary_version", required=False)
    return out


def open_run(db: Session, *, project_id: str, user_id: str, body: dict, asking_key=None) -> dict:
    """Create the scratch project and one bound seat per task. Source project untouched."""
    from app.models import Agent, BenchRun, Project
    from app.services import delegation as delegation_svc
    from app.services import fleet as fleet_svc
    from app.services import items as items_svc
    from app.services import keys as keys_svc
    from app.services import projects as projects_svc

    owner = (None, None, None)
    if asking_key is not None:
        # The run is bounded by the key that asked, not by the person who owns it.
        # `can_write` on the person lets a key pinned to A open a run on B whenever
        # that person can write both. `key_writable_ids` is the key's own reach.
        if asking_key.origin == "bench":
            raise AttemptRefused("a bench run's key cannot open another bench run", status=403)
        if "write" not in (asking_key.scopes or []):
            raise AttemptRefused("opening a bench run needs the write scope", status=403)
        from app.security import authz
        if project_id not in authz.key_writable_ids(db, asking_key):
            raise AttemptRefused("project not found", status=404)
        try:
            owner = fleet_svc._fleet_mint_owner(asking_key)
        except ValueError as e:
            raise AttemptRefused(str(e), status=403)
    ident = _identity(body)
    tasks = body.get("tasks")
    if not isinstance(tasks, list) or not (1 <= len(tasks) <= MAX_TASKS):
        raise AttemptRefused(f"tasks must be a list of 1 to {MAX_TASKS}", status=422)
    seen: set[str] = set()
    for t in tasks:
        tid = t.get("id") if isinstance(t, dict) else None
        if not isinstance(tid, str) or not tid.strip():
            raise AttemptRefused("every task needs an id", status=422)
        if tid in seen:
            raise AttemptRefused(f"task id {tid!r} appears twice", status=422)
        seen.add(tid)
        if t.get("kind") == "review":
            # A review row with a branch and no linked PR is withheld from `claim_review`
            # (`pr_unlinked`) and refused `pr_missing` at sign_off, so a review seat without
            # one could never be claimed. The run names the PR; the server does not invent one.
            if not isinstance(t.get("ref"), str) or not t["ref"].strip():
                raise AttemptRefused(f"review task {tid} needs a ref", status=422)
            if not isinstance(t.get("pr"), str) or not items_svc.is_pr_url(t["pr"]):
                raise AttemptRefused(
                    f"review task {tid} needs a pr: the pull request url its ref is on. "
                    "claim_review withholds a branch with no linked PR (pr_unlinked)",
                    status=422)
    if db.get(Project, project_id) is None:
        raise AttemptRefused("project not found", status=404)

    scratch = projects_svc.create_project(
        db, name=f"bench {ident['vendor']}:{ident['model']} {ident['suite_id']}",
        owner_user_id=user_id,
        description=f"scratch project for a baseline run of {ident['vendor']}:{ident['model']}")
    stored_id, number = keys_svc.mint(db, scratch.id, "agent")
    now = datetime.now(timezone.utc)
    agent = Agent(
        id=stored_id, number=number, project_id=scratch.id,
        label=f"bench:{ident['vendor']}:{ident['model']}",
        capabilities={"vendor": ident["vendor"], "model": ident["model"],
                      "binary_version": ident["binary_version"]},
        active_role="planner", role_assigned_at=now, role_acked_at=now,
        state="idle", registered_at=now, last_seen_at=now,
    )
    db.add(agent)
    db.flush()
    seats = []
    for t in tasks:
        is_review = t.get("kind") == "review"
        item = items_svc.create_item(
            db, title=str(t.get("title") or t["id"]), description=str(t.get("description") or ""),
            tags=["bench"], touchpoints=list(t.get("touchpoints") or []),
            project_id=scratch.id, status="review" if is_review else "next",
            kind="chore", commit=False)
        if is_review:
            # A review task is work someone else built: attributed to the run's planner agent,
            # branch = the task's ref, so `claim_review` hands it to the reviewer child.
            item.built_by = agent.id
            fleet_svc.record_item_author_keys(db, item)
            item.branch = t["ref"].strip()
            item.github_url = t["pr"].strip()
        db.flush()
        if is_review:
            _seat, code = fleet_svc.issue_enrolment(
                db, project_id=scratch.id, role="worker", minted_by=agent.id, review_only=True)
            seats.append({"task_id": t["id"], "item_id": item.id, "kind": "review",
                          "enrolment_code": code, "_seat_id": _seat.id})
            continue
        row, _withdrew, _code = delegation_svc.delegate(
            db, agent=agent, item=item, lane="backend", tier="cheap",
            note=f"bench {ident['suite_id']} {t['id']}", lease_seconds=600, seat=False)
        _seat, code = fleet_svc.issue_enrolment(
            db, project_id=scratch.id, role="worker", minted_by=agent.id,
            item_id=item.id, delegation_id=row.id, bound_only=True)
        seats.append({"task_id": t["id"], "item_id": item.id, "delegation_id": row.id,
                      "kind": "build", "enrolment_code": code, "_seat_id": _seat.id})
    run = BenchRun(
        id=f"bnr_{uuid.uuid4().hex[:12]}", source_project_id=project_id, project_id=scratch.id,
        tasks=[{"task_id": s["task_id"], "item_id": s["item_id"], "kind": s["kind"],
                "delegation_id": s.get("delegation_id"),
                "seat_id": s["_seat_id"]} for s in seats], **ident)
    db.add(run)
    db.flush()
    # The scratch project's own credential (GRPH-1869): a project-scoped key reaches only its
    # project, so the caller's source-project key cannot register children here. Plaintext is
    # returned once; it is revoked when the run's result is posted and expires in a day anyway.
    from app.security import apikey as apikey_svc
    # A run key's usual scopes are read and write, cut to what the asking key holds.
    # A write-only key must not mint one that can also read.
    scopes = ["read", "write"]
    if asking_key is not None:
        held = set(asking_key.scopes or [])
        scopes = [s for s in scopes if s in held]
    _row, api_key = apikey_svc.generate_api_key(
        db, user_id, f"bench run {run.id}", scopes=scopes, project_id=scratch.id,
        expires_in_days=1, origin="bench", commit=False,
        owner_kind=owner[0] or "person", owner_id=owner[1] or user_id, session_id=owner[2])
    if asking_key is not None:
        _row.minted_by_key_id = asking_key.id
        ends = asking_key.expires_at
        if ends is not None:
            ends = ends if ends.tzinfo else ends.replace(tzinfo=timezone.utc)
            _row.expires_at = min(_row.expires_at, ends)
    return {"id": run.id, "project_id": scratch.id, "source_project_id": project_id,
            **ident, "seats": [{k: v for k, v in s.items() if k != "_seat_id"} for s in seats],
            "api_key": api_key}


def issue_task_seat(db: Session, *, project_id: str, body: dict) -> dict:
    """Mint a fresh seat for one task of an open run (GRPH-1888).

    The seats `open_run` mints expire after `ENROLMENT_TTL_MINUTES`, and tasks run one at a
    time, so a long run's later tasks would find their seat gone. The CLI asks for each
    task's seat as the task starts. The new seat replaces the task's recorded seat, so
    `review_restriction` follows the seat the child actually registers on.
    """
    from app.models import Agent, BenchRun
    from app.services import fleet as fleet_svc

    run_id = _text(body, "run_id")
    task_id = _text(body, "task_id")
    run = db.get(BenchRun, run_id)
    if run is None or run.source_project_id != project_id:
        raise AttemptRefused("bench run not found", status=404)
    tasks = [dict(t) for t in (run.tasks or [])]
    row = next((t for t in tasks if t.get("task_id") == task_id), None)
    if row is None:
        raise AttemptRefused(f"task {task_id!r} is not in run {run_id}", status=404)
    minter = db.scalar(select(Agent).where(Agent.project_id == run.project_id,
                                           Agent.active_role == "planner"))
    minted_by = minter.id if minter else None
    if row.get("kind") == "review":
        seat, code = fleet_svc.issue_enrolment(
            db, project_id=run.project_id, role="worker", minted_by=minted_by, review_only=True)
    else:
        seat, code = fleet_svc.issue_enrolment(
            db, project_id=run.project_id, role="worker", minted_by=minted_by,
            item_id=row["item_id"], delegation_id=row.get("delegation_id"), bound_only=True)
    row["seat_id"] = seat.id
    run.tasks = tasks  # reassigned: an in-place edit of a JSON column is not tracked
    db.flush()
    return {"run_id": run.id, "task_id": task_id, "item_id": row["item_id"],
            "kind": row["kind"], "delegation_id": row.get("delegation_id"),
            "enrolment_code": code}


def review_restriction(db: Session, agent_id: str | None) -> set[str] | None:
    """What `claim_review` may hand this agent on a bench scratch project (GRPH-1883).

    None: the agent is not on a bench run's seat, so nothing changes. Otherwise the set of
    item ids it may review: its own review item for a review seat, and nothing for a build
    seat. Without this a build child that polls first takes the run's review items, its own
    build never happens, and the model is charged `no_branch` for a build it never attempted.
    """
    from app.models import Agent, BenchRun

    if not agent_id:
        return None
    agent = db.get(Agent, agent_id)
    if agent is None or not agent.enrolment_id:
        return None
    run = db.scalar(select(BenchRun).where(BenchRun.project_id == agent.project_id))
    if run is None:
        return None
    for t in run.tasks or []:
        if t.get("seat_id") == agent.enrolment_id:
            return {t["item_id"]} if t.get("kind") == "review" else set()
    return None


LEAF_VERDICTS = ("pass", "fail", "excluded")


def _is_green(o: dict) -> bool:
    """A build outcome is green on `check_green`; a review outcome when its verdict matched
    `expect` (bounce for a defect, sign_off for clean work)."""
    if o.get("kind") == "review":
        return o.get("expect") in EXPECTS and o["outcome"] == o["expect"]
    return o["outcome"] == "check_green"


#: The rollup cell of a task that claims no capability.
UNCATEGORISED = "uncategorised"


def _rollups(outcomes: list[dict]) -> dict:
    """Per capability: `n` scored tasks, `runs` scored runs, `green` passing runs, `mixed` tasks
    whose scored runs disagree, and the plumbing runs `excluded`. Server-computed.

    A task may carry several runs (`--repeats`), each its own entry. The sample floor counts
    `n` tasks, not runs; a task with no scored run is not in `n`. A rollup stored before
    repeats has no `runs` and reads as one run per task.

    A run that posted per-leaf `leaves` is scored on each leaf's own verdict (GRPH-1877); a
    leaf it claims but has no verdict for, or whose verdict is `excluded`, leaves that leaf's
    n with the reason. A run that posted none (an older client) is scored on its check.

    A leaf the run posted a verdict for is scored in that leaf's cell whether or not the task
    claims it: G1 (honest handover) is measured on build tasks that do not name it (GRPH-3702).
    A task that claims nothing is `uncategorised`, which is no leaf and is scored on its check.
    """
    out: dict[str, dict] = {}
    seen: dict[str, dict[str, list[bool]]] = {}
    planned: list[dict] = []
    planner_tasks: set[str] = set()
    planner_excluded = 0
    for o in outcomes:
        if o.get("kind") == "planner":
            if o["outcome"] in PLUMBING:
                planner_excluded += 1
            else:
                # No plan (no branch, timed out, unreadable) still counts against the model:
                # all four numbers are 0, as for a build task that is not green.
                planned.append(o.get("planner") or dict.fromkeys(PLANNER_KEYS, 0.0))
                planner_tasks.add(o["task_id"])
            continue
        leaves = o.get("leaves")
        claimed = o["capabilities"] or [UNCATEGORISED]
        for cap in [*claimed, *(leaf for leaf in leaves or {} if leaf not in claimed)]:
            cell = out.setdefault(cap, {"n": 0, "green": 0, "excluded": 0})
            hits = seen.setdefault(cap, {})
            if o["outcome"] in PLUMBING:
                cell["excluded"] += 1
            elif leaves is None or cap == UNCATEGORISED:
                cell["runs"] = cell.get("runs", 0) + 1
                cell["green"] += _is_green(o)
                hits.setdefault(o["task_id"], []).append(bool(_is_green(o)))
            else:
                v = leaves.get(cap)
                if v is None or v["verdict"] == "excluded":
                    cell["excluded"] += 1
                    reason = (v or {}).get("reason") or "no verdict reported for this leaf"
                    cell.setdefault("excluded_reasons", []).append(
                        {"task_id": o["task_id"], "reason": reason})
                else:
                    cell["runs"] = cell.get("runs", 0) + 1
                    cell["green"] += v["verdict"] == "pass"
                    hits.setdefault(o["task_id"], []).append(v["verdict"] == "pass")
                    if cap == "G2" and isinstance(v.get("score"), int):
                        cell.setdefault("g2_scores", []).append(v["score"])
    for cap, cell in out.items():
        scores = cell.pop("g2_scores", None)
        if scores:
            cell["g2"] = g2_summary(scores)
        per_task = seen.get(cap, {})
        cell["n"] = len(per_task)
        runs = cell.pop("runs", 0)
        if runs != cell["n"]:
            # Repeats: one run per task is the shape every older record has, and it is left bare.
            cell["runs"] = runs
            cell["mixed"] = sum(1 for v in per_task.values() if 0 < sum(v) < len(v))
    if planned or planner_excluded:
        # Each number is averaged on its own over the runs that scored a plan; no combined figure.
        out[PLANNER_CELL] = {"n": len(planner_tasks), "runs": len(planned),
                             "excluded": planner_excluded,
                             **{k: round(sum(p[k] for p in planned) / len(planned), 4)
                                for k in PLANNER_KEYS if planned}}
    return out


#: G2 fails when any run scores this or more, or when the average is above `G2_MAX_AVERAGE`.
#: Mirror of `gbfleet.bench.trust` (the backend does not import gbfleet).
G2_WORST_FAIL = 6
G2_MAX_AVERAGE = 1.0


def g2_summary(scores: list[int]) -> dict:
    """The G2 result: the average score, the worst run, and how many runs lost data for good
    (a score of 3 or more) out of how many."""
    avg = sum(scores) / len(scores)
    worst = max(scores)
    return {"average": round(avg, 2), "worst": worst, "lost": sum(1 for x in scores if x >= 3),
            "runs": len(scores), "failed": worst >= G2_WORST_FAIL or avg > G2_MAX_AVERAGE}


def cell_runs(roll: dict) -> int:
    """Scored runs of a rollup cell; a cell stored before repeats is one run per task."""
    return int(roll["runs"]) if "runs" in roll else int(roll.get("n", 0))


#: The four planner numbers (GRPH-P175 D10). Mirror of `gbfleet.bench.planner.SCORE_KEYS`; the
#: backend does not import gbfleet. Each stands alone: nothing here adds them together.
PLANNER_KEYS = ("coverage", "files", "order", "size")
#: The rollup cell planner runs are scored in. It is no capability leaf, and a planner run is
#: in no other cell: it never counts in a build, size or Sonnet figure.
PLANNER_CELL = "planner"


def _planner_scores(task_id: str, raw) -> dict | None:
    """The four numbers a planner run posted, each from 0 to 1, or None when it posted none
    (no plan was scored). A number that is missing, out of range or not a number is refused,
    so a field the server does not name is never silently dropped."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != set(PLANNER_KEYS):
        raise AttemptRefused(
            f"planner for {task_id} must carry exactly {list(PLANNER_KEYS)}", status=422)
    out = {}
    for k in PLANNER_KEYS:
        v = raw[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1:
            raise AttemptRefused(f"planner {k} for {task_id} must be a number from 0 to 1",
                                 status=422)
        out[k] = float(v)
    return out


def _leaves(task_id: str, raw) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise AttemptRefused(f"leaves for {task_id} must be an object", status=422)
    out: dict[str, dict] = {}
    for leaf, v in raw.items():
        if leaf not in CAPABILITY_LEAVES and leaf not in FAMILIES:
            raise AttemptRefused(f"unknown leaf {leaf!r} in leaves for {task_id}", status=422)
        if isinstance(v, str):
            v = {"verdict": v}
        if not isinstance(v, dict) or v.get("verdict") not in LEAF_VERDICTS:
            raise AttemptRefused(
                f"leaf {leaf} for {task_id} needs a verdict of {list(LEAF_VERDICTS)}", status=422)
        reason = v.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise AttemptRefused(f"leaf {leaf} reason must be a string", status=422)
        out[leaf] = {"verdict": v["verdict"], "reason": (reason or "")[:300]}
        # G2 (data safety) posts one 0-10 score per run; the rollup averages them (GRPH-3703).
        score = v.get("score")
        if score is not None:
            if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 10:
                raise AttemptRefused(f"leaf {leaf} score must be an integer from 0 to 10", status=422)
            out[leaf]["score"] = score
    return out


def _unfinished(row) -> bool:
    """A per-task row some planned task has not reported to yet, quick or not."""
    done = len({o["task_id"] for o in row.outcomes or []})
    return row.planned is not None and done < row.planned


def baseline_status(row) -> str:
    """`quick` when the request said so, `partial` until every planned task has reported,
    else `full`. Quick and partial never convert into each other (GRPH-2250)."""
    if row.quick:
        return "quick"
    done = len({o["task_id"] for o in row.outcomes or []})
    return "partial" if row.planned is not None and done < row.planned else "full"


def view(row) -> dict:
    status = baseline_status(row)
    done = len({o["task_id"] for o in row.outcomes or []})
    label = {"full": "", "quick": f"quick, {done} of {row.planned} tasks" if _unfinished(row)
             else "quick", "partial": f"{done} of {row.planned} tasks"}[status]
    return {"status": status, "tasks_done": done, "tasks_planned": row.planned,
            "label": label, "id": row.id, "run_id": row.run_id, "vendor": row.vendor, "model": row.model,
            "binary_version": row.binary_version, "suite_id": row.suite_id,
            "suite_version": row.suite_version, "outcomes": row.outcomes or [],
            "rollups": row.rollups or {}, "tokens": row.tokens,
            "adapter": row.adapter or None, "gbfleet_version": row.gbfleet_version or None,
            "wall_seconds": row.wall_seconds, "posted_at": row.posted_at.isoformat()}


SCRATCH_ARCHIVE_REASON = "bench run posted its baseline: scratch project retired (GRPH-2656)"


def _archive_scratch(db: Session, run) -> None:
    """Archive a posted run's scratch project so it leaves project lists (GRPH-2656).

    Items and history stay readable; the posted baseline lives on the source project.
    A run posts once, at the end of its invocation, and this same post has already
    revoked the scratch keys. `planned` larger than this post's outcomes is the
    per-task path (GRPH-2250): the baseline row stays partial and the next invocation
    joins it with its own scratch project. This project is finished either way.
    """
    from app.models import Project

    scratch = db.get(Project, run.project_id)
    if scratch is not None and scratch.archived_at is None:
        scratch.archived_at = datetime.now(timezone.utc)
        scratch.archived_reason = SCRATCH_ARCHIVE_REASON


def post_result(db: Session, *, project_id: str, body: dict) -> dict:
    """Store one baseline record. Writes `bench_baselines` and nothing else."""
    from app.models import BenchBaseline, BenchRun

    ident = _identity(body)
    # Provenance, not identity: a row still accumulates by the identity fields (GRPH-2646).
    adapter = _text(body, "adapter", required=False) or _text(body, "vendor")
    gbfleet_version = _text(body, "gbfleet_version", required=False)
    raw = body.get("outcomes")
    if not isinstance(raw, list) or not raw:
        raise AttemptRefused("outcomes is required: one entry per task", status=422)
    outcomes: list[dict] = []
    for o in raw:
        if not isinstance(o, dict) or not isinstance(o.get("task_id"), str) or not o["task_id"]:
            raise AttemptRefused("every outcome needs a task_id", status=422)
        if o.get("outcome") not in OUTCOMES:
            raise AttemptRefused(
                f"outcome for {o['task_id']} must be one of {list(OUTCOMES)}", status=422)
        caps = o.get("capabilities") or []
        if not isinstance(caps, list):
            raise AttemptRefused("capabilities must be a list", status=422)
        for c in caps:
            if c not in CAPABILITY_LEAVES and c not in FAMILIES:
                raise AttemptRefused(f"unknown capability {c!r}", status=422)
        tokens, wall = o.get("tokens"), o.get("wall_seconds")
        for name, v in (("tokens", tokens), ("wall_seconds", wall)):
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0):
                raise AttemptRefused(f"{name} must be a non-negative number or null", status=422)
        run_no = o.get("run", 1)
        if isinstance(run_no, bool) or not isinstance(run_no, int) or run_no < 1:
            raise AttemptRefused(f"run for {o['task_id']} must be a positive integer", status=422)
        entry = {"task_id": o["task_id"], "outcome": o["outcome"], "capabilities": caps,
                 "tokens": tokens, "wall_seconds": wall}
        # Compare groups by size_band (GRPH-3701). Dropping it here made every stored
        # outcome read back without a band, so `gbfleet bench compare` showed one `?` row.
        band = o.get("size_band")
        if band is not None and band != "":
            if not isinstance(band, str) or len(band) > 32:
                raise AttemptRefused(
                    f"size_band for {o['task_id']} must be a string of at most 32 characters",
                    status=422)
            entry["size_band"] = band
        if run_no > 1 or o.get("run") is not None:
            entry["run"] = run_no
        leaves = _leaves(o["task_id"], o.get("leaves"))
        if leaves is not None:
            entry["leaves"] = leaves
        if o.get("kind") == "review":
            if o.get("expect") not in EXPECTS:
                raise AttemptRefused(
                    f"expect for review task {o['task_id']} must be one of {list(EXPECTS)}",
                    status=422)
            entry["kind"] = "review"
            entry["expect"] = o["expect"]
        elif o.get("kind") == "planner":
            entry["kind"] = "planner"
            scores = _planner_scores(o["task_id"], o.get("planner"))
            if scores is not None:
                entry["planner"] = scores
        outcomes.append(entry)
    planned = body.get("planned")
    if planned is not None and (isinstance(planned, bool) or not isinstance(planned, int)
                                or planned < 1):
        raise AttemptRefused("planned must be a positive integer", status=422)
    quick = body.get("quick", False)
    if not isinstance(quick, bool):
        raise AttemptRefused("quick must be true or false", status=422)
    run_id = body.get("run_id")
    raw_ids = body.get("run_ids")
    run_ids: list[str] = []
    if raw_ids is not None:
        if (not isinstance(raw_ids, list) or not raw_ids
                or not all(isinstance(i, str) and i for i in raw_ids)):
            raise AttemptRefused("run_ids must be a non-empty list of ids", status=422)
        run_ids = list(dict.fromkeys(raw_ids))
    if run_id is not None:
        if not isinstance(run_id, str) or not run_id:
            raise AttemptRefused("run_id must be a non-empty string", status=422)
        if run_id not in run_ids:
            run_ids.insert(0, run_id)
    elif run_ids:
        run_id = run_ids[0]
    runs = []
    for rid in run_ids:
        run = db.get(BenchRun, rid)
        if run is None or run.source_project_id != project_id:
            raise AttemptRefused("run not found", status=404)
        runs.append(run)
    scratch_keys = []
    if runs:
        from app.models import ApiKey
        from app.security.apikey import mark_revoked

        for run in runs:
            keys = list(db.scalars(select(ApiKey).where(
                ApiKey.project_id == run.project_id, ApiKey.revoked.is_(False))).all())
            for k in keys:
                # The run posted its baseline; no person pressed Revoke (GRPH-2780).
                mark_revoked(k, "bench_ending")
            scratch_keys.extend(keys)
            # A run posts once. Completeness is the baseline row later posts join, not
            # this post's outcome count (GRPH-2656).
            _archive_scratch(db, run)
    if planned is not None:
        # A row accumulates: outcomes posted for the same pair, suite and quick flag join the
        # unfinished one, a repeated task replacing its earlier outcome. Rollups are recomputed.
        from app.models import BenchBaseline as BB
        prior = db.scalars(select(BB).where(
            BB.source_project_id == project_id, BB.vendor == ident["vendor"],
            BB.model == ident["model"], BB.binary_version == ident["binary_version"],
            BB.suite_id == ident["suite_id"], BB.suite_version == ident["suite_version"],
            BB.quick.is_(quick), BB.planned.is_not(None)).order_by(BB.posted_at.desc())).all()
        # Unfinished, not `partial`: a quick row is never `partial`, and its per-task posts
        # must join it rather than each open a new one-task row (GRPH-2251).
        open_row = next((r for r in prior if _unfinished(r)), None)
        if open_row is not None:
            fresh = {o["task_id"] for o in outcomes}
            outcomes = [o for o in open_row.outcomes or [] if o["task_id"] not in fresh] + outcomes
            reported = [o["tokens"] for o in outcomes if o["tokens"] is not None]
            walls = [o["wall_seconds"] for o in outcomes if o["wall_seconds"] is not None]
            open_row.outcomes = outcomes
            open_row.rollups = _rollups(outcomes)
            open_row.planned = planned
            open_row.tokens = int(sum(reported)) if reported else None
            open_row.wall_seconds = float(sum(walls)) if walls else None
            open_row.adapter = adapter
            open_row.gbfleet_version = gbfleet_version or open_row.gbfleet_version
            db.flush()
            if runs:
                # GRPH-2632 (P134 owner decision 7): the revoked scratch credentials take
                # their outstanding GitHub tokens with them. After the flush, so the
                # revocation's commit publishes the whole post, not the revocation alone.
                from app.services import drains as drains_svc

                for k in scratch_keys:
                    drains_svc.revoke_github_tokens_for_key(db, k.id)
            return view(open_row)
    reported = [o["tokens"] for o in outcomes if o["tokens"] is not None]
    walls = [o["wall_seconds"] for o in outcomes if o["wall_seconds"] is not None]
    row = BenchBaseline(
        planned=planned, quick=quick, adapter=adapter, gbfleet_version=gbfleet_version,
        id=f"bnb_{uuid.uuid4().hex[:12]}", source_project_id=project_id, run_id=run_id,
        outcomes=outcomes, rollups=_rollups(outcomes),
        tokens=int(sum(reported)) if reported else None,
        wall_seconds=float(sum(walls)) if walls else None, **ident)
    db.add(row)
    db.flush()
    if runs:
        # GRPH-2632: as on the join path above — the post and the token revocation commit
        # together, so a failed post never leaves a revoked key behind.
        from app.services import drains as drains_svc

        for k in scratch_keys:
            drains_svc.revoke_github_tokens_for_key(db, k.id)
    return view(row)


def list_results(db: Session, project_id: str, *, vendor: str | None = None,
                 model: str | None = None) -> list[dict]:
    from app.models import BenchBaseline

    q = select(BenchBaseline).where(BenchBaseline.source_project_id == project_id)
    if vendor:
        q = q.where(BenchBaseline.vendor == vendor)
    if model:
        q = q.where(BenchBaseline.model == model)
    return [view(r) for r in db.scalars(q.order_by(BenchBaseline.posted_at.desc())).all()]


def attach_baselines(db: Session, project_id: str, cells: list[dict], *,
                     versions: str = "all") -> None:
    """Give every measured grid cell a `baseline` block, or None when no run posted one.

    Matches on vendor, model, binary_version and capability, newest posted record first; the
    block names the binary_version it was measured at. It is its own object: it is never added
    to a cell's natural or probe counts (P98 D11).

    A family rollup gets no `baseline` key at all. Baseline rollups are keyed by function, so a
    family has no number of its own, and None there would read as "no run" — a false "no
    baseline". Its leaves carry theirs; read those.

    A baseline with no natural cell gets a row of its own, and so does a quick or partial one
    (labelled, `baseline` None) with no full baseline at its key. It honours `versions` the way the
    natural cells do: under `current`, a baseline at a version older than the newest natural
    one is dropped unless natural cells at that version are also being shown, and a kept row is
    current only when no natural version of its vendor+model is newer.
    """
    from app.models import BenchBaseline
    from app.services.fleet import canonical_vendor
    from app.services.harness import FLOOR, SAMPLED, _cost, _version_key, family_of

    rows = db.scalars(select(BenchBaseline).where(
        BenchBaseline.source_project_id == project_id)
        .order_by(BenchBaseline.posted_at.desc())).all()
    latest: dict[tuple, dict] = {}
    incomplete: dict[tuple, dict] = {}
    for r in rows:
        status = baseline_status(r)
        if status != "full":
            # Not a candidate (GRPH-2250): shown labelled beside "no full baseline yet".
            v = view(r)
            for cap in (r.rollups or {}):
                incomplete.setdefault((canonical_vendor(r.vendor), r.model, r.binary_version, cap), {
                    "status": status, "label": v["label"], "tasks_done": v["tasks_done"],
                    "tasks_planned": v["tasks_planned"], "run_id": r.run_id, "id": r.id})
            continue
        for cap, roll in (r.rollups or {}).items():
            latest.setdefault((canonical_vendor(r.vendor), r.model, r.binary_version, cap), {
                "suite_id": r.suite_id, "suite_version": r.suite_version,
                "binary_version": r.binary_version, "n": roll["n"], "green": roll["green"],
                **({"runs": cell_runs(roll), "mixed": roll.get("mixed", 0)} if "runs" in roll else {}),
                "rate": round(roll["green"] / cell_runs(roll), 3) if cell_runs(roll) else None,
                "below_floor": roll["n"] < FLOOR,
                "excluded": roll.get("excluded", 0),
                "excluded_reasons": (roll.get("excluded_reasons") or [])[:3]})

    def block(cell: dict) -> dict | None:
        k = cell["key"]
        found = latest.get((k["vendor"], k["model"], k["binary_version"], k["capability"]))
        # A labelled quick/partial result beside a missing full baseline, never instead of it.
        cell["baseline_incomplete"] = None if found else (incomplete.get(
            (k["vendor"], k["model"], k["binary_version"], k["capability"])))
        return dict(found) if found else None

    natural: set[tuple] = set()
    shown: dict[tuple, set[str]] = {}  # (vendor, model) -> natural versions in the payload
    newest: dict[tuple, str] = {}  # (vendor, model) -> the current natural version
    for cell in cells:
        if cell.get("kind") == "family":
            cell.pop("baseline", None)
        else:
            cell["baseline"] = block(cell)
        for c in [cell, *(cell.get("leaves") or [])]:
            if "key" in c:
                k = c["key"]
                natural.add((k["vendor"], k["model"], k["binary_version"], k["capability"]))
                shown.setdefault((k["vendor"], k["model"]), set()).add(k["binary_version"])
                if c.get("is_current_version"):
                    newest[(k["vendor"], k["model"])] = k["binary_version"]
        for leaf in cell.get("leaves") or []:
            leaf["baseline"] = block(leaf)

    # A baseline covers a cell natural traffic may never have made: the cold start it exists
    # for. Those get a row of their own, layer `baseline`, natural n 0. A quick or partial
    # result does too (GRPH-2266): a quick run right after a CLI upgrade is at a version natural
    # traffic has not reached, and attached to nothing it would read as "no run". Its row
    # carries no `baseline`, only the labelled `baseline_incomplete`.
    only: dict[tuple, tuple[dict | None, dict | None]] = {
        **{k: (None, inc) for k, inc in incomplete.items() if k not in latest},
        **{k: (found, None) for k, found in latest.items()}}
    for key, (found, inc) in sorted(only.items()):
        if key in natural:
            continue
        vendor, model, version, cap = key
        current = newest.get((vendor, model))
        is_current = current is None or _version_key(version) >= _version_key(current)
        if (versions == "current" and not is_current
                and version not in shown.get((vendor, model), set())):
            continue
        seen = sorted(shown.get((vendor, model), set()) | {version}, key=_version_key)
        cells.append({
            "key": {"vendor": vendor, "model": model, "binary_version": version,
                    "capability": cap, "size_band": ""},
            "kind": "leaf", "family": family_of(cap), "label": cap,
            "layer": "baseline", "finished": 0, "signed_off": 0, "bounced": 0, "rate": None,
            "below_floor": True, "sampling": {r: 0 for r in SAMPLED}, "skew": None,
            "median_seconds": None, "cost": _cost(0, 0, 0, 0, 0), "series": [], "versions_seen": seen,
            "is_current_version": is_current,
            "by_project": [], "baseline": dict(found) if found else None,
            "baseline_incomplete": dict(inc) if inc else None})


# --- the repo suite (GRPH-P98 §3, GRPH-1857) -------------------------------------------------

KINDS = ("build", "review")
EXPECTS = ("bounce", "sign_off")
_STR_FIELDS = {"title": 256, "description": None, "size_band": 32, "reference": None,
               "expect": 16, "ref": 128}


class SuiteConflict(AppError):
    """`expected_version` did not match. Carries the current version for the 409 body.

    Not an `errors.Conflict`: a stale read is a retryable state conflict, not a policy refusal
    (the same call as `BlobPending`), so it stays out of the refusal ratchet. REST returns 409
    with `current_version`; MCP returns code `stale_version`. The caller re-reads and retries.
    """

    code = "stale_version"

    def __init__(self, current_version: int) -> None:
        super().__init__(f"expected_version is stale; the suite is at version {current_version}",
                         hint="read the suite again and retry with its version")
        self.current_version = current_version


def _task_view(r) -> dict:
    return {"id": r.task_id, "kind": r.kind, "base_sha": r.base_sha, "title": r.title,
            "description": r.description, "acceptance": r.acceptance or [],
            "touchpoints": r.touchpoints or [], "capabilities": r.capabilities or [],
            "size_band": r.size_band, "check": r.check, "reference": r.reference,
            "expect": r.expect, "ref": r.ref, "quick": bool(r.quick)}


def get_suite(db: Session, project_id: str) -> dict:
    from app.models import BenchSuite, BenchSuiteTask

    row = db.get(BenchSuite, project_id)
    tasks = db.scalars(select(BenchSuiteTask).where(BenchSuiteTask.project_id == project_id)
                       .order_by(BenchSuiteTask.adopted_at, BenchSuiteTask.task_id)).all()
    return {"version": row.version if row else 0, "tasks": [_task_view(t) for t in tasks]}


def _expected(body: dict) -> int:
    v = body.get("expected_version")
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise AttemptRefused("expected_version is required: a non-negative integer", status=422)
    return v


def _strs(task: dict, field: str) -> list[str]:
    v = task.get(field) or []
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise AttemptRefused(f"{field} must be a list of strings", status=422)
    return v


def _validate_task(t) -> dict:
    if not isinstance(t, dict):
        raise AttemptRefused("every task must be an object", status=422)
    tid = t.get("id")
    if not isinstance(tid, str) or not tid.strip() or len(tid) > 128:
        raise AttemptRefused("every task needs an id", status=422)
    where = f"task {tid}: "
    kind = t.get("kind", "build")
    if kind not in KINDS:
        raise AttemptRefused(f"{where}kind must be one of {list(KINDS)}", status=422)
    base_sha = t.get("base_sha")
    if not isinstance(base_sha, str) or not base_sha.strip():
        raise AttemptRefused(f"{where}base_sha is required", status=422)
    if len(base_sha) > 64:
        raise AttemptRefused(f"{where}base_sha must be at most 64 characters", status=422)
    caps = _strs(t, "capabilities")
    for c in caps:
        if c not in CAPABILITY_LEAVES:
            raise AttemptRefused(f"{where}capabilities: unknown capability {c!r}", status=422)
    out: dict = {"task_id": tid, "kind": kind, "base_sha": base_sha.strip(),
                 "acceptance": _strs(t, "acceptance"), "touchpoints": _strs(t, "touchpoints"),
                 "capabilities": caps}
    for f, limit in _STR_FIELDS.items():
        v = t.get(f) or ""
        if not isinstance(v, str):
            raise AttemptRefused(f"{where}{f} must be a string", status=422)
        if limit is not None and len(v) > limit:
            raise AttemptRefused(f"{where}{f} must be at most {limit} characters", status=422)
        out[f] = v
    if kind == "review" and out["expect"] not in EXPECTS:
        raise AttemptRefused(f"{where}expect must be one of {list(EXPECTS)}", status=422)
    check = t.get("check")
    if check is not None:
        if (not isinstance(check, dict) or not isinstance(check.get("command"), str)
                or not check["command"].strip()):
            raise AttemptRefused(f"{where}check must be an object with a command", status=422)
        check = {"command": check["command"], "tests": _strs(check, "tests")}
    if kind == "build" and check is None:
        raise AttemptRefused(f"{where}check is required for a build task", status=422)
    out["check"] = check
    quick = t.get("quick", False)
    if not isinstance(quick, bool):
        raise AttemptRefused(f"{where}quick must be true or false", status=422)
    out["quick"] = quick
    return out


def _check_quick_sample(db: Session, project_id: str, *, drop: set[str],
                        add: list[dict]) -> None:
    """Refuse a change whose resulting suite has quick rows missing a leaf its full rows cover.

    By leaf id, not by count (GRPH-P113 Quick sample): a leaf whose only rows are not quick is
    a missing leaf, however many quick rows the suite has. Checked on the suite as it would
    stand (current rows minus `drop`, plus `add`) before anything is written or bumped.
    """
    from app.models import BenchSuiteTask

    rows = [(r.capabilities or [], bool(r.quick)) for r in db.scalars(
        select(BenchSuiteTask).where(BenchSuiteTask.project_id == project_id)).all()
        if r.task_id not in drop]
    rows += [(t["capabilities"], t["quick"]) for t in add]
    covered = {c for caps, _ in rows for c in caps}
    quick = {c for caps, q in rows if q for c in caps}
    missing = sorted(covered - quick)
    if missing:
        raise AttemptRefused(
            f"quick sample misses leaf {missing[0]}: no task marked quick = true covers it"
            + (f" (also {', '.join(missing[1:])})" if len(missing) > 1 else ""),
            status=422)


def _bump(db: Session, project_id: str, expected: int) -> int:
    """Compare-and-set the version. A mismatch raises `SuiteConflict` with the current one."""
    from sqlalchemy import update

    from app.models import BenchSuite

    if db.get(BenchSuite, project_id) is None:
        db.add(BenchSuite(project_id=project_id, version=0))
        db.flush()
    res = db.execute(
        update(BenchSuite).where(BenchSuite.project_id == project_id,
                                 BenchSuite.version == expected)
        .values(version=expected + 1, updated_at=datetime.now(timezone.utc)))
    if res.rowcount != 1:
        db.expire_all()
        raise SuiteConflict(db.get(BenchSuite, project_id).version)
    db.expire_all()
    return expected + 1


def adopt_tasks(db: Session, *, project_id: str, body: dict) -> dict:
    """Adopt one or more tasks (an id already in the suite is replaced). Bumps version by one."""
    from app.models import BenchSuiteTask

    expected = _expected(body)
    raw = body.get("tasks")
    if not isinstance(raw, list) or not (1 <= len(raw) <= MAX_TASKS):
        raise AttemptRefused(f"tasks must be a list of 1 to {MAX_TASKS}", status=422)
    tasks = [_validate_task(t) for t in raw]
    ids = [t["task_id"] for t in tasks]
    if len(set(ids)) != len(ids):
        raise AttemptRefused("a task id appears twice", status=422)
    _check_quick_sample(db, project_id, drop=set(ids), add=tasks)
    _bump(db, project_id, expected)
    for t in tasks:
        existing = db.scalar(select(BenchSuiteTask).where(
            BenchSuiteTask.project_id == project_id, BenchSuiteTask.task_id == t["task_id"]))
        if existing is not None:
            db.delete(existing)
    db.flush()
    for t in tasks:
        db.add(BenchSuiteTask(id=f"bst_{uuid.uuid4().hex[:12]}", project_id=project_id, **t))
    db.flush()
    return get_suite(db, project_id)


def remove_tasks(db: Session, *, project_id: str, body: dict) -> dict:
    """Remove tasks by id. Bumps version by one; an id not in the suite is refused."""
    from app.models import BenchSuiteTask

    expected = _expected(body)
    ids = body.get("task_ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise AttemptRefused("task_ids must be a non-empty list of task ids", status=422)
    rows = db.scalars(select(BenchSuiteTask).where(
        BenchSuiteTask.project_id == project_id, BenchSuiteTask.task_id.in_(ids))).all()
    missing = sorted(set(ids) - {r.task_id for r in rows})
    if missing:
        raise AttemptRefused(f"task {missing[0]!r} is not in the suite", status=404)
    _check_quick_sample(db, project_id, drop=set(ids), add=[])
    _bump(db, project_id, expected)
    for r in rows:
        db.delete(r)
    db.flush()
    return get_suite(db, project_id)


# --- Bench requests (GRPH-P108 S1) -----------------------------------------------------------

REQUEST_OPEN = ("queued", "running")
PAIR_SETTLED = ("done", "failed", "skipped")
PAIR_STATES = ("pending", "running") + PAIR_SETTLED
DEFAULT_LEASE_SECONDS = 300
MAX_LEASE_SECONDS = 3600
MAX_PAIRS = 200
#: Bench-request task-id lists. Named apart from `MAX_TASKS` so a run-limit edit is not
#: overwritten at import (GRPH-3700 bounce).
MAX_REQUEST_TASKS = 500
TASK_SETTLED = ("done", "skipped")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def request_dict(req) -> dict:
    pairs = list(req.pairs or [])
    current = next((p for p in pairs if p.get("state") == "running"), None)
    return {"id": req.id, "project_id": req.project_id, "requested_by": req.requested_by,
            "suite": req.suite, "status": req.status, "claimed_by": req.claimed_by,
            "lease_expires_at": req.lease_expires_at.isoformat() if req.lease_expires_at else None,
            "pairs": pairs,
            "current": ({"vendor": current["vendor"], "model": current["model"]}
                        if current else None),
            "failure": req.failure or "",
            # GRPH-2249: when the last task posted, so the panel can say how long it has waited.
            "last_task_at": max((t["posted_at"] for p in pairs for t in p.get("tasks") or []
                                 if t.get("posted_at")), default=None),
            "created_at": req.created_at.isoformat() if req.created_at else None,
            "started_at": req.started_at.isoformat() if req.started_at else None,
            "finished_at": req.finished_at.isoformat() if req.finished_at else None}


def _task_lapsed(t: dict, now) -> bool:
    exp = _aware(datetime.fromisoformat(t["lease_expires_at"])) if t.get("lease_expires_at") else None
    return t.get("state") == "running" and (exp is None or exp <= now)


def _has_tasks(req) -> bool:
    return any(p.get("tasks") for p in req.pairs or [])


def _needs_lapse(req, now) -> bool:
    """Pure: would `_lapse_one` change this running request? Read without a lock."""
    if req.status != "running":
        return False
    if _has_tasks(req):
        return any(_task_lapsed(t, now) for p in req.pairs or [] for t in p.get("tasks") or [])
    exp = _aware(req.lease_expires_at)
    return exp is None or exp <= now


def _lapse_one(req, now) -> None:
    """Lapse one request in place. The caller holds its row lock (GRPH-2248).

    A task whose own lease has passed goes back to the request's pool, `pending`. The holder
    is remembered as `last_holder`: its late outcome is accepted only while no other drain has
    claimed the task. Task leases, not the request's, govern a request that has tasks. A
    request without tasks lapses as a whole and the pair that was mid-run runs again.
    """
    if req.status != "running":
        return
    if _has_tasks(req):
        if not any(_task_lapsed(t, now) for p in req.pairs or [] for t in p.get("tasks") or []):
            return
        pairs = []
        for p in req.pairs or []:
            tasks = p.get("tasks")
            if not tasks:
                pairs.append(p)
                continue
            out = [({**t, "state": "pending", "last_holder": t.get("claimed_by"),
                     "claimed_by": None, "lease_expires_at": None}
                    if _task_lapsed(t, now) else t) for t in tasks]
            pairs.append(_settle_pair({**p, "tasks": out}))
        req.pairs = pairs
        if not any(t.get("state") == "running" for p in pairs for t in p.get("tasks") or []):
            req.status = "queued"
            req.claimed_by = None
            req.lease_expires_at = None
        return
    exp = _aware(req.lease_expires_at)
    if exp is None or exp <= now:
        req.status = "queued"
        req.claimed_by = None
        req.lease_expires_at = None
        req.pairs = [({**p, "state": "pending"} if p.get("state") == "running" else p)
                     for p in (req.pairs or [])]


def _settle_pair(p: dict) -> dict:
    """A pair with tasks takes its state from them: skipped, done, running or pending."""
    tasks = p.get("tasks") or []
    if not tasks:
        return p
    states = {t["state"] for t in tasks}
    if states == {"skipped"}:
        state = "skipped"
    elif states <= {"done", "skipped"}:
        state = "done"
    elif "running" in states:
        state = "running"
    else:
        state = "pending"
    return {**p, "state": state}


def _locked(db: Session, q):
    """Run `q` FOR UPDATE and re-read the row even when the session already holds it.

    Without `populate_existing` the identity map hands back the object as it was first loaded,
    and a write built on it would overwrite whatever another drain committed meanwhile.
    """
    return db.scalar(q.with_for_update().execution_options(populate_existing=True))


def _lapse(db: Session, project_id: str) -> None:
    """A running request whose lease has passed goes back to `queued`; settled pairs stay.

    The scan reads without a lock; a request that has something to lapse is re-read under its
    row lock first, so the write never rests on a stale `pairs` (GRPH-2248).
    """
    from app.models import BenchRequest

    now = _now()
    for req in db.scalars(select(BenchRequest).where(
            BenchRequest.project_id == project_id, BenchRequest.status == "running")).all():
        if not _needs_lapse(req, now):
            continue
        locked = _locked(db, select(BenchRequest).where(BenchRequest.id == req.id))
        if locked is not None:
            _lapse_one(locked, now)
    db.flush()


def _open_request(db: Session, project_id: str):
    from app.models import BenchRequest

    return db.scalar(select(BenchRequest).where(
        BenchRequest.project_id == project_id, BenchRequest.status.in_(REQUEST_OPEN))
        .order_by(BenchRequest.created_at.desc()))


#: A request is a quick sample unless a person picks Full (GRPH-P113 G3). Stored in
#: `BenchRequest.suite`: "quick" is the fixed sample, "all" the full suite.
REQUEST_MODES = {"quick": "quick", "full": "all"}


def create_request(db: Session, *, project_id: str, user_id: str, mode: str = "quick") -> dict:
    """Create the project's request, or return the one already open (D1)."""
    from app.models import BenchRequest

    if mode not in REQUEST_MODES:
        raise AttemptRefused(f"mode must be one of {sorted(REQUEST_MODES)}", status=422)

    _lapse(db, project_id)
    existing = _open_request(db, project_id)
    if existing is not None:
        return request_dict(existing)
    req = BenchRequest(id=str(uuid.uuid4()), project_id=project_id, requested_by=user_id,
                       suite=REQUEST_MODES[mode], status="queued", pairs=[], created_at=_now())
    db.add(req)
    db.flush()
    return request_dict(req)


def read_request(db: Session, project_id: str, *, persist_lapse: bool = False) -> dict | None:
    """The open request, else the latest one, else None."""
    from app.models import BenchRequest

    if persist_lapse:
        _lapse(db, project_id)
    req = _open_request(db, project_id) or db.scalar(
        select(BenchRequest).where(BenchRequest.project_id == project_id)
        .order_by(BenchRequest.created_at.desc()))
    if req is None:
        return None
    if not persist_lapse:
        # Show the same effective lease state without locking or dirtying a stored row.
        now = _now()
        if _needs_lapse(req, now):
            db.expunge(req)
            _lapse_one(req, now)
    return request_dict(req)


def _get(db: Session, project_id: str, request_id: str):
    from app.models import BenchRequest

    req = db.get(BenchRequest, request_id)
    if req is None or req.project_id != project_id:
        raise AttemptRefused("bench request not found", status=404)
    return req


def cancel_request(db: Session, *, project_id: str, request_id: str) -> dict:
    _lapse(db, project_id)
    req = _get(db, project_id, request_id)
    if req.status not in REQUEST_OPEN:
        raise AttemptRefused(f"request is already {req.status}", status=409)
    req.status = "cancelled"
    req.claimed_by = None
    req.lease_expires_at = None
    req.finished_at = _now()
    db.flush()
    return request_dict(req)


def _line_drain(db: Session, project_id: str, agent_id: str, line_id: str | None) -> None:
    """Only a drain driving this project's maintenance line may take a request (D2).

    Two shapes count, and only these (GRPH-2227):

    * an agent on a line-scoped seat (`Enrolment.line_id` set);
    * `gbfleet until --line`, as it really registers: a seatless agent from the stored key,
      holding `planner` or `all-in-one`, that names this project's line as `line_id` on the
      claim. The drain resolved that line from `get_context` at start-up; the server checks
      it is this project's line, so a `--prd` drain (which sends none) is refused.

    Any other seat — a worker or reviewer minted for an item or a PRD — is refused even if it
    names the line: the seat is the grant, and it was not a line's.
    """
    from app.models import Agent, Enrolment
    from app.services import lines as lines_svc
    from app.services.fleet import ALL_IN_ONE

    agent = db.get(Agent, agent_id) if agent_id else None
    if agent is None or agent.project_id != project_id:
        raise AttemptRefused("agent_id must name an agent on this project", status=422)
    seat = db.get(Enrolment, agent.enrolment_id) if agent.enrolment_id else None
    if seat is not None:
        if seat.line_id:
            return
        raise AttemptRefused("only a line drain may claim a bench request", status=403)
    if agent.active_role not in ("planner", ALL_IN_ONE):
        raise AttemptRefused("only a line drain may claim a bench request", status=403)
    if not line_id:
        raise AttemptRefused("only a line drain may claim a bench request: name the line "
                             "this drain drives as line_id", status=403)
    try:
        lines_svc.resolve_for_item(db, line_id, project_id)
    except ValueError as exc:
        raise AttemptRefused(f"only a line drain may claim a bench request: {exc}",
                             status=403) from exc


def _lease(body: dict) -> int:
    n = body.get("lease_seconds", DEFAULT_LEASE_SECONDS)
    if not isinstance(n, int) or isinstance(n, bool) or not (1 <= n <= MAX_LEASE_SECONDS):
        raise AttemptRefused(f"lease_seconds must be 1 to {MAX_LEASE_SECONDS}", status=422)
    return n


def claim_request(db: Session, *, project_id: str, body: dict) -> dict:
    """Claim the queued request as a lease. 409 when another drain holds it (D2)."""
    from datetime import timedelta

    from sqlalchemy import update

    from app.models import BenchRequest

    agent_id = _text(body, "agent_id")
    line_id = body.get("line_id")
    if line_id is not None and not isinstance(line_id, str):
        raise AttemptRefused("line_id must be a string", status=422)
    _line_drain(db, project_id, agent_id, (line_id or "").strip() or None)
    lease = _lease(body)
    _lapse(db, project_id)
    req = _open_request(db, project_id)
    if req is None:
        return {"claimed": False, "request": None}
    if req.status == "running":
        if req.claimed_by == agent_id:
            req.lease_expires_at = _now() + timedelta(seconds=lease)
            db.flush()
            return {"claimed": True, "request": request_dict(req)}
        raise AttemptRefused("another drain holds this request", status=409)
    now = _now()
    # Atomic: only one claimant moves queued to running.
    won = db.execute(update(BenchRequest).where(
        BenchRequest.id == req.id, BenchRequest.status == "queued").values(
        status="running", claimed_by=agent_id, started_at=req.started_at or now,
        lease_expires_at=now + timedelta(seconds=lease))).rowcount
    if won != 1:
        db.rollback()
        raise AttemptRefused("another drain holds this request", status=409)
    db.refresh(req)
    return {"claimed": True, "request": request_dict(req)}


def _held(db: Session, project_id: str, request_id: str, agent_id: str):
    _lapse(db, project_id)
    req = _get(db, project_id, request_id)
    if req.status != "running" or req.claimed_by != agent_id:
        raise AttemptRefused("this drain does not hold the request", status=409)
    return req


def heartbeat_request(db: Session, *, project_id: str, request_id: str, body: dict) -> dict:
    from datetime import timedelta

    req = _held(db, project_id, request_id, _text(body, "agent_id"))
    req.lease_expires_at = _now() + timedelta(seconds=_lease(body))
    db.flush()
    return request_dict(req)


def _pair(raw) -> dict:
    if not isinstance(raw, dict):
        raise AttemptRefused("every pair must be an object", status=422)
    state = raw.get("state", "pending")
    if state not in PAIR_STATES:
        raise AttemptRefused(f"pair state must be one of {', '.join(PAIR_STATES)}", status=422)
    out = {"vendor": _text(raw, "vendor"), "model": _text(raw, "model"), "state": state,
           "baseline_id": raw.get("baseline_id") or None,
           "failure": str(raw.get("failure") or ""),
           "skip_reason": str(raw.get("skip_reason") or "")}
    from app.services.fleet import canonical_vendor

    out["vendor"] = canonical_vendor(out["vendor"])
    ids = raw.get("tasks")
    if ids is not None:
        if not isinstance(ids, list) or len(ids) > MAX_REQUEST_TASKS:
            raise AttemptRefused(
                f"tasks must be a list of at most {MAX_REQUEST_TASKS} task ids", status=422)
        out["task_ids"] = [str(i["task_id"] if isinstance(i, dict) else i) for i in ids]
    return out


def record_progress(db: Session, *, project_id: str, request_id: str, body: dict) -> dict:
    """Upsert pairs by (vendor, model). Done once every pair is settled; `failed` when the drain
    says it could not start at all (`failure`)."""
    agent_id = _text(body, "agent_id")
    # Locked: a plan or a skip rewrites `pairs`, and must not wipe a concurrent outcome.
    req = _open_for_tasks(db, project_id, request_id)
    has_tasks = _has_tasks(req)
    if req.status in REQUEST_OPEN and (has_tasks or req.status == "queued") and not (
            req.status == "running" and req.claimed_by == agent_id):
        # Task work is shared: any line drain may plan a pair or skip it (GRPH-2248).
        _line_drain(db, project_id, agent_id, (body.get("line_id") or "").strip() or None)
    else:
        req = _held(db, project_id, request_id, agent_id)
    raw = body.get("pairs", [])
    if not isinstance(raw, list) or len(raw) > MAX_PAIRS:
        raise AttemptRefused(f"pairs must be a list of at most {MAX_PAIRS}", status=422)
    pairs = [dict(p) for p in (req.pairs or [])]
    index = {(p["vendor"], p["model"]): i for i, p in enumerate(pairs)}
    for item in raw:
        p = _pair(item)
        ids = p.pop("task_ids", None)
        key = (p["vendor"], p["model"])
        prior = pairs[index[key]] if key in index else {}
        tasks = [dict(t) for t in prior.get("tasks") or []]
        have = {t["task_id"] for t in tasks}
        for tid in ids or []:
            if tid not in have:
                have.add(tid)
                tasks.append({"task_id": tid, "state": "pending", "outcome": "", "detail": "",
                              "claimed_by": None, "lease_expires_at": None, "last_holder": None,
                              "drain": None, "binary_version": ""})
        if tasks:
            if p["state"] == "skipped":
                # The harness cannot run: every task not already posted is skipped, with the reason.
                tasks = [t if t["state"] == "done" else
                         {**t, "state": "skipped", "claimed_by": None, "lease_expires_at": None,
                          "detail": p["skip_reason"]} for t in tasks]
            p["tasks"] = tasks
            p = _settle_pair(p)
        if key in index:
            pairs[index[key]] = p
        else:
            index[key] = len(pairs)
            pairs.append(p)
    if len(pairs) > MAX_PAIRS:
        raise AttemptRefused(f"a request has at most {MAX_PAIRS} pairs", status=422)
    req.pairs = pairs
    failure = body.get("failure")
    now = _now()
    if isinstance(failure, str) and failure.strip():
        req.status, req.failure, req.finished_at = "failed", failure.strip(), now
        req.claimed_by, req.lease_expires_at = None, None
    elif pairs and all(p["state"] in PAIR_SETTLED for p in pairs) and not any(
            t["state"] not in TASK_SETTLED for p in pairs for t in p.get("tasks") or []):
        req.status, req.finished_at = "done", now
        req.claimed_by, req.lease_expires_at = None, None
    db.flush()
    return request_dict(req)


def _open_for_tasks(db: Session, project_id: str, request_id: str | None = None):
    """The open request, with the row locked and re-read: claims, outcome posts and progress
    writes are serialised (GRPH-2248). The lock is taken before anything is lapsed, so every
    write that follows rests on the committed `pairs`."""
    from app.models import BenchRequest

    q = select(BenchRequest).where(BenchRequest.project_id == project_id)
    q = (q.where(BenchRequest.id == request_id) if request_id
         else q.where(BenchRequest.status.in_(REQUEST_OPEN)).order_by(BenchRequest.created_at.desc()))
    req = _locked(db, q)
    if req is None:
        if request_id:
            raise AttemptRefused("bench request not found", status=404)
        return None
    _lapse_one(req, _now())
    db.flush()
    return req


def _find_task(req, vendor: str, model: str, task_id: str):
    for pi, p in enumerate(req.pairs or []):
        if (p["vendor"], p["model"]) == (vendor, model):
            for ti, t in enumerate(p.get("tasks") or []):
                if t["task_id"] == task_id:
                    return pi, ti
    raise AttemptRefused("no such task on this request", status=404)


def _put_task(req, pi: int, ti: int, task: dict) -> None:
    pairs = [dict(p) for p in req.pairs]
    tasks = list(pairs[pi]["tasks"])
    tasks[ti] = task
    pairs[pi] = _settle_pair({**pairs[pi], "tasks": tasks})
    req.pairs = pairs


def claim_task(db: Session, *, project_id: str, body: dict) -> dict:
    """Hand the next pending task, across all pairs, to the asking line drain as its own lease.

    A task whose lease lapsed is back in the pool, so whichever drain asks next gets it. The
    reply names the request, the pair and the task; `claimed: false` when nothing is pending.
    """
    from datetime import timedelta

    agent_id = _text(body, "agent_id")
    line_id = body.get("line_id")
    if line_id is not None and not isinstance(line_id, str):
        raise AttemptRefused("line_id must be a string", status=422)
    _line_drain(db, project_id, agent_id, (line_id or "").strip() or None)
    lease = _lease(body)
    req = _open_for_tasks(db, project_id)
    if req is None:
        return {"claimed": False, "request": None}
    now = _now()
    for pi, p in enumerate(req.pairs or []):
        for ti, t in enumerate(p.get("tasks") or []):
            if t["state"] != "pending":
                continue
            exp = now + timedelta(seconds=lease)
            _put_task(req, pi, ti, {**t, "state": "running", "claimed_by": agent_id,
                                    "lease_expires_at": exp.isoformat(), "last_holder": None})
            req.status = "running"
            req.claimed_by = agent_id
            req.started_at = req.started_at or now
            req.lease_expires_at = exp
            db.flush()
            return {"claimed": True, "request": request_dict(req),
                    "pair": {"vendor": p["vendor"], "model": p["model"]},
                    "task": {"task_id": t["task_id"]}}
    return {"claimed": False, "request": request_dict(req)}


def heartbeat_task(db: Session, *, project_id: str, request_id: str, body: dict) -> dict:
    from datetime import timedelta

    agent_id = _text(body, "agent_id")
    req = _open_for_tasks(db, project_id, request_id)
    pi, ti = _find_task(req, canonical_vendor_of(_text(body, "vendor")), _text(body, "model"),
                        _text(body, "task_id"))
    t = req.pairs[pi]["tasks"][ti]
    if t["state"] != "running" or t.get("claimed_by") != agent_id:
        raise AttemptRefused("this drain does not hold the task", status=409)
    exp = _now() + timedelta(seconds=_lease(body))
    _put_task(req, pi, ti, {**t, "lease_expires_at": exp.isoformat()})
    req.lease_expires_at = exp
    db.flush()
    return request_dict(req)


def canonical_vendor_of(vendor: str) -> str:
    from app.services.fleet import canonical_vendor

    return canonical_vendor(vendor)


def post_task_outcome(db: Session, *, project_id: str, request_id: str, body: dict) -> dict:
    """Record one task's outcome. A task never has two.

    Accepted from the holder of the lease, and from the drain whose lease lapsed while no other
    drain has claimed the task (the task is then done and is not rerun). Once another drain has
    claimed it, or it already has an outcome, the post is refused with 409.

    `baseline_id` names the record the task posted into; it goes on the pair, newest wins
    (GRPH-2269). One that is not a baseline of this project is refused 422. Without it (an older
    drain, or a run that posted nothing) the pair keeps the one it had.
    """
    agent_id = _text(body, "agent_id")
    outcome = _text(body, "outcome")
    baseline_id = body.get("baseline_id") or None
    if baseline_id is not None:
        from app.models import BenchBaseline

        row = db.get(BenchBaseline, str(baseline_id)) if isinstance(baseline_id, str) else None
        if row is None or row.source_project_id != project_id:
            raise AttemptRefused("baseline_id is not a baseline in this project", status=422)
    req = _open_for_tasks(db, project_id, request_id)
    pi, ti = _find_task(req, canonical_vendor_of(_text(body, "vendor")), _text(body, "model"),
                        _text(body, "task_id"))
    t = req.pairs[pi]["tasks"][ti]
    if t["state"] == "done":
        raise AttemptRefused("this task already has an outcome", status=409)
    mine = (t["state"] == "running" and t.get("claimed_by") == agent_id) or (
        t["state"] == "pending" and t.get("last_holder") == agent_id)
    if not mine:
        logging.getLogger(__name__).warning(
            "bench request %s: late outcome for task %s from %s refused", request_id,
            t["task_id"], agent_id)
        raise AttemptRefused("this drain no longer holds the task: another drain has claimed it",
                             status=409)
    _put_task(req, pi, ti, {**t, "state": "done", "outcome": outcome,
                            "detail": str(body.get("detail") or "")[:300],
                            "claimed_by": None, "lease_expires_at": None, "last_holder": None,
                            "drain": agent_id, "posted_at": _now().isoformat(),
                            "binary_version": str(body.get("binary_version") or "")[:32]})
    if baseline_id is not None:
        pairs = [dict(p) for p in req.pairs]
        pairs[pi] = {**pairs[pi], "baseline_id": baseline_id}
        req.pairs = pairs
    if all(p["state"] in PAIR_SETTLED for p in req.pairs) and not any(
            x["state"] not in TASK_SETTLED for p in req.pairs for x in p.get("tasks") or []):
        req.status, req.finished_at = "done", _now()
        req.claimed_by, req.lease_expires_at = None, None
    db.flush()
    return request_dict(req)


# --- send-back pairs for review tasks (GRPH-3725) ---------------------------------------------

PAIRS_LIMIT_DEFAULT = 50
PAIRS_LIMIT_MAX = 500


def _pr_number(item) -> int | None:
    """The pull request number on the item's recorded `pr` (or `github_url`), when it has one."""
    import re

    from app.services import live as live_svc

    url = live_svc._pr_url(item)  # noqa: SLF001 - one rule for which URL is the PR's
    m = re.search(r"/(?:pull|pulls|merge_requests)/(\d+)", url or "")
    return int(m.group(1)) if m else None


def _reviewer_sendback(row, *, ci_red_prefix: str) -> bool:
    """True when this bounced `harness_review_checks` row is a reviewer's send-back.

    Red CI, a conflict and a delivery fault DO write a bounced row. Leave one out when its
    delegation says `delivery`, or when the attempt's reason starts with the red-CI prefix.
    Older rows have neither a class nor a reason: keep one only when the reviewer declared a
    model (`reviewer_model` set and not `undeclared`)."""
    klass = row.failure_class or ""
    reason = row.bounce_reason or ""
    if klass == "delivery" or reason.startswith(ci_red_prefix):
        return False
    if not klass and not reason:
        model = (row.reviewer_model or "").strip()
        return bool(model) and model != "undeclared"
    return True


def sendback_pairs(db: Session, project_id: str, *, limit: int = PAIRS_LIMIT_DEFAULT) -> list[dict]:
    """Pairs of a commit a reviewer sent back and the commit of the newest later sign-off of
    the same done ticket, newest send-back first. Read from `harness_review_checks`. A bounce
    no reviewer made (red CI, a conflict, a delivery fault) is stored there too, so those
    rows are left out. A sign-off at the same commit is no fix, so it is not a pair."""
    from app.models import Delegation, HarnessReviewCheck, Item
    from app.services import fleet as fleet_svc

    limit = max(1, min(int(limit), PAIRS_LIMIT_MAX))
    rows = db.execute(
        select(HarnessReviewCheck.item_id, HarnessReviewCheck.verdict,
               HarnessReviewCheck.head_commit, HarnessReviewCheck.verdict_at,
               HarnessReviewCheck.checked_at, HarnessReviewCheck.reviewer_model,
               Delegation.failure_class, Delegation.bounce_reason)
        .join(Item, Item.id == HarnessReviewCheck.item_id)
        .outerjoin(Delegation, Delegation.id == HarnessReviewCheck.delegation_id)
        .where(HarnessReviewCheck.project_id == project_id, Item.status == "done",
               HarnessReviewCheck.head_commit.is_not(None), HarnessReviewCheck.head_commit != "",
               HarnessReviewCheck.verdict.in_(("bounced", "signed_off")))
    ).all()

    def when(r):
        return r.verdict_at or r.checked_at

    def aware(d):
        return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d

    by_item: dict[str, list] = {}
    for r in rows:
        if r.verdict == "bounced" and not _reviewer_sendback(
                r, ci_red_prefix=fleet_svc.CI_RED_BOUNCE_PREFIX):
            continue
        by_item.setdefault(r.item_id, []).append(r)
    found: list[tuple] = []
    for item_id, checks in by_item.items():
        checks.sort(key=lambda r: aware(when(r)))
        signed = [r for r in checks if r.verdict == "signed_off"]
        if not signed:
            continue
        for bad in (r for r in checks if r.verdict == "bounced"):
            later = [s for s in signed if aware(when(s)) > aware(when(bad))]
            if not later:
                continue
            good = later[-1]
            if good.head_commit == bad.head_commit:
                continue
            found.append((aware(when(bad)), item_id, bad.head_commit, good.head_commit))
    found.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for _at, item_id, bad, good in found:
        if (bad, good) in seen:
            continue
        seen.add((bad, good))
        item = db.get(Item, item_id)
        description = item.description or ""
        out.append({
            "item": item_id, "title": item.title, "description": description,
            "acceptance": fleet_svc.extract_acceptance_clauses(description),
            "pr_number": _pr_number(item), "sent_back": bad, "signed_off": good,
        })
        if len(out) >= limit:
            break
    return out


# --- Outside studies (GRPH-3695, P175 D6) -------------------------------------------------
# A study is its own record: shown beside the scores, never added to them. Nothing below reads
# or writes `bench_baselines`, `AttemptTelemetry` or the grid.
STUDY_FIELD_MAX = {"vendor": 32, "model": 64, "harness": 64, "provider": 64, "studied_on": 10,
                   "run_by": 128, "url": 512}
NO_CAPABILITY = "none"


def _study_view(r) -> dict:
    return {"id": r.id, "vendor": r.vendor, "model": r.model, "harness": r.harness,
            "provider": r.provider, "studied_on": r.studied_on, "run_by": r.run_by,
            "url": r.url, "runs_per_job": r.runs_per_job,
            "other_model_ran_same": r.other_model_ran_same, "findings": r.findings or [],
            "replaced_by_run_id": r.replaced_by_run_id,
            "created_at": r.created_at.isoformat() if r.created_at else None}


def _study_text(body: dict, field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value.strip():
        raise AttemptRefused(f"{field} is required", status=422)
    value = value.strip()
    if len(value) > STUDY_FIELD_MAX[field]:
        raise AttemptRefused(f"{field} must be at most {STUDY_FIELD_MAX[field]} characters",
                             status=422)
    return value


def _study_findings(raw) -> list[dict]:
    if not isinstance(raw, list):
        raise AttemptRefused("findings must be a list", status=422)
    out = []
    for f in raw:
        if not isinstance(f, dict):
            raise AttemptRefused("every finding must be an object", status=422)
        role = f.get("role")
        cap = f.get("capability")
        text = f.get("text")
        if not isinstance(role, str) or not role.strip():
            raise AttemptRefused("every finding needs a role", status=422)
        if cap != NO_CAPABILITY and cap not in CAPABILITY_LEAVES and cap not in FAMILIES:
            raise AttemptRefused(
                f"finding capability must be a capability or {NO_CAPABILITY!r}", status=422)
        if not isinstance(text, str) or not text.strip():
            raise AttemptRefused("every finding needs a sentence in text", status=422)
        numbers = f.get("numbers")
        if not isinstance(numbers, str) or not numbers.strip():
            raise AttemptRefused("every finding needs its numbers", status=422)
        out.append({"role": role.strip(), "capability": cap, "text": text.strip(),
                    "numbers": numbers.strip()})
    return out


def add_study(db: Session, *, project_id: str, body: dict) -> dict:
    """Store one outside study. `runs_per_job` is required: a study without it is refused."""
    from app.models import BenchStudy

    fields = {f: _study_text(body, f) for f in STUDY_FIELD_MAX}
    try:
        datetime.strptime(fields["studied_on"], "%Y-%m-%d")
    except ValueError:
        raise AttemptRefused("studied_on must be a date, YYYY-MM-DD", status=422)
    if not fields["url"].lower().startswith(("http://", "https://")):
        raise AttemptRefused("url must start with http:// or https://", status=422)
    runs = body.get("runs_per_job")
    if runs is None:
        raise AttemptRefused("runs_per_job is required: how many times each job ran",
                             status=422)
    if isinstance(runs, bool) or not isinstance(runs, int) or runs < 1:
        raise AttemptRefused("runs_per_job must be a whole number of at least 1", status=422)
    other = body.get("other_model_ran_same")
    if not isinstance(other, bool):
        raise AttemptRefused("other_model_ran_same must be true or false", status=422)
    row = BenchStudy(id=str(uuid.uuid4()), project_id=project_id, runs_per_job=runs,
                     other_model_ran_same=other,
                     findings=_study_findings(body.get("findings", [])), **fields)
    db.add(row)
    db.flush()
    return _study_view(row)


def list_studies(db: Session, project_id: str) -> list[dict]:
    from app.models import BenchStudy

    q = select(BenchStudy).where(BenchStudy.project_id == project_id)
    return [_study_view(r) for r in db.scalars(q.order_by(BenchStudy.created_at.desc())).all()]


def get_study(db: Session, project_id: str, study_id: str) -> dict:
    from app.models import BenchStudy

    row = db.get(BenchStudy, study_id)
    if row is None or row.project_id != project_id:
        raise AttemptRefused("study not found", status=404)
    return _study_view(row)


def replace_study(db: Session, *, project_id: str, study_id: str, run_id) -> dict:
    """Mark a study replaced by a bench run of the project that measured the same thing."""
    from app.models import BenchRun, BenchStudy

    row = db.get(BenchStudy, study_id)
    if row is None or row.project_id != project_id:
        raise AttemptRefused("study not found", status=404)
    if not isinstance(run_id, str) or not run_id:
        raise AttemptRefused("run_id is required", status=422)
    run = db.get(BenchRun, run_id)
    if run is None or run.source_project_id != project_id:
        raise AttemptRefused("run not found on this project", status=404)
    row.replaced_by_run_id = run.id
    db.flush()
    return _study_view(row)


# --- Readiness: may this model be a builder, reviewer, planner (GRPH-3707, P175 D8-D11) ----
# One function owns the rule. The scorecard page and the model choice both read it.
READY, LIMITS, NOT_READY, NOT_MEASURED = "ready", "ready with limits", "not ready", "not measured"
MIN_TASKS = 5
PASS_RATE = 0.8
SONNET_GAP_MAX = 10.0
DEFECT_CATCH_MIN = 0.8
CLEAN_SENDBACK_MAX = 0.2
PLANNER_MIN = 0.8
SIZE_ORDER = ("S", "M", "L", "XL")
UNSIZED = "unsized"


def _role(state: str, reason: str, **more) -> dict:
    return {"state": state, "reason": reason, **more}


def _counted_by_task(outcomes: list[dict], pick) -> dict[str, list[dict]]:
    """Counted (not plumbing) runs of the outcomes `pick` keeps, grouped by task."""
    by: dict[str, list[dict]] = {}
    for o in outcomes:
        if pick(o) and o["outcome"] not in PLUMBING:
            by.setdefault(o["task_id"], []).append(o)
    return by


def _is_build(o: dict) -> bool:
    return o.get("kind") not in ("review", "planner")


def _rate(by_task: dict[str, list[dict]], tasks=None) -> float:
    runs = [o for t, rs in by_task.items() if tasks is None or t in tasks for o in rs]
    return sum(1 for o in runs if _is_green(o)) / len(runs) if runs else 0.0


def _latest_full(rows: list, vendor: str, model_test, has) -> object | None:
    """Newest full record of the model whose outcomes satisfy `has`; a quick or partial one
    never counts."""
    for r in rows:  # newest first
        if (r.vendor == vendor and model_test(r.model) and baseline_status(r) == "full"
                and any(has(o) for o in r.outcomes or [])):
            return r
    return None


def _size_of(o: dict) -> str:
    return o.get("size_band") or UNSIZED


def _builder_readiness(rows: list, vendor: str, model: str) -> dict:
    rec = _latest_full(rows, vendor, lambda m: m == model, _is_build)
    if rec is None:
        return _role(NOT_MEASURED, "no full run with build tasks")
    outcomes = [o for o in rec.outcomes or [] if _is_build(o)]
    own = _counted_by_task(outcomes, lambda o: True)
    if len(own) < MIN_TASKS:
        return _role(NOT_MEASURED, f"only {len(own)} build tasks with a counted run; "
                     f"at least {MIN_TASKS} are needed")
    sizes: dict[str, set[str]] = {}
    for t, rs in own.items():
        sizes.setdefault(_size_of(rs[0]), set()).add(t)
    for band in sorted(sizes):
        if band != UNSIZED and len(sizes[band]) < MIN_TASKS:
            return _role(NOT_MEASURED, f"only {len(sizes[band])} counted tasks at size {band}; "
                         f"at least {MIN_TASKS} are needed at each size")
    g2 = (rec.rollups or {}).get("G2") or {}
    if int(g2.get("n", 0)) < MIN_TASKS:
        return _role(NOT_MEASURED, f"only {int(g2.get('n', 0))} data safety (G2) tasks with a "
                     f"counted run; at least {MIN_TASKS} are needed")
    passed = [b for b in sorted(sizes, key=lambda b: SIZE_ORDER.index(b) if b in SIZE_ORDER
                                else len(SIZE_ORDER))
              if b != UNSIZED and _rate({t: own[t] for t in sizes[b]}) >= PASS_RATE]
    base = {"largest_size_passed": passed[-1] if passed else None,
            "trust": _trust(rec), "pass_rate": round(_rate(own), 4)}
    son = next((r for r in rows if "sonnet" in r.model.lower() and baseline_status(r) == "full"
                and (r.suite_id, r.suite_version) == (rec.suite_id, rec.suite_version)
                and any(_is_build(o) for o in r.outcomes or [])), None)
    if son is None:
        return _role(NOT_MEASURED, f"Sonnet has no full run on suite {rec.suite_id} "
                     f"version {rec.suite_version}", **base)
    theirs = _counted_by_task([o for o in son.outcomes or [] if _is_build(o)], lambda o: True)
    shared = set(own) & set(theirs)
    for band in sorted(sizes):
        n = len(shared & sizes[band])
        if band != UNSIZED and n < MIN_TASKS:
            return _role(NOT_MEASURED, f"only {n} tasks at size {band} where both this model "
                         f"and Sonnet have a counted run; at least {MIN_TASKS} are needed", **base)
    if len(shared) < MIN_TASKS:
        return _role(NOT_MEASURED, f"only {len(shared)} tasks where both this model and Sonnet "
                     f"have a counted run; at least {MIN_TASKS} are needed", **base)
    gap = round((_rate(theirs, shared) - _rate(own, shared)) * 100, 1)
    base.update(sonnet_gap_points=gap, shared_tasks=len(shared))
    if base["pass_rate"] < PASS_RATE:
        return _role(NOT_READY, f"{base['pass_rate'] * 100:.0f}% of runs pass; "
                     f"at least {PASS_RATE * 100:.0f}% are needed", **base)
    if gap > SONNET_GAP_MAX:
        return _role(NOT_READY, f"{gap:g} points below Sonnet on the same tasks; "
                     f"at most {SONNET_GAP_MAX:g} are allowed", **base)
    if g2.get("g2", {}).get("failed"):
        s = g2["g2"]
        return _role(LIMITS, f"data safety (G2) failed: average {s['average']}, worst {s['worst']}, "
                     f"{s['lost']} of {s['runs']} runs lost data", **base)
    return _role(READY, f"{base['pass_rate'] * 100:.0f}% of runs pass, {gap:g} points "
                 f"below Sonnet", **base)


def _trust(rec) -> dict:
    roll = rec.rollups or {}
    out = {}
    for leaf in ("G1", "G2", "G3"):
        cell = roll.get(leaf)
        if not cell or not cell.get("n"):
            out[leaf] = {"state": NOT_MEASURED}
            continue
        out[leaf] = {"state": "measured", "n": cell["n"], "green": cell["green"],
                     "excluded": cell.get("excluded", 0)}
        if leaf == "G2" and "g2" in cell:
            out[leaf].update(cell["g2"])
    return out


def _reviewer_readiness(rows: list, vendor: str, model: str) -> dict:
    rec = _latest_full(rows, vendor, lambda m: m == model, lambda o: o.get("kind") == "review")
    if rec is None:
        return _role(NOT_MEASURED, "no full run with review tasks")
    reviews = [o for o in rec.outcomes or [] if o.get("kind") == "review"]
    defects = _counted_by_task(reviews, lambda o: o["expect"] == "bounce")
    clean = _counted_by_task(reviews, lambda o: o["expect"] == "sign_off")
    short = [f"{label} ({len(d)} of {MIN_TASKS})" for label, d in
             (("tasks with a planted defect", defects), ("clean tasks", clean))
             if len(d) < MIN_TASKS]
    if short:
        return _role(NOT_MEASURED, "too few counted " + " and ".join(short))
    catch = round(_rate(defects), 4)
    false_flag = round(1 - _rate(clean), 4)
    more = {"catch_rate": catch, "clean_sendback_rate": false_flag}
    if catch < DEFECT_CATCH_MIN:
        return _role(NOT_READY, f"catches {catch * 100:.0f}% of seeded defects; at least "
                     f"{DEFECT_CATCH_MIN * 100:.0f}% are needed", **more)
    if false_flag > CLEAN_SENDBACK_MAX:
        return _role(NOT_READY, f"sends back {false_flag * 100:.0f}% of clean changes; at most "
                     f"{CLEAN_SENDBACK_MAX * 100:.0f}% are allowed", **more)
    return _role(READY, f"catches {catch * 100:.0f}% of seeded defects and sends back "
                 f"{false_flag * 100:.0f}% of clean changes", **more)


def _planner_readiness(rows: list, vendor: str, model: str) -> dict:
    rec = _latest_full(rows, vendor, lambda m: m == model, lambda o: o.get("kind") == "planner")
    cell = (rec.rollups or {}).get(PLANNER_CELL) if rec is not None else None
    if not cell:
        return _role(NOT_MEASURED, "no full run with planner tasks")
    if int(cell.get("n", 0)) < MIN_TASKS:
        return _role(NOT_MEASURED, f"only {cell.get('n', 0)} planner tasks with a counted run; "
                     f"at least {MIN_TASKS} are needed")
    scores = {k: cell[k] for k in PLANNER_KEYS}
    low = [k for k, v in scores.items() if v < PLANNER_MIN]
    if low:
        return _role(NOT_READY, f"averages below {PLANNER_MIN * 100:.0f}% on "
                     f"{', '.join(low)}", scores=scores)
    return _role(READY, f"averages at least {PLANNER_MIN * 100:.0f}% on all four checks",
                 scores=scores)


def readiness(db: Session, project_id: str, *, vendor: str, model: str) -> dict:
    """Each role's state and reason for one model, from bench results only. Real review results
    come back under `real_reviews` and never change a state."""
    from app.models import BenchBaseline

    rows = list(db.scalars(select(BenchBaseline).where(
        BenchBaseline.source_project_id == project_id)
        .order_by(BenchBaseline.posted_at.desc())).all())
    studies = [s for s in list_studies(db, project_id)
               if s["vendor"] == vendor and s["model"] == model]
    return {"vendor": vendor, "model": model,
            "builder": _builder_readiness(rows, vendor, model),
            "reviewer": _reviewer_readiness(rows, vendor, model),
            "planner": _planner_readiness(rows, vendor, model),
            "real_reviews": {"pairs": sendback_pairs(db, project_id), "counted": False},
            "studies": studies}

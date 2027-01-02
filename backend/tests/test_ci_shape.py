"""The CI gate has to actually gate on everything CI runs.

`.github/workflows/ci.yml` ends in a single `ci` job whose only purpose is to give
branch protection one name to point at. That works exactly as long as every real job
is in its `needs` list — and a job that is missing from it does not fail, does not
warn, and does not show up anywhere a reviewer looks. It runs, it burns the minutes,
and its result is discarded. The green tick means less than it did and nothing says so.

This file is in the backend suite because the backend paths-filter already includes
`.github/workflows/ci.yml`, so any edit to the workflow runs it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
BACKEND_PYPROJECT = REPO / "backend" / "pyproject.toml"
sys.path.insert(0, str(REPO / "scripts"))
import fleet_shadow  # noqa: E402

# The gate itself, and the filter job the gate deliberately includes. Everything else
# defined in the workflow is a suite whose result has to reach the gate.
GATE = "ci"

# Jobs the gate must NOT cover, each for a stated reason. `security-scans` (GRPH-P57 D2) gates
# only the fleet merge into the release ref through its `scans_clean` attestation; in
# `ci.needs` it would block every feature PR at the forge. Named, so adding to this set is a
# visible decision rather than a quiet widening of the guard below.
# `fleet-shadow` (GRPH-2953) is an experiment: it runs GRPH-2952's cheaper fleet-only selection
# beside the full path and records disagreements and cost. In `ci.needs` its result would
# become a required verdict before any owner decided to change the gate.
NOT_GATED = {"security-scans", "fleet-shadow"}
SHADOW = "fleet-shadow"

# Jobs that are not suites: the filter, the gate, the pure-AST refusal ratchet and the
# scan/attestation job. Everything else installs something and runs tests, so everything
# else has to bound itself. Named, like NOT_GATED, so widening it is a visible decision —
# and a NEW job defaults to being a suite, which is the direction that fails safe.
NOT_SUITES = {"changes", "ci", "refusal-ratchet", "security-scans"}

# GitHub's own default is 360 minutes, and longer on a self-hosted runner. A bound at that
# ceiling is the default wearing a costume, so the guard refuses it: the incident this
# exists for (GRPH-1928) was a shard that sat in `pytest -q -n auto` for over two hours.
MAX_TIMEOUT_MINUTES = 60

# The window the per-test ceiling in `[tool.pytest.ini_options]` has to sit inside
# (GRPH-1934). A window and not the literal `300`, so retuning the ceiling stays a
# pyproject edit; both ends are measured rather than round numbers.
#   floor — `timeout = 0` is pytest-timeout's own "no ceiling", so it has to be refused as
#     hard as an absent key, and anything under a minute turns the suite's own documented
#     waits into red jobs: the heaviest FILE in tests/shard_weights.json is 29.33s of
#     measured setup+call, and the longest explicit wait in a test is a `time.sleep(30)`
#     inside a generated CHILD process.
#   ceiling — exclusive, and derived from the job bound this file already enforces. At or
#     above `MAX_TIMEOUT_MINUTES` the job-level `timeout-minutes` kills the shard first, so
#     the per-test ceiling can never fire: it names no test and leaves exactly the
#     unbounded hang GRPH-1928 was filed to remove, now wearing a configured-looking value.
MIN_PER_TEST_SECONDS = 60
MAX_PER_TEST_SECONDS = MAX_TIMEOUT_MINUTES * 60

# Backend jobs, keyed on their working directory rather than a job list so a NEW one defaults
# to being covered — the direction that fails safe. `BACKEND_SUITES` run pytest;
# `backend-packaging` installs the wheel and runs import checks, so it is held to the lock by
# the same guard without being asked to run a suite it does not have.
BACKEND_WORKDIR = "backend"
BACKEND_SUITES = {"backend-sqlite", "backend-postgres"}
BACKEND_INSTALLS = BACKEND_SUITES | {"backend-packaging"}
LOCK_WRITE = "lock_constraints.py write uv.lock"
LOCK_CHECK = "lock_constraints.py check uv.lock"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _backend_installs() -> dict[str, list[tuple[int, str]]]:
    """`{job: [(step index, run script)]}` for every job that pip-installs the backend."""
    out: dict[str, list[tuple[int, str]]] = {}
    for name, job in _workflow()["jobs"].items():
        defaults = (job.get("defaults") or {}).get("run") or {}
        if defaults.get("working-directory") != BACKEND_WORKDIR:
            continue
        steps = [(i, step.get("run") or "") for i, step in enumerate(job.get("steps", []))]
        if any("uv pip install" in run for _, run in steps):
            out[name] = steps
    return out


def test_every_backend_install_is_held_to_the_lock():
    """GRPH-1932: the test jobs floated while the shipped installs were held to uv.lock.

    Every backend suite job ran a bare `uv pip install -e ".[dev]"`, which resolves from
    pyproject's specifiers and never reads `backend/uv.lock`. Measured 2026-11-25: that
    install gave fastapi 0.165.0 / starlette 1.10.0, while the lock — what pip-audit scans,
    what `backend/Dockerfile` installs and what a deploy runs — pins 0.139.2 / 1.3.1. The one
    job that did install under the lock ran no pytest. So `suite_green` attested a dependency
    set no deployment runs and nothing said so: a regression at the pinned versions shipped
    untested, and a red suite could arrive from an upstream release with no commit here. Two
    absences reading as a clean result, which is why the fix is a gate and not a comment.

    GRPH-1615 faced the same fork on the install side and chose to hold the install to the
    lock rather than move the scan. This is that decision on the test side, enforced with the
    same three moves: `lock_constraints.py write` → `uv pip install -c` → `check`.

    Sabotage: drop `-c` from a backend `uv pip install`; drop a `write` or `check` step;
    point `-c` at a path no step wrote; move `check` above the install; drop the pytest step
    from a suite job; or add a backend job that installs without any of it.
    """
    jobs = _backend_installs()
    assert jobs, f"no job pip-installs under {BACKEND_WORKDIR}/ — this guard asserts nothing"
    # Named, so a job losing `working-directory: backend` fails here instead of silently
    # leaving the selector and taking the guard's coverage with it.
    missing = sorted(BACKEND_INSTALLS - set(jobs))
    assert not missing, f"no longer selected as a backend install job: {missing}"

    for name, steps in sorted(jobs.items()):
        installs = [(i, run) for i, run in steps if "uv pip install" in run]
        wrote = [(i, run) for i, run in steps if LOCK_WRITE in run]
        checked = [(i, run) for i, run in steps if LOCK_CHECK in run]

        assert wrote, (
            f"{name}: no step runs `{LOCK_WRITE}`, so nothing derives pip constraints from the "
            "lock and the install resolves from pyproject's specifiers (GRPH-1932).")
        assert checked, (
            f"{name}: nothing runs `{LOCK_CHECK}`, so the install is pointed at the lock but "
            "never held to it — a version that disagreed would pass unnoticed (GRPH-1615).")
        assert wrote[0][0] < checked[0][0], f"{name}: `{LOCK_CHECK}` runs before the write"

        for i, run in installs:
            assert " -c " in run, (
                f"{name} step {i} installs with no `-c` constraints: {run.strip()!r}. It "
                "resolves from pyproject's specifiers and floats on every upstream release, so "
                "the suite attests a dependency set no deployment runs (GRPH-1932).")
            # The path `-c` names must be the path the `write` step produced, or the install is
            # constrained by a stale file that happens to still exist.
            arg = run.split(" -c ", 1)[1].strip()
            assert arg and arg in wrote[0][1], (
                f"{name} step {i} constrains from {arg!r}, which its `{LOCK_WRITE}` step does "
                f"not write: {wrote[0][1].strip()!r}")
            assert wrote[0][0] < i, f"{name}: step {i} installs before the constraints are written"

        assert installs[-1][0] < checked[0][0], (
            f"{name}: `{LOCK_CHECK}` runs before the install it is supposed to check, so it "
            "attests an empty venv and passes whatever the install then does.")

        if name in BACKEND_SUITES:
            # Without this the job could hold a venv to the lock, run nothing in it, and still
            # report green — the same absence the item exists to remove, one level up.
            suite = [i for i, run in steps if "pytest" in run]
            assert suite and suite[-1] > checked[0][0], (
                f"{name} runs no pytest after `{LOCK_CHECK}`, so it proves the venv matches the "
                "lock and attests nothing about the suite that ran in it.")


def test_every_suite_job_bounds_itself():
    """GRPH-1928: a hung pytest held a drain for hours because no job set a timeout.

    CI run 45505794524 (PR #2272) left `Backend tests (Postgres + pgvector) (1/3)` in
    `pytest -q -n auto` from 22:59Z until a person cancelled it at 01:14Z. The other two
    shards had finished in minutes. Nothing in the workflow bounded the job, so the only
    limit was GitHub's default, and the drain read the whole wait as
    `review_waits_on_ci ... in_progress` — neither red nor green, just still going.

    Each job's number is ~2x its measured duration with the measurement in a comment; this
    guard is what keeps a new suite job from arriving without one.

    Sabotage: delete `timeout-minutes` from any suite job, or set one to 360.
    """
    jobs = _workflow()["jobs"]
    suites = set(jobs) - NOT_SUITES
    assert suites, "no suite jobs left — this guard would assert nothing"
    # An exemption that names a job that no longer exists hides a rename.
    assert NOT_SUITES <= set(jobs), f"NOT_SUITES names missing job(s): {sorted(NOT_SUITES - set(jobs))}"

    unbounded = sorted(n for n in suites if not jobs[n].get("timeout-minutes"))
    assert not unbounded, (
        f"job(s) {unbounded} run tests with no `timeout-minutes`, so a hang is bounded only "
        f"by GitHub's 360-minute default (longer on a self-hosted runner) and the drain waits "
        f"the whole time (GRPH-1928). Set one at ~2x the job's measured duration and cite "
        f"the measurement in a comment."
    )
    oversized = sorted(
        (n, jobs[n]["timeout-minutes"]) for n in suites
        if not isinstance(jobs[n]["timeout-minutes"], int)
        or not 1 <= jobs[n]["timeout-minutes"] <= MAX_TIMEOUT_MINUTES
    )
    assert not oversized, (
        f"job(s) {oversized} are bounded by something that is not an integer minute count in "
        f"1..{MAX_TIMEOUT_MINUTES}. A bound at GitHub's own 360-minute default is no bound."
    )


def test_the_per_test_ceiling_is_still_configured():
    """GRPH-1934: deleting `timeout = 300` left the whole backend suite green.

    GRPH-1928 delivered two layers of bound and only the job-level one got a guard. The
    per-test ceiling lives in `[tool.pytest.ini_options]`, and nothing read it: two
    reviewers on separate seats deleted it at head 864f1256 and measured 126 and 459 tests
    still passing at rc=0, the second across every backend test file that reads the workflow
    or a pyproject — not a selection that happened to miss a guard, because there was none.

    The silence is the trap. pytest-timeout stays installed (a dev extra, pinned 2.4.0 by
    the lock), so pytest does not even warn `Unknown config option: timeout`. The plugin
    loads, the suite goes fully green, and a hang has regained exactly the unbounded
    behaviour GRPH-1928 was filed to remove — an absence reading as a clean result, which
    is why this is a gate and not a comment. The mechanism itself is live when configured:
    at the same head a scratch test sleeping five seconds under `-o timeout=2` ended at
    3.10s with `Failed: Timeout (>2.0s) from pytest-timeout.` and named the stuck test.

    The fleet distribution's own ceiling in fleet/pyproject.toml is asserted in
    fleet/tests/test_packaging.py, not here: the `backend` paths-filter in
    .github/workflows/ci.yml does not include fleet/pyproject.toml, so a fleet-only PR that
    deleted it would never run this file and the guard would be silent about the one change
    it exists for.

    Sabotage: delete `timeout = 300` from backend/pyproject.toml; set it to 0; set it to
    7200; quote it (`timeout = "300"`).
    """
    assert BACKEND_PYPROJECT.exists(), f"{BACKEND_PYPROJECT} is gone — this guard read nothing"
    ini = _toml(BACKEND_PYPROJECT).get("tool", {}).get("pytest", {}).get("ini_options")
    assert ini, (
        "backend/pyproject.toml has no [tool.pytest.ini_options], so the per-test ceiling "
        "is gone with it (GRPH-1934)."
    )

    timeout = ini.get("timeout")
    assert timeout is not None, (
        "backend/pyproject.toml's [tool.pytest.ini_options] sets no `timeout`, so there is no "
        "per-test ceiling: a hung test is bounded only by the job-level `timeout-minutes`, "
        "which kills the whole shard and names no test (GRPH-1934). pytest-timeout is still "
        "installed, so pytest warns about nothing and the suite stays green without it."
    )
    assert isinstance(timeout, int) and MIN_PER_TEST_SECONDS <= timeout < MAX_PER_TEST_SECONDS, (
        f"backend/pyproject.toml sets timeout = {timeout!r}, which is not an integer second "
        f"count in {MIN_PER_TEST_SECONDS}..<{MAX_PER_TEST_SECONDS}. 0 is pytest-timeout's own "
        "no-ceiling; at or above the job-level `timeout-minutes` the job dies first and names "
        "no test (see MIN_PER_TEST_SECONDS / MAX_PER_TEST_SECONDS)."
    )


def test_backend_shard_jobs_keep_the_pytest_bound_on_the_step():
    """GRPH-2757: a 15-minute job bound cancelled shards during checkout.

    actions/checkout has taken 9-15 minutes on the self-hosted runner and setup-uv has
    hit its download timeout, so the job died before pytest started and named no test
    (GRPH-2734). The 15-minute bound stays on the pytest step. The job ceiling is 30 so
    checkout and setup fit under it. The watchdog offsets still fire first. No retry.

    Sabotage: delete `timeout-minutes` from either `pytest (this shard)` step, or set
    either job's `timeout-minutes` back to 15.
    """
    jobs = _workflow()["jobs"]
    for name in ("backend-sqlite", "backend-postgres"):
        job = jobs[name]
        assert job["timeout-minutes"] == 30, name
        steps = [s for s in job["steps"] if s.get("name") == "pytest (this shard)"]
        assert len(steps) == 1, (name, [s.get("name") for s in job["steps"]])
        step = steps[0]
        assert step.get("timeout-minutes") == 15, step
        assert "uses" not in step, step
        offsets = step["run"].split("stackdump_watchdog.sh", 1)[1].split()[0]
        assert all(int(s) < step["timeout-minutes"] * 60 for s in offsets.split(",")), (
            name, offsets)
        assert not any(a.startswith("--reruns") for a in step["run"].split()), step["run"]


SETUP_UV = "astral-sh/setup-uv"

# The one accepted way to turn the Actions cache on: only where the runner is GitHub's.
# One spelling, compared whole, so `... || true` or `${{ always() }}` cannot pass as a
# condition; a second legitimate form is an edit here, where it is visible.
HOSTED_ONLY = "${{ runner.environment == 'github-hosted' }}"


def _setup_uv_steps() -> list[tuple[str, dict, dict]]:
    """`(job name, job, step)` for every setup-uv step in the workflow."""
    return [
        (name, job, step)
        for name, job in _workflow()["jobs"].items()
        for step in job.get("steps", [])
        if str(step.get("uses") or "").split("@")[0] == SETUP_UV
    ]


def _is_self_hosted(job: dict) -> bool:
    runs_on = job.get("runs-on")
    labels = runs_on if isinstance(runs_on, list) else [runs_on]
    return "self-hosted" in labels


def _uploads_from_any_runner(step: dict) -> str | None:
    """Why this setup-uv step's `enable-cache` is not gated on the runner, or None.

    Read against setup-uv's own parsing at the v5 tag (src/utils/inputs.ts): `auto`, the
    default, means GitHub-hosted only; anything else is on exactly when it is `true`.
    """
    with_ = step.get("with") or {}
    if "enable-cache" not in with_:
        return None
    value = with_["enable-cache"]
    if value is False or value in ("false", "auto"):
        return None
    if isinstance(value, str) and " ".join(value.split()) == HOSTED_ONLY:
        return None
    if value is True or str(value).strip().lower() == "true":
        return "`enable-cache: true` uploads from every runner"
    return f"`enable-cache: {value}` is not `false`, `auto` or `{HOSTED_ONLY}`"


def test_no_setup_uv_step_enables_the_actions_cache_unconditionally():
    """GRPH-2823: a cache upload cancelled a wheel job whose work had all passed.

    Run 51504058142, `Backend wheel installs (non-editable)` on ms-s1-ubt-ci-4: every work
    step passed, then `Post Run astral-sh/setup-uv@v5` uploaded the uv cache to the Actions
    cache at 0.1 MB/s until the job's 10-minute bound cancelled it at 96% — red, with no
    failing step, on a pull request that touched only fleet/. The same post step took
    459-587s in successful backend jobs on those runners (runs 51510723251, 51507920477,
    51509416947), about 60% of each job. Five jobs set `enable-cache: true`, and all five
    run on self-hosted runners, which keep uv's cache on their own disk.

    Sabotage: set any setup-uv step's `enable-cache` back to `true`, or to
    `${{ runner.environment == 'github-hosted' || true }}`.
    """
    steps = _setup_uv_steps()
    assert steps, f"no `{SETUP_UV}` step in {WORKFLOW} — this guard read nothing"
    gated = [name for name, _, step in steps if "enable-cache" in (step.get("with") or {})]
    assert gated, "no setup-uv step sets `enable-cache` — this guard would assert nothing"

    offenders = sorted(
        (name, why) for name, _, step in steps if (why := _uploads_from_any_runner(step))
    )
    assert not offenders, (
        f"setup-uv step(s) {offenders} enable the Actions cache whatever the runner is. On "
        f"a self-hosted runner the post step then uploads uv's cache on every job (459-587s "
        f"measured, GRPH-2823) and can run the job into its bound after the work passed. "
        f"Use `enable-cache: {HOSTED_ONLY}`."
    )


@pytest.mark.parametrize(
    ("with_", "refused"),
    [
        ({"enable-cache": True}, True),
        ({"enable-cache": "true"}, True),
        ({"enable-cache": "True"}, True),
        ({"enable-cache": "${{ true }}"}, True),
        ({"enable-cache": "${{ always() }}"}, True),
        ({"enable-cache": "${{ runner.environment == 'github-hosted' || true }}"}, True),
        ({"enable-cache": "${{ runner.environment != 'github-hosted' }}"}, True),
        ({"enable-cache": HOSTED_ONLY}, False),
        ({"enable-cache": "${{  runner.environment == 'github-hosted'  }}"}, False),
        ({"enable-cache": False}, False),
        ({"enable-cache": "false"}, False),
        ({"enable-cache": "auto"}, False),
        ({}, False),
        (None, False),
    ],
)
def test_the_actions_cache_guard_tells_a_gate_from_a_switch(with_, refused):
    """GRPH-2823: the guard above only holds if it can tell `true` from a real condition.

    The workflow has one honest shape today, so the reading of every other shape is pinned
    here rather than by editing ci.yml: a literal or quoted `true`, an expression that is
    always true, the condition with `|| true` appended and the condition inverted are all
    refused; absent, `false`, `auto` and the one accepted expression are not.
    """
    step = {"uses": f"{SETUP_UV}@v5"}
    if with_ is not None:
        step["with"] = with_
    assert bool(_uploads_from_any_runner(step)) is refused, _uploads_from_any_runner(step)


def test_self_hosted_suites_keep_uv_cache_out_of_the_runner_temp_dir():
    """GRPH-2823: with the upload off, setup-uv@v5 still points uv at a per-job directory.

    At the v5 tag `setCacheDir(cacheLocalPath)` runs whether or not the Actions cache is
    enabled, and `cache-local-path` defaults to `$RUNNER_TEMP/setup-uv-cache`
    (src/setup-uv.ts, src/utils/inputs.ts, read 2026-12-24). The runner empties RUNNER_TEMP
    for every job. So a self-hosted suite that only gates `enable-cache` trades a slow
    upload for a full dependency download on every job, on the runners whose network was
    the problem. `cache-local-path` has to name a directory that outlives the job.

    `security-scans` is exempt with the rest of NOT_SUITES: it installs two scanners and
    this item did not measure it.

    Sabotage: delete `cache-local-path` from any of the five steps, or set it to
    `${{ runner.temp }}/uv`.
    """
    checked, offenders = [], []
    for name, job, step in _setup_uv_steps():
        if name in NOT_SUITES or not _is_self_hosted(job):
            continue
        checked.append(name)
        path = (step.get("with") or {}).get("cache-local-path")
        if not isinstance(path, str) or not path.strip():
            offenders.append((name, "no `cache-local-path`"))
        elif re.search(r"te?mp", path, re.IGNORECASE):
            offenders.append((name, f"`cache-local-path: {path}` is a temp directory"))
    assert checked, "no self-hosted suite job runs setup-uv — this guard would assert nothing"
    assert not offenders, (
        f"self-hosted suite job(s) {offenders}: setup-uv@v5 then sets UV_CACHE_DIR inside "
        f"RUNNER_TEMP, which the runner empties for every job, so each job downloads every "
        f"dependency again (GRPH-2823). Set `cache-local-path: ~/.cache/uv`."
    )


PNPM_SETUP = "pnpm/action-setup"

# One spelling per value, compared whole (as HOSTED_ONLY above): dest under the job's own
# runner.temp, store under the runner's own tool cache. A second legitimate form is an edit
# here, where it is visible.
PNPM_DEST = "${{ runner.temp }}/setup-pnpm"
# The store is exported from a step, never job-level env: the runner context is not
# available in jobs.<job_id>.env, and GitHub rejects the whole workflow for it — run
# 52472422284 failed with no job started and no failed check in the rollup.
PNPM_STORE_EXPORT = 'echo "NPM_CONFIG_STORE_DIR=$RUNNER_TOOL_CACHE/pnpm-store" >> "$GITHUB_ENV"'


def _pnpm_setup_steps() -> list[tuple[str, str, dict, dict]]:
    """`(workflow file, job name, job, step)` for every pnpm/action-setup step in any workflow."""
    out = []
    for path in sorted((REPO / ".github" / "workflows").glob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for name, job in (doc.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if str(step.get("uses") or "").split("@")[0] == PNPM_SETUP:
                    out.append((path.name, name, job, step))
    return out


def _pnpm_setup_problem(job: dict, step: dict) -> str | None:
    """Why this pnpm setup would touch a folder another runner on the host uses, or None."""
    dest = (step.get("with") or {}).get("dest")
    if dest != PNPM_DEST:
        return f"`dest: {dest}` is not `{PNPM_DEST}`"
    if "NPM_CONFIG_STORE_DIR" in (job.get("env") or {}):
        return ("NPM_CONFIG_STORE_DIR in job-level env: the runner context is unavailable "
                "there, so GitHub rejects the whole workflow (run 52472422284)")
    steps = job.get("steps") or []
    for earlier in steps[:steps.index(step)]:
        if PNPM_STORE_EXPORT in (earlier.get("run") or ""):
            return None
    return f"no step before the setup runs `{PNPM_STORE_EXPORT}`"


def test_every_pnpm_setup_installs_into_a_folder_only_its_job_uses():
    """GRPH-3313: concurrent setups deleted the shared ~/setup-pnpm out from under each other.

    pnpm/action-setup@v4 installs into ~/setup-pnpm unless `dest` is set, and starts by
    deleting that folder (`rm(dest, {recursive: true, force: true})` in its
    src/install-pnpm/run.ts). Every runner on a host is the same user, so three runs on
    2026-12-29 lost pnpm to a neighbour's setup: `Cannot find module .../pnpm/dist/worker.js`,
    ENOTEMPTY, and a frontend test's `spawnSync pnpm ENOENT` while another runner's setup
    ran (run 52468890836). PNPM_HOME defaults to dest, so the package store lived there too
    and every setup wiped it ("reused 0, downloaded 189").

    dest must be under runner.temp, which belongs to one job; the store must be under
    runner.tool_cache, which belongs to one runner and outlives the job — outside dest, so
    no setup deletes it, and one per runner rather than shared across the host. The store
    is exported by a step before the setup ($RUNNER_TOOL_CACHE is a default env var):
    job-level env cannot use the runner context at all — GitHub rejects the whole workflow
    file, no job starts, and no check names a test. That is how this item's first attempt
    reddened CI (run 52472422284).

    Sabotage: remove `dest` from either pnpm/action-setup step in ci.yml, point it back at
    ~/setup-pnpm, delete the store-export step from either job, or move NPM_CONFIG_STORE_DIR
    back into job-level env.
    """
    steps = _pnpm_setup_steps()
    assert steps, f"no `{PNPM_SETUP}` step in any workflow — this guard read nothing"
    offenders = [(f, name, why) for f, name, job, step in steps
                 if (why := _pnpm_setup_problem(job, step))]
    assert not offenders, (
        f"pnpm setup step(s) {offenders}: the default dest ~/setup-pnpm is shared by every "
        f"runner on the host and each setup deletes it, and the default store lives inside "
        f"it (GRPH-3313). Use `dest: {PNPM_DEST}` and a step before it running "
        f"`{PNPM_STORE_EXPORT}`."
    )


def _store_export_step(run: str = PNPM_STORE_EXPORT) -> dict:
    return {"name": "Per-runner pnpm store", "run": run}


@pytest.mark.parametrize(
    ("with_", "before", "after", "env", "refused"),
    [
        # The one accepted shape: per-job dest, store exported before the setup.
        ({"dest": PNPM_DEST}, [_store_export_step()], [], {}, False),
        # dest: absent, the shared default, runner.temp itself (the action would delete the
        # job's whole temp dir), the persistent tool cache.
        ({}, [_store_export_step()], [], {}, True),
        ({"dest": "~/setup-pnpm"}, [_store_export_step()], [], {}, True),
        ({"dest": "${{ runner.temp }}"}, [_store_export_step()], [], {}, True),
        ({"dest": "${{ runner.tool_cache }}/setup-pnpm"}, [_store_export_step()], [], {}, True),
        # store: no export at all, an export only after the setup, a store in the per-job
        # temp dir (wiped every job, so never warm), the old store inside the shared folder,
        # and an export into GITHUB_PATH (PATH, not env — pnpm never reads it).
        ({"dest": PNPM_DEST}, [], [], {}, True),
        ({"dest": PNPM_DEST}, [], [_store_export_step()], {}, True),
        ({"dest": PNPM_DEST},
         [_store_export_step('echo "NPM_CONFIG_STORE_DIR=$RUNNER_TEMP/pnpm-store" >> "$GITHUB_ENV"')],
         [], {}, True),
        ({"dest": PNPM_DEST},
         [_store_export_step('echo "NPM_CONFIG_STORE_DIR=$HOME/setup-pnpm/store" >> "$GITHUB_ENV"')],
         [], {}, True),
        ({"dest": PNPM_DEST},
         [_store_export_step('echo "NPM_CONFIG_STORE_DIR=$RUNNER_TOOL_CACHE/pnpm-store" >> "$GITHUB_PATH"')],
         [], {}, True),
        # job-level env: the shape that reddened CI, refused even with the export present.
        ({"dest": PNPM_DEST}, [_store_export_step()], [],
         {"NPM_CONFIG_STORE_DIR": "${{ runner.tool_cache }}/pnpm-store"}, True),
    ],
)
def test_the_pnpm_setup_guard_tells_a_private_folder_from_a_shared_one(with_, before, after, env, refused):
    """The workflows have one honest shape today, so every other shape is pinned here rather
    than by editing ci.yml: a wrong or absent dest, a missing or late store export, a store
    that is per-job or shared, an export to the wrong file, and the job-level env that
    GitHub rejects outright are all refused; the one accepted shape is not.
    """
    step = {"uses": f"{PNPM_SETUP}@v4", "with": with_}
    job = {"env": env, "steps": [*before, step, *after]}
    assert bool(_pnpm_setup_problem(job, step)) is refused, _pnpm_setup_problem(job, step)


def test_no_job_level_env_uses_the_runner_context():
    """GitHub rejects a workflow whose job-level env references the runner context.

    jobs.<job_id>.env allows github, needs, strategy, matrix, vars, secrets, inputs — not
    runner (docs.github.com, 'Context availability'); workflow-level env allows even less.
    The rejection is of the whole workflow file: no job starts, the run's conclusion is
    failure, and the checks rollup holds no failed check to name a test from. That is
    exactly how GRPH-3313's first attempt reddened CI (run 52472422284):
    `NPM_CONFIG_STORE_DIR: ${{ runner.tool_cache }}/pnpm-store` in two jobs' env. Step-level
    env may use runner, and a step can export from the default RUNNER_* env vars via
    GITHUB_ENV — which is what the pnpm store now does.

    Sabotage: add `FOO: ${{ runner.os }}` to any job's env in any workflow file.
    """
    offenders = []
    for path in sorted((REPO / ".github" / "workflows").glob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        scopes = [("<workflow>", doc.get("env") or {})]
        scopes += [(name, job.get("env") or {}) for name, job in (doc.get("jobs") or {}).items()]
        for where, env in scopes:
            for key, value in env.items():
                if isinstance(value, str) and re.search(r"\$\{\{[^}]*\brunner\.", value):
                    offenders.append((path.name, where, key, value))
    assert not offenders, (
        f"job/workflow-level env using the runner context: {offenders}. GitHub rejects the "
        f"whole workflow for it — no job runs and no check names a test (run 52472422284). "
        f"Move the value into step-level env, or export it from a step via $RUNNER_* and "
        f"GITHUB_ENV."
    )


def _runs_pytest(run: str) -> bool:
    """Whether a `run` script invokes pytest, not merely names it in a comment."""
    return any(re.search(r"(-m\s+|^\s*|[/\s])pytest(\s|$)", line.split("#", 1)[0])
               for line in run.splitlines())


def _temp_dir_problem(job: dict, step_index: int, root: Path) -> str | None:
    """Why the step at `step_index` would not run with its own temp directory, or None.

    Runs every earlier step that writes TMPDIR to `$GITHUB_ENV`, the way the runner does,
    and reads back what the pytest step would inherit. Run, not matched as text, so a step
    that names the directory and never makes it is caught: `tempfile` skips a TMPDIR that
    does not exist and goes back to /tmp without a word.
    """
    runner_temp, github_env = root / "_temp", root / "github_env"
    runner_temp.mkdir(parents=True)
    github_env.touch()
    steps = job["steps"]
    for step in steps[:step_index]:
        run = step.get("run") or ""
        if "TMPDIR" not in run or "GITHUB_ENV" not in run:
            continue
        if "if" in step or step.get("continue-on-error"):
            return "the step that sets TMPDIR can be skipped or fail without failing the job"
        subprocess.run(
            ["bash", "-e", "-c", run], check=True, cwd=root, timeout=30,
            env={"PATH": os.environ["PATH"], "RUNNER_TEMP": str(runner_temp),
                 "GITHUB_ENV": str(github_env)})
    # A step's own TMPDIR wins over GITHUB_ENV, and one set in its script wins over both.
    step = steps[step_index]
    if "TMPDIR" in (step.get("env") or {}) or "TMPDIR" in step["run"]:
        return "the pytest step sets TMPDIR itself, over the job's"
    if "--basetemp" in step["run"]:
        return "the pytest step passes --basetemp, which TMPDIR does not move"
    values = [line.split("=", 1)[1] for line in github_env.read_text().splitlines()
              if line.startswith("TMPDIR=")]
    if not values:
        return "no earlier step sets TMPDIR"
    tmpdir = Path(values[-1])
    if runner_temp not in tmpdir.parents:
        return f"TMPDIR={tmpdir} is not a directory under RUNNER_TEMP"
    if not tmpdir.is_dir():
        return f"TMPDIR={tmpdir} is never created, so tempfile falls back to /tmp"
    return None


@pytest.mark.skipif(shutil.which("bash") is None, reason="the steps are bash scripts")
def test_every_pytest_step_has_a_temp_dir_no_other_job_shares(tmp_path):
    """GRPH-2956: parallel jobs on one self-hosted host must not share pytest's basetemp.

    Every runner on a host is the same user, so without a TMPDIR each job's pytest wrote to
    `/tmp/pytest-of-<user>/pytest-N` on one RAM-backed /tmp. Four runs on 2026-12-24 went red
    on it, with ENOSPC or `could not create numbered dir`, none of them a defect in the
    change under test. Every job is read, so a new one that runs pytest is held too.

    Sabotage: delete the temp-directory step from any job, drop its `mkdir`, point it at
    `/tmp`, or move it below the pytest step.
    """
    checked, offenders = [], []
    for name, job in _workflow()["jobs"].items():
        for i, step in enumerate(job.get("steps", [])):
            if not _runs_pytest(step.get("run") or ""):
                continue
            checked.append(name)
            problem = _temp_dir_problem(job, i, tmp_path / f"{name}-{i}")
            if problem:
                offenders.append((name, problem))
    assert BACKEND_SUITES | {"fleet", "cli-tests"} | set(WINDOWS_JOBS) <= set(checked), (
        f"only {checked} were read as running pytest — this guard would miss the rest"
    )
    assert not offenders, (
        f"pytest job(s) {offenders}. Without its own TMPDIR under RUNNER_TEMP a job writes "
        f"to the host's /tmp, which every runner there shares (GRPH-2956)."
    )


def test_the_wheel_job_keeps_its_bounds_on_the_work():
    """GRPH-2823: a 10-minute job bound cancelled the wheel job after its work passed.

    Job 159170490094 (run 51504058142) started 04:10:40 and was cancelled 04:20:40 with
    every work step green: the one bound also timed checkout, setup-uv and setup-uv's post
    step. The GRPH-2757 treatment, as on the backend shards: the 10-minute bound is on the
    install, each other `run` step has its own, and the job ceiling is 30 so a checkout at
    its measured worst (9-15 minutes on these runners, GRPH-2734) still leaves the install
    its whole bound.

    Sabotage: set the job's `timeout-minutes` back to 10, or delete `timeout-minutes` from
    any `run` step of `backend-packaging`.
    """
    job = _workflow()["jobs"]["backend-packaging"]
    assert job["timeout-minutes"] == 30, job["timeout-minutes"]

    work = [s for s in job["steps"] if "run" in s]
    assert work, "backend-packaging has no `run` step — this guard would assert nothing"
    unbounded = [s.get("name") or s["run"].splitlines()[0] for s in work
                 if not isinstance(s.get("timeout-minutes"), int)]
    assert not unbounded, (
        f"backend-packaging step(s) {unbounded} have no `timeout-minutes`, so a hang there "
        f"is bounded only by the job ceiling, which also times checkout and setup "
        f"(GRPH-2823)."
    )

    installs = [s for s in work if "uv pip install ." in s["run"]]
    assert len(installs) == 1, [s["run"] for s in installs]
    assert installs[0]["timeout-minutes"] == 10, installs[0]
    longest = max(s["timeout-minutes"] for s in work)
    assert longest == installs[0]["timeout-minutes"], (
        f"a backend-packaging step is bounded at {longest} minutes, longer than the install")
    # 15 is the longest checkout measured on these runners (GRPH-2734).
    assert job["timeout-minutes"] - longest >= 15, (job["timeout-minutes"], longest)


def test_only_the_disposable_postgres_service_silences_checkpoint_records(tmp_path):
    """GRPH-3039: FILE_COPY produced 600 checkpoint lines per 100 template copies.

    Exercise the real step against a stand-in for the service container. The
    initdb setting alone cannot prove that the running server honored it.
    """
    jobs = _workflow()["jobs"]
    overrides = {
        (name, key): service["env"]["POSTGRES_INITDB_ARGS"]
        for name, job in jobs.items()
        for key, service in job.get("services", {}).items()
        if "log_checkpoints" in service.get("env", {}).get("POSTGRES_INITDB_ARGS", "")
    }
    assert overrides == {("backend-postgres", "db"): "--set=log_checkpoints=off"}

    steps = jobs["backend-postgres"]["steps"]
    suite = next(i for i, step in enumerate(steps) if "-m pytest" in step.get("run", ""))
    probes = [s for s in steps[:suite] if "SHOW log_checkpoints" in s.get("run", "")]
    assert len(probes) == 1, "check the effective setting before pytest"
    probe = probes[0]
    assert "if" not in probe and not probe.get("continue-on-error")
    assert probe["env"]["DB_CONTAINER"] == "${{ job.services.db.id }}"

    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > "$TRACE"\nprintf "%s\\n" "$ANSWER"\nexit "$CODE"\n')
    docker.chmod(0o755)
    for answer, code in (("off", 0), ("on", 0), ("", 0), ("off", 1)):
        trace = tmp_path / f"query-{answer}-{code}"
        env = {"PATH": str(tmp_path), "TRACE": str(trace), "DB_CONTAINER": "job-db",
               "ANSWER": answer, "CODE": str(code)}
        result = subprocess.run(["/bin/bash", "-e", "-c", probe["run"]], env=env,
                                capture_output=True, text=True, timeout=10)
        args = trace.read_text().splitlines()
        assert args[:3] == ["exec", "job-db", "psql"]
        assert args[-2:] == ["-c", "SHOW log_checkpoints"]
        assert (result.returncode == 0) == (answer == "off" and code == 0), result


def test_the_postgres_shards_let_idle_workers_take_a_held_workers_queue():
    """GRPH-2033: one held worker stalled a Postgres shard at 94% until the job bound.

    Run 48500483335, `Backend tests (Postgres + pgvector) (2/3)`, printed 94% and then
    nothing for the three minutes before `timeout-minutes` cancelled it, with no FAILED
    line. xdist's default `--dist load` gives each worker its tests in chunks and never
    moves them, so the tests queued behind one slow or wedged test wait for it while every
    other worker is idle. Measured on the locked pytest-xdist (3.8.0), 3000 10-ms tests with
    one parked 40s, `-n 4`: `load` stops at 94.4% with 167 tests queued on the parked
    test's worker; `worksteal` reaches 99.9% and leaves 1.

    This pins the scheduler and that the change is only the scheduler: the worker count and
    the job bound are what they were, and the step has no retry.

    Sabotage: drop `--dist worksteal` from the backend-postgres pytest step, or set it to
    `--dist load`.
    """
    job = _workflow()["jobs"]["backend-postgres"]
    runs = [s["run"] for s in job["steps"] if "-m pytest" in (s.get("run") or "")]
    assert len(runs) == 1, f"backend-postgres runs pytest in {len(runs)} steps, expected one"
    args = runs[0].split()
    assert "--dist" in args and args[args.index("--dist") + 1] == "worksteal", (
        f"backend-postgres runs `{runs[0]}`: without `--dist worksteal` the tests queued "
        "behind one held test wait for it while the other workers idle (GRPH-2033)."
    )
    # Only the scheduler changed. Four workers, no rerun plugin flag. GRPH-2757: the
    # 15-minute bound is the pytest step; the job ceiling is 30 so checkout and setup
    # cannot cancel the tests.
    assert "-n" in args and args[args.index("-n") + 1] == "auto", runs[0]
    assert job["env"]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "4"
    assert job["timeout-minutes"] == 30
    step = next(s for s in job["steps"] if s.get("name") == "pytest (this shard)")
    assert step.get("timeout-minutes") == 15, step
    assert not [a for a in args if a.startswith(("--reruns", "--maxschedchunk"))], runs[0]


RUNNER_DOC = REPO / "docs" / "ci-runners.md"


def _runner_budget() -> dict[str, float]:
    """The `Memory budget per runner (ms-s1-ubt)` table in docs/ci-runners.md, by row."""
    text = RUNNER_DOC.read_text(encoding="utf-8")
    head = "### Memory budget per runner (ms-s1-ubt)"
    assert head in text, f"{RUNNER_DOC} lost its `{head}` section (GRPH-2961)"
    section = text.split(head, 1)[1].split("\n### ", 1)[0]
    rows = {}
    for key, value in re.findall(r"^\| ([a-zA-Z][^|]*?) \| ([0-9.]+)(?: GiB)? \|$", section, re.M):
        rows[key] = float(value)
    return rows


def _drop_in(section: str) -> dict[str, str]:
    block = section.split("[Service]", 1)[1].split("UNIT", 1)[0]
    return dict(
        line.split("=", 1) for line in block.splitlines() if "=" in line and not line.startswith("#")
    )


def test_the_runner_memory_budget_fits_the_host_and_ci_runs_the_workers_it_was_sized_for():
    """GRPH-2961: twelve runners on ms-s1-ubt took the host out of memory.

    Five global OOM kills in a day: the kernel killed pytest inside runner cgroups, one
    runner's service stopped on `Result: oom-kill` and stayed offline, and a neighbour lost
    contact with GitHub mid-job, leaving a red job with no log. docs/ci-runners.md now states
    a budget per runner and the systemd drop-in that enforces it. This ties the numbers: the
    budget times the runner count plus the reserve fits the host, the drop-in's ceiling is
    the stated one (in whole GiB) and keeps the runner up after a kill, and every backend
    test job runs no more pytest workers than the budget was sized for.

    Sabotage: raise `PYTEST_XDIST_AUTO_NUM_WORKERS` on backend-sqlite, change `-n auto` to
    `-n 16`, set the doc's runner count to 16, or drop `OOMPolicy=continue` from the drop-in.
    """
    budget = _runner_budget()
    need = {
        "host memory", "graphban-ci runners", "memory budget per runner", "runner unit MemoryMax",
        "service container allowance", "pytest workers per job", "reserved for the rest of the host",
    }
    assert need <= budget.keys(), f"budget table is missing {sorted(need - budget.keys())}"

    per_runner = budget["memory budget per runner"]
    assert budget["runner unit MemoryMax"] + budget["service container allowance"] <= per_runner
    total = budget["graphban-ci runners"] * per_runner + budget["reserved for the rest of the host"]
    assert total <= budget["host memory"], (
        f"{budget['graphban-ci runners']:g} runners x {per_runner:g} GiB + "
        f"{budget['reserved for the rest of the host']:g} GiB reserve = {total:g} GiB, more than "
        f"the host's {budget['host memory']:g} GiB: the budget does not fit (GRPH-2961)."
    )

    text = RUNNER_DOC.read_text(encoding="utf-8")
    unit = _drop_in(text.split("### Runner setup on ms-s1-ubt", 1)[1])
    assert unit.get("MemoryMax") == f"{budget['runner unit MemoryMax']:g}G", unit
    loop = re.search(r"^for n in ([0-9 ]+); do$", text, re.M)
    assert loop, "the runner setup loop no longer lists its runners by number"
    assert len(set(loop[1].split())) == budget["graphban-ci runners"], (
        f"the setup loop writes the drop-in for runners {loop[1]}; the budget counts "
        f"{budget['graphban-ci runners']:g} (GRPH-3102)"
    )
    assert unit.get("OOMPolicy") == "continue", (
        "without OOMPolicy=continue systemd stops the runner when the kernel kills one of "
        f"its processes, which is how ms-s1-ubt-ci-6 went offline: {unit}"
    )
    assert unit.get("Restart") == "always", unit
    workers = int(budget["pytest workers per job"])
    assert f"PYTEST_XDIST_AUTO_NUM_WORKERS={workers}" in text, "the runner .env step lost its bound"

    for name, job in _workflow()["jobs"].items():
        if not name.startswith("backend-"):
            continue
        for step in job.get("steps", []):
            run = step.get("run") or ""
            if "-m pytest" not in run:
                continue
            args = run.split()
            if "-n" not in args:
                continue
            n = args[args.index("-n") + 1]
            if n == "auto":
                got = (job.get("env") or {}).get("PYTEST_XDIST_AUTO_NUM_WORKERS")
                assert got is not None and int(got) <= workers, (
                    f"{name} runs `pytest -n auto` with PYTEST_XDIST_AUTO_NUM_WORKERS={got!r}: "
                    f"docs/ci-runners.md budgets {workers} workers per job (GRPH-2961)."
                )
            else:
                assert int(n) <= workers, f"{name} runs `-n {n}`; the budget is {workers}"


def _mib(size: str) -> float:
    """A systemd memory size in MiB. Only the M and G suffixes: `infinity` is not a limit."""
    m = re.fullmatch(r"([0-9]+)([MG])", size)
    assert m, f"{size!r} is not a size in M or G"
    return int(m[1]) * {"M": 1, "G": 1024}[m[2]]


def test_the_runner_memory_high_leaves_room_for_the_frontend_job():
    """GRPH-3102: MemoryHigh=2560M froze every frontend job on ms-s1-ubt.

    The job peaks at 2660 MiB of anonymous memory (measured 2026-12-25). With no swap the
    kernel cannot reclaim it, so above MemoryHigh the job is throttled to a stop and never
    killed: no OOM kill, no offline runner, no log. 3 GiB is that peak plus room for a sample
    that missed the top. At or above MemoryMax, MemoryHigh would never act.

    Sabotage: set the drop-in's MemoryHigh to 2560M, or to 4G.
    """
    text = RUNNER_DOC.read_text(encoding="utf-8")
    unit = _drop_in(text.split("### Runner setup on ms-s1-ubt", 1)[1])
    high, ceiling = _mib(unit["MemoryHigh"]), _mib(unit["MemoryMax"])
    assert high >= 3 * 1024, (
        f"MemoryHigh={unit['MemoryHigh']} is below 3 GiB. The frontend job peaked at 2660 MiB "
        "of anonymous memory; a runner held near that freezes instead of failing (GRPH-3102)."
    )
    assert high < ceiling, (
        f"MemoryHigh={unit['MemoryHigh']} is not below MemoryMax={unit['MemoryMax']}: the "
        "kernel kills before it reclaims (GRPH-3102)."
    )
    assert high == _runner_budget()["runner unit MemoryHigh"] * 1024, (
        f"the drop-in sets MemoryHigh={unit['MemoryHigh']}; the budget table says otherwise"
    )


def test_ci_gate_covers_every_job():
    jobs = _workflow()["jobs"]
    assert GATE in jobs, f"no `{GATE}` job in {WORKFLOW}"
    # More than the gate itself, or this test asserts nothing.
    assert len(jobs) > 1

    needs = set(jobs[GATE]["needs"])
    ungated = set(jobs) - {GATE} - needs - NOT_GATED
    assert not ungated, (
        f"job(s) {sorted(ungated)} run in CI but are not in `{GATE}`.needs, so their "
        "result never reaches the required check. Add them."
    )
    assert not (needs & NOT_GATED), (
        f"{sorted(needs & NOT_GATED)} must stay out of `{GATE}`.needs (see NOT_GATED)")
    # Every exemption names a job that exists, or it exempts nothing and hides a rename.
    assert NOT_GATED <= set(jobs), f"NOT_GATED names missing job(s): {NOT_GATED - set(jobs)}"

    # GRPH-2953: the shadow comparison is advisory. Its failure cannot fail the run, it holds
    # no gate key and cannot attest, and it removes no job from the gate it compares with.
    shadow = jobs[SHADOW]
    assert shadow.get("continue-on-error") is True, f"`{SHADOW}` must not fail the run"
    text = yaml.safe_dump(shadow)
    for forbidden in ("GRAPHBAN_GATE_KEY", "attest_ci", "suite_green"):
        assert forbidden not in text, f"`{SHADOW}` mentions {forbidden}: it may never attest"
    compared = set(shadow["needs"]) - {"changes"}
    assert compared <= needs, f"`{SHADOW}` compares with ungated job(s) {compared - needs}"
    assert set(fleet_shadow.FULL_JOBS) | set(fleet_shadow.COMMON_JOBS) == compared, (
        "the shadow job must wait for exactly the jobs scripts/fleet_shadow.py compares")


def test_the_shadow_never_runs_on_a_pull_request_and_cannot_conclude_red():
    """GRPH-2953: the required verdict the FLEET reads is one check rollup of the PR head.

    `propose.ci_rollup` has no notion of an advisory job: an Actions job queued or running
    on a PR head reads `pending`, so review and merge wait for it, and a failed or timed-out
    one reads `red` and returns the item. The shadow job starts after the suites, so on a
    pull request it would hold every fleet-touching head for its whole wall time. It is
    therefore a trunk-push job: on a PR its `if` is false and the forge reports SKIPPED.
    fleet/tests/test_ci_shadow_off_pr_head.py pins what the fleet reads for that.

    Sabotage: drop the `github.event_name == 'push'` conjunct, or OR it with anything, and
    this fails; so does removing `continue-on-error` from any step.
    """
    shadow = _workflow()["jobs"][SHADOW]
    condition = str(shadow.get("if") or "")
    # A flat conjunction: no `||` and no parenthesised group that could admit a PR.
    assert "||" not in condition and "(" not in condition.replace("always()", ""), condition
    conjuncts = [c.strip() for c in condition.split("&&")]
    assert "github.event_name == 'push'" in conjuncts, (
        f"`{SHADOW}` must run on trunk pushes only, never on a pull request head: {condition}")
    assert "pull_request" not in yaml.safe_dump(shadow), (
        f"`{SHADOW}` reads a pull_request value, so something in it expects to run on one")
    # No step but the TMPDIR one can fail the job. That one must be able to (GRPH-2956,
    # `_temp_dir_problem`): a quiet failure there sends pytest's files to the host's /tmp.
    fallible = [step.get("name") or step.get("uses") or step.get("run")
                for step in shadow["steps"] if step.get("continue-on-error") is not True]
    assert fallible == ["Temp files in this job's own directory"], (
        f"`{SHADOW}` step(s) can fail the job: {fallible}")
    # A failed install does not stop the job, so the selection must wait for the lock check.
    selection = next(s for s in shadow["steps"] if "pytest" in str(s.get("run", "")))
    assert "steps.lock_check.outcome == 'success'" in str(selection.get("if")), selection.get("if")
    # The default ref: on a push that is the commit every compared job ran.
    checkout = next(s for s in shadow["steps"] if str(s.get("uses", "")).startswith("actions/checkout"))
    assert "ref" not in (checkout.get("with") or {}), "the shadow must run the tree the suites ran"


_GREEN = {name: {"result": "success"} for name in
          ("changes", *fleet_shadow.FULL_JOBS, *fleet_shadow.COMMON_JOBS)}
_TREE = "618787de5c0ffee"
_SHADOW_PLAN = {"mode": "shadow", "tests": ["backend/tests/test_blocks.py"],
                "reasons": ["fleet/src/gbfleet/block.py -> blocks"], "cost": "unmeasured"}


def _needs(**results: str) -> dict:
    return {**_GREEN, **{k.replace("_", "-"): {"result": v} for k, v in results.items()}}


@pytest.mark.parametrize("plan, needs, shadow, verdict", [
    # A job with no result: the full path it is compared with never finished.
    (_SHADOW_PLAN, _needs(backend_postgres="cancelled"), "success", "unresolved"),
    (_SHADOW_PLAN, _needs(windows_fleet="skipped"), "success", "unresolved"),
    (_SHADOW_PLAN, {k: v for k, v in _GREEN.items() if k != "backend-packaging"}, "success",
     "unresolved"),
    # The selection itself produced no result.
    (_SHADOW_PLAN, _GREEN, "skipped", "unresolved"),
    # An unclassified input or an incomplete reader map: the plan fell back to full.
    ({"mode": "full", "tests": [], "reasons": ["unclassified fleet input: fleet/new/x.py"]},
     _GREEN, "skipped", "full_path"),
    ({"mode": "full", "tests": [], "reasons": ["unmapped fleet reader: backend/tests/test_x.py"]},
     _GREEN, "skipped", "full_path"),
    # A failure only the full suite saw.
    (_SHADOW_PLAN, _needs(backend_postgres="failure"), "success", "missed"),
    (_SHADOW_PLAN, _needs(backend_sqlite="failure"), "success", "missed"),
    # A failure only the selection saw: still a mismatch to investigate.
    (_SHADOW_PLAN, _GREEN, "failure", "extra"),
])
def test_the_shadow_blocks_promotion_on_any_gap(plan, needs, shadow, verdict):
    """GRPH-2953: a missing job, an unclassified input or a failure seen only by the full
    suite prevents promotion; none of them counts as evidence for the cheaper plan.

    Sabotage: drop the missing-result check in fleet_shadow.compare, or compare only the
    SQLite job, and a row above turns `agree` (or stops blocking).
    """
    record = fleet_shadow.compare(plan, needs, shadow, shadow_tree=_TREE, full_tree=_TREE)
    assert record["verdict"] == verdict, record
    assert record["blocks_promotion"] is True, record
    assert record["counts_toward_promotion"] is False, record
    if verdict in ("missed", "extra"):
        assert "same head and engine" in record["why"] and "no automatic revert" in record["why"]


def test_only_agreement_counts_and_mixed_changes_are_just_ineligible():
    agree = fleet_shadow.compare(_SHADOW_PLAN, _GREEN, "success", shadow_tree=_TREE,
                                 full_tree=_TREE)
    assert agree["tree"] == {"shadow": _TREE, "full": _TREE}
    assert (agree["verdict"], agree["blocks_promotion"], agree["counts_toward_promotion"]) == (
        "agree", False, True)
    mixed = fleet_shadow.compare(
        {"mode": "full", "tests": [], "reasons": ["outside fleet: backend/app/main.py"]},
        _GREEN, "skipped", shadow_tree=_TREE, full_tree=_TREE)
    assert (mixed["verdict"], mixed["blocks_promotion"], mixed["counts_toward_promotion"]) == (
        "full_path", False, False)


@pytest.mark.parametrize("shadow_tree, full_tree", [
    (_TREE, "another0tree"),  # the base moved between the two sides
    ("", _TREE),              # the selection's tree was never recorded
    (_TREE, ""),
])
def test_two_trees_are_never_compared(shadow_tree, full_tree):
    """A pass and a failure on different commits disagree about nothing, so an all-green
    run on two trees is not agreement. The record names the tree each side ran on."""
    record = fleet_shadow.compare(_SHADOW_PLAN, _GREEN, "success", shadow_tree=shadow_tree,
                                  full_tree=full_tree)
    assert (record["verdict"], record["blocks_promotion"], record["counts_toward_promotion"]) == (
        "unresolved", True, False), record
    assert record["tree"] == {"shadow": shadow_tree or "unrecorded",
                              "full": full_tree or "unrecorded"}
    assert record["tree"]["shadow"] in record["why"] and record["tree"]["full"] in record["why"]


def test_the_shadow_cost_counts_overhead_and_unknown_stays_unmeasured():
    def job(name: str, start: str, end: str) -> dict:
        return {"name": name, "startedAt": f"2026-12-25T10:{start}Z",
                "completedAt": f"2026-12-25T10:{end}Z"}
    jobs = [job(f"Backend tests (SQLite) ({i}/3)", "00:00", "05:00") for i in (1, 2, 3)]
    jobs += [job(f"Backend tests (Postgres + pgvector) ({i}/3)", "00:00", "06:00") for i in (1, 2, 3)]
    jobs += [job("Backend every-tool ratchet (SQLite shards merged)", "06:00", "07:00"),
             job("Backend wheel installs (non-editable)", "00:00", "04:00")]
    measured = fleet_shadow.compare(_SHADOW_PLAN, _GREEN, "success", jobs=jobs,
                                    shadow_seconds=300, shadow_tree=_TREE, full_tree=_TREE)
    assert measured["cost"]["net_seconds"] == (900 + 1080 + 60 + 240) - 300
    # The shadow job's own seconds are the whole job, from before checkout: overhead included.
    assert "overhead" in measured["cost"]["includes"]
    unmeasured = fleet_shadow.compare(_SHADOW_PLAN, _GREEN, "success", jobs=jobs[:-1],
                                      shadow_seconds=300)
    assert unmeasured["cost"]["net_seconds"] == "unmeasured"


def test_the_shadow_record_never_fails_its_step(tmp_path):
    """Advisory: the exit code is always 0, whatever the verdict or a missing input."""
    out = tmp_path / "record.json"
    code = fleet_shadow.main(["--plan-file", str(tmp_path / "absent.json"),
                              "--needs-json", "not json", "--out", str(out)])
    assert code == 0
    record = json.loads(out.read_text())
    assert record["verdict"] == "full_path" and record["blocks_promotion"] is True


def test_the_gate_job_runs_where_the_ledger_is():
    """Attestation posts to GRAPHBAN_URL from the runner.

    This repository's items live on ubuntu-srv. GitHub-hosted runners cannot reach
    that box, and cloud.graphban.dev is a different database — pointing there 404s
    every GRPH-* key (PR #451). The gate job has to run on the self-hosted runner
    that shares the box with the ledger.
    """
    runs_on = _workflow()["jobs"][GATE]["runs-on"]
    if isinstance(runs_on, str):
        runs_on = [runs_on]
    assert "graphban-ledger" in runs_on, (
        f"`{GATE}` runs-on {runs_on!r} — it will attest a Graphban that does not "
        "have this repository's items. The runner label is `graphban-ledger`."
    )


@pytest.mark.parametrize("path", [
    "AGENTS.md", "CLAUDE.md", ".claude/skills/**", ".grok/skills/**", ".agents/skills/**",
])
def test_gbagent_instruction_changes_run_the_budget_test(path):
    """GRPH-3201: gbagent reads these into its prompt and one fleet test holds the budget.
    Without the filter entry the text outgrows it unseen and the next fleet PR goes red."""
    jobs = _workflow()["jobs"]
    step = next(s for s in jobs["changes"]["steps"] if s.get("id") == "filter")
    assert path in yaml.safe_load(step["with"]["filters"])["instructions"]
    assert jobs["changes"]["outputs"]["instructions"] == (
        "${{ inputs.trial == true || steps.filter.outputs.instructions == 'true' || steps.push_base.outputs.all == 'true' }}")
    job = jobs["fleet-instructions"]
    assert "needs.changes.outputs.instructions == 'true'" in job["if"]
    test_file = "tests/test_gbagent_project_instructions.py"
    assert (REPO / "fleet" / test_file).is_file()
    assert any(f"pytest -q {test_file}" in s.get("run", "") for s in job["steps"])


def test_the_filter_job_is_gated_too():
    """Named separately because it is the one entry someone would call redundant.

    `changes` computes what runs. If it fails, every suite skips, and `skipped` counts
    as a pass in the gate — so without `changes` in `needs`, a broken filter reports
    GREEN having run no tests at all, indistinguishable from a PR that needed none.
    """
    jobs = _workflow()["jobs"]
    assert "changes" in set(jobs[GATE]["needs"])



RUFF_CONFIG = REPO / "ruff.toml"
#: GRPH-2967: what the lint step checks. Only the rules that find code which cannot run.
#: The rest of F reports ~1,700 findings (mostly pytest fixtures) and is a separate change.
RUFF_RULES = {"E9", "F63", "F7", "F82"}
RUFF_TREES = ("backend", "fleet", "cli", "scripts")


def _ruff_steps() -> list[tuple[str, dict]]:
    """`(job name, step)` for every step that runs `ruff check`."""
    return [
        (name, step)
        for name, job in _workflow()["jobs"].items()
        for step in job.get("steps", [])
        if re.search(r"\bruff\b[^\n]*\bcheck\b", str(step.get("run") or ""))
    ]


def test_the_filter_job_lints_python_for_undefined_names_before_any_suite():
    """GRPH-2967. Every suite waits for `changes`, so a lint step there that fails skips them
    all, and the gate reads `changes` failing as a red run (see the test above). It must run
    on every event whatever changed: no `if`, no `continue-on-error`, and the job's own `if`
    is only the fork guard. The version is pinned so a ruff release cannot turn main red,
    and nothing on the command line overrides the rules ruff.toml selects.

    Sabotage: delete the step, unpin `ruff@0.17.8`, add `continue-on-error: true` or an
    `if:` to it, drop a tree from its paths, or move it to a job of its own.
    """
    steps = _ruff_steps()
    assert [name for name, _ in steps] == ["changes"], (
        f"`ruff check` runs in {[n for n, _ in steps] or 'no job'}; it belongs once, in "
        "`changes`, which every suite already waits for (GRPH-2967)."
    )
    _, step = steps[0]
    run = step["run"]
    assert re.search(r"\bruff(@|==)\d+\.\d+\.\d+\b", run), (
        f"the lint step does not pin ruff to an exact version: {run!r}")
    assert "if" not in step and not step.get("continue-on-error"), (
        "the lint step must run, and fail the job, on every event (GRPH-2967)")
    for flag in ("--select", "--extend-select", "--ignore", "--isolated", "--config",
                 "--exit-zero", "--fix"):
        assert flag not in run, f"the lint step passes {flag}, overriding ruff.toml: {run!r}"
    args = run.split()
    missing = [t for t in RUFF_TREES if t not in args]
    assert not missing, f"the lint step does not check {missing}: {run!r}"
    job = _workflow()["jobs"]["changes"]
    assert "github.event.pull_request.head.repo.full_name" in str(job.get("if") or ""), (
        "`changes` gained a condition beyond the fork guard; the lint must run on every "
        "pull request and push")
    uv = [s for s in job["steps"] if str(s.get("uses") or "").split("@")[0] == SETUP_UV]
    assert uv and job["steps"].index(uv[0]) < job["steps"].index(step), (
        "the lint step runs `uvx` before `changes` installs uv")


def test_ruff_config_selects_exactly_the_rules_that_find_code_that_cannot_run():
    """GRPH-2967. Sabotage: remove `F82` from ruff.toml, or add `F401`."""
    lint = _toml(RUFF_CONFIG).get("lint") or {}
    assert set(lint.get("select") or ()) == RUFF_RULES, (
        f"ruff.toml selects {lint.get('select')!r}; CI's lint is exactly {sorted(RUFF_RULES)}")
    for key in ("extend-select", "ignore", "extend-ignore", "per-file-ignores", "exclude",
                "extend-exclude"):
        assert key not in lint and key not in _toml(RUFF_CONFIG), (
            f"ruff.toml sets `{key}`, which changes what the lint step reports")

def test_every_job_declares_which_changes_it_needs():
    """A suite that never gates on the filter runs on every PR regardless — which is
    not wrong, but it is a decision, and the filters exist because someone decided the
    opposite. Absent an `if:`, that decision was made by omission."""
    jobs = _workflow()["jobs"]
    unconditional = [
        name
        for name, job in jobs.items()
        if name not in {GATE, "changes"} and "if" not in job
    ]
    assert not unconditional, (
        f"job(s) {sorted(unconditional)} have no `if:` guard, so they run on every PR. "
        "If that is intended, say so with `if: always()` rather than by leaving it out."
    )


# GRPH-2461: the Windows gate is one job per suite, each gated on its own suite's change
# output, so a cli-only PR does not pay the ~20 min fleet suite on Windows.
WINDOWS_JOBS = {"windows-fleet": "fleet", "windows-cli": "cli"}


def test_each_windows_job_gates_only_on_its_own_suite_on_windows_latest():
    """GRPH-855: Ubuntu-only CI let POSIX-only fleet breaks stay green (GRPH-588).

    GRPH-2461: one `windows` job ran both suites when EITHER changed, so a cli-only PR waited
    ~17 min for a fleet suite it did not touch (PR #3068). Each Windows job names its own
    suite's output and not the other's. Sabotage: add `|| needs.changes.outputs.cli ==
    'true'` to `windows-fleet`'s `if`, or drop `windows-cli` entirely.
    """
    jobs = _workflow()["jobs"]
    assert "windows" not in jobs, (
        "the combined `windows` job is back: a fleet- or cli-only PR pays both suites"
    )
    for name, suite in WINDOWS_JOBS.items():
        assert name in jobs, f"no `{name}` job — {suite} changes are not gated on Windows"
        job = jobs[name]
        assert job["runs-on"] == "windows-latest", (name, job["runs-on"])
        guard = job["if"]
        other = next(s for s in WINDOWS_JOBS.values() if s != suite)
        assert f"needs.changes.outputs.{suite} == 'true'" in guard, (
            f"{name} if: {guard!r} — a {suite}-only PR would not pay for it, which is the "
            "opposite of a Windows gate"
        )
        assert f"outputs.{other}" not in guard, (
            f"{name} if: {guard!r} also names {other}, so a {other}-only PR pays the "
            f"{suite} suite on Windows — the cost GRPH-2461 removed"
        )
        assert "needs.changes.outputs.stamp_only != 'true'" in guard, (name, guard)


def test_windows_pytest_is_not_an_interactive_shell_wrapper():
    """The Windows jobs must not die to the wrapper that runs pytest.

    First tip of PR #759 used the default Windows shell (pwsh). A child `stop()` sends
    CTRL_BREAK; pwsh treated it as a break-into-debugger (`Entering debug mode`) and
    the step exited 1.

    The salvage switched to `shell: cmd` plus `< NUL`. That stopped the debugger, then
    cmd.exe's batch wrapper prompted `Terminate batch job (Y/N)?` and the job exited
    STATUS_CONTROL_C_EXIT (-1073741510) — the bounce.

    bash on the Windows runner does neither. Stdin from `/dev/null` so a leftover
    prompt cannot hang the runner. Checked on every Windows job (GRPH-2461 split one into
    two). Sabotage: put `shell: cmd` back on a pytest step in either job, or drop a
    `</dev/null`.
    """
    jobs = _workflow()["jobs"]
    for name in WINDOWS_JOBS:
        pytest_steps = [
            step for step in jobs[name]["steps"] if "pytest" in str(step.get("run", ""))
        ]
        assert pytest_steps, f"{name} job never invokes pytest"
        for step in pytest_steps:
            shell = step.get("shell")
            assert shell == "bash", (
                f"{name} step {step.get('name')!r} uses shell: {shell!r}. pwsh enters its "
                "debugger on CTRL_BREAK; cmd.exe prompts Terminate batch job (Y/N)? — "
                "both killed PR #759. bash does not."
            )
            invocations = [
                line for line in step["run"].splitlines()
                if "-m pytest" in line
            ]
            assert invocations, (name, step.get("name"))
            for line in invocations:
                assert "</dev/null" in line, (
                    f"{name} step {step.get('name')!r} leaves pytest stdin attached in "
                    f"{line.strip()!r} — a TTY or a cmd.exe Y/N prompt can hang the runner. "
                    "Redirect from /dev/null."
                )


def test_both_cli_jobs_run_the_suite_in_parallel():
    """GRPH-2461: the cli suite is 130s serial and 27s under `-n auto`, with the time spread
    evenly. Both cli jobs run it under xdist, and xdist is in the dev extra they install.
    Sabotage: drop `-n auto` from either job, or `pytest-xdist` from cli/pyproject.toml."""
    jobs = _workflow()["jobs"]
    for name in ("cli-tests", "windows-cli"):
        runs = [
            line for step in jobs[name]["steps"]
            for line in str(step.get("run", "")).splitlines() if "-m pytest" in line
        ]
        assert runs, f"{name} never invokes pytest"
        for line in runs:
            assert "-n auto" in line, f"{name} runs the cli suite serially: {line.strip()!r}"
    dev = tomllib.loads((REPO / "cli" / "pyproject.toml").read_text())[
        "project"]["optional-dependencies"]["dev"]
    assert any(d.startswith("pytest-xdist") for d in dev), (
        f"cli dev extra {dev!r} lacks pytest-xdist, so `-n auto` is an unknown option"
    )


def test_both_fleet_jobs_run_the_suite_in_parallel_and_name_the_slow_tests():
    """GRPH-2462: both fleet jobs run the suite under xdist and print the slowest tests.

    `--durations=25` is the part that keeps this true. The fleet suite went from 734s to
    under four minutes by removing waits nobody had seen: about 35 tests each ran the host's
    vendor CLIs for 20-64s, and the rest paid a 50ms sleep on most calls to a mock server.
    A slow test that CI never names comes back the same way.

    The collection-only pass in `windows-fleet` stays serial: it runs no tests, and
    `windows-shard-check` compares its ids line for line.

    Sabotage: drop `-n auto` or `--durations=25` from either job, or `pytest-xdist` from
    fleet/pyproject.toml or fleet/uv.lock.
    """
    jobs = _workflow()["jobs"]
    for name in ("fleet", "windows-fleet"):
        runs = [
            line for step in jobs[name]["steps"]
            for line in str(step.get("run", "")).splitlines()
            if "-m pytest" in line and "--collect-only" not in line
        ]
        assert runs, f"{name} never runs the fleet suite"
        for line in runs:
            assert "-n auto" in line, f"{name} runs the fleet suite serially: {line.strip()!r}"
            assert "--durations=25" in line, (
                f"{name} does not name its slowest tests: {line.strip()!r}"
            )
    dev = tomllib.loads((REPO / "fleet" / "pyproject.toml").read_text())[
        "project"]["optional-dependencies"]["dev"]
    assert any(d.startswith("pytest-xdist") for d in dev), (
        f"fleet dev extra {dev!r} lacks pytest-xdist, so `-n auto` is an unknown option"
    )
    locked = tomllib.loads((REPO / "fleet" / "uv.lock").read_text())["package"]
    assert any(p["name"] == "pytest-xdist" for p in locked), (
        "fleet/uv.lock does not lock pytest-xdist; run `uv lock` in fleet/"
    )


def test_the_canvas_bench_does_not_apt_install():
    """GRPH-1514: the bench step must not ask apt for Chromium's libraries.

    From 2026-11-11 the frontend job's `playwright install --with-deps chromium`
    failed on every PR. GitHub's ubuntu-26.04 image (ubuntu26/20261101.186)
    could not resolve archive.ubuntu.com or security.ubuntu.com, and the
    install exited 100 (run 43047053446, attempt 1). The libraries are
    installed once on the graphban-ci hosts, so the step only fetches the
    browser. Putting `--with-deps` back, or moving this job to ubuntu-latest,
    is the failure.
    """
    job = _workflow()["jobs"]["frontend"]
    runs_on = job["runs-on"]
    if isinstance(runs_on, str):
        runs_on = [runs_on]
    assert "graphban-ci" in runs_on, (
        f"frontend runs-on {runs_on!r} — ubuntu-latest is the image whose apt "
        "mirrors the bench could not resolve"
    )
    assert "ubuntu-latest" not in runs_on
    step = next(
        (s for s in job["steps"] if s.get("name") == "Canvas perf bench"),
        None,
    )
    assert step is not None, "frontend job has no Canvas perf bench step"
    script = step["run"]
    assert "pnpm exec playwright install chromium" in script, script
    assert "--with-deps" not in script, script
    assert "pnpm bench" in script, script


def test_no_ci_step_pushes():
    """CI checks; it does not write to the repo (GRPH-1185).

    A step that committed refusal coverage and ran `git push origin HEAD:main` was refused by
    main's branch protection and turned main red on every merge. Coverage is built into the
    package instead (`scripts/graphban_pack.py`), so no step in this workflow pushes."""
    steps = [(name, step) for name, job in _workflow()["jobs"].items()
             for step in job.get("steps", [])]
    assert steps
    pushing = [f"{name}: {step.get('name') or step['run'][:40]}" for name, step in steps
               if "git push" in (step.get("run") or "")]
    assert pushing == [], pushing


def _trigger(path: Path) -> dict:
    # PyYAML reads GitHub's `on:` as the boolean true.
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded[True]


def _covers_stable(event) -> bool:
    """An unfiltered event runs for every base, including stable. A branch list has to
    name stable itself — listing only main is the edit that would drop it."""
    if event is None:
        return True
    if isinstance(event, dict):
        branches = event.get("branches")
        if not branches:
            return True
        return "stable" in branches and "main" in branches
    return False


def test_a_pull_request_into_stable_runs_the_same_ci_as_main():
    """GRPH-2621. A PR into `stable`, and a push that lands on it, run this workflow.

    `pull_request` stays unfiltered so a stacked PR still runs. The guard is the
    narrowing: `branches: [main]` would drop `stable`, and that has to fail here.
    """
    on = _trigger(WORKFLOW)
    assert "main" in on["push"]["branches"]
    assert "stable" in on["push"]["branches"]
    assert _covers_stable(on["pull_request"])
    # The jobs are one workflow. A PR into stable does not get a second, smaller one.
    assert "ci" in _workflow()["jobs"]


def test_a_push_to_stable_warns_pull_requests_that_target_it():
    """The freshness warning keys off the branch that moved. `stable` has to be in that
    push list or a PR into it goes quiet when stable moves, which is the warning main gets."""
    path = REPO / ".github" / "workflows" / "stale-base.yml"
    on = _trigger(path)
    assert "main" in on["push"]["branches"]
    assert "stable" in on["push"]["branches"]
    assert _covers_stable(on["pull_request"])


def test_a_windows_fleet_leg_that_dies_without_a_summary_says_so():
    """GRPH-2484: a leg ended from outside (0xC000013A, a console Ctrl-Break) printed only
    `Process completed with exit code -1073741510.` — no FAILED line, no summary — so the
    CI-red note had nothing to quote and no test was named.

    The suite step keeps pytest's output and exit status and sets the per-test trail; a
    separate `if: failure()` step (a fresh shell, since the event can end the first one)
    names the exit, says no test reported a failure, and lists the tests in flight.
    Sabotage: drop the `failure()` step, the `shard-exit.txt` record, or the trail env.
    """
    steps = _workflow()["jobs"]["windows-fleet"]["steps"]
    suite = next(
        s for s in steps
        if "-m pytest" in str(s.get("run", "")) and "-n auto" in str(s.get("run", ""))
    )
    run = suite["run"]
    assert "GBFLEET_TEST_TRAIL=" in run, "the leg leaves no per-test trail to read"
    assert "tee shard-suite.log" in run, "the leg keeps no copy of pytest's output"
    assert "PIPESTATUS[0]" in run and "shard-exit.txt" in run, (
        "the leg does not record pytest's own exit status (tee's would hide it)"
    )
    after = steps[steps.index(suite) + 1:]
    namer = [s for s in after if s.get("if") == "failure()" and "shard-exit.txt" in str(s.get("run", ""))]
    assert namer, "no failure() step names the exit when pytest printed no summary"
    body = namer[0]["run"]
    assert "no test reported a failure" in body
    assert "test-trail" in body, "the failure step does not list the tests in flight"
    assert namer[0].get("shell") == "bash"


def _exit_namer() -> str:
    steps = _workflow()["jobs"]["windows-fleet"]["steps"]
    return next(
        s["run"] for s in steps
        if s.get("if") == "failure()" and "shard-exit.txt" in str(s.get("run", ""))
    )


def _run_exit_namer(leg: Path) -> str:
    """Run the step's own script the way Actions' `shell: bash` does, in `leg`."""
    done = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _exit_namer()],
        cwd=leg, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stderr == "", done.stderr
    return done.stdout


_RED_AND_GREEN = "def test_green():\n    assert True\n\n\ndef test_red():\n    assert 1 == 2\n"
# After the session's last test, pytest's clock is moved on 75 seconds, so pytest itself
# prints the duration a real Windows shard has: from a minute up it adds ` (h:mm:ss)`.
# `time` is what pytest 8.3 measures the session with, `perf_counter` what 8.4 on does.
_A_CLOCK_MOVED_ON = (
    "import _pytest.timing as timing\n\n\n"
    "def pytest_sessionfinish(session):\n"
    "    for name in ('time', 'perf_counter'):\n"
    "        real = getattr(timing, name)\n"
    "        setattr(timing, name, lambda real=real: real() + 75)\n"
)

# shape -> (the sample's files, pytest's flags, its exit status, its last line).
# The last line is what pytest printed, colour codes off; `S` stands for the seconds.
_SUMMARY_SHAPES: dict[str, tuple[dict[str, str], list[str], int, str]] = {
    # `-q` as the leg runs it; with the CRLF line ends Windows Python writes; with colour
    # forced; and unquiet, where the line has its `====` border.
    "quiet": ({"test_sample.py": _RED_AND_GREEN}, ["-q"], 1, "1 failed, 1 passed in S"),
    "quiet-crlf": ({"test_sample.py": _RED_AND_GREEN}, ["-q"], 1, "1 failed, 1 passed in S"),
    "quiet-colour": (
        {"test_sample.py": _RED_AND_GREEN}, ["-q", "--color=yes"], 1, "1 failed, 1 passed in S"),
    "bordered": ({"test_sample.py": _RED_AND_GREEN}, [], 1, "=+ 1 failed, 1 passed in S =+"),
    # ONE category, so ` in ` follows it directly: a shard where every selected test
    # is red, alone and as xdist prints it, plain and coloured.
    "only-red": (
        {"test_sample.py": "def test_red():\n    assert 1 == 2\n"}, ["-q"], 1, "1 failed in S"),
    "only-red-xdist": (
        {"test_sample.py": "def test_red():\n    assert 1 == 2\n"}, ["-q", "-n", "2"], 1,
        "1 failed in S"),
    "only-red-colour": (
        {"test_sample.py": "def test_red():\n    assert 1 == 2\n"}, ["-q", "--color=yes"], 1,
        "1 failed in S"),
    # A module that does not import: under xdist, as the leg runs, pytest exits 1; serial,
    # it stops at collection and exits 2. Either way the summary is `1 error in`.
    "import-error-xdist": (
        {"test_sample.py": "import no_such_module_grph_2484\n\n\ndef test_x():\n    pass\n"},
        ["-q", "-n", "2"], 1, "1 error in S"),
    "import-error": (
        {"test_sample.py": "import no_such_module_grph_2484\n\n\ndef test_x():\n    pass\n"},
        ["-q"], 2, "1 error in S"),
    # Nothing collected: exit 5, and a summary with no count in it.
    "no-tests": ({"test_sample.py": "X = 1\n"}, ["-q"], 5, "no tests ran in S"),
    # Every part pytest can put after the first, a singular `warning` among them.
    "many-parts": (
        {"test_sample.py": (
            "import warnings\n\nimport pytest\n\n\n"
            "def test_green():\n    warnings.warn('w')\n\n\n"
            "def test_red():\n    assert 1 == 2\n\n\n"
            "@pytest.mark.skip\ndef test_skipped():\n    pass\n\n\n"
            "@pytest.mark.xfail\ndef test_xfailed():\n    assert 0\n"
        )}, ["-q"], 1, "1 failed, 1 passed, 1 skipped, 1 xfailed, 1 warning in S"),
    # A run of a minute or more, which every real shard is: ` (0:01:15)` after the seconds.
    "over-a-minute": (
        {"test_sample.py": _RED_AND_GREEN, "conftest.py": _A_CLOCK_MOVED_ON}, ["-q"], 1,
        r"1 failed, 1 passed in S \(0:01:15\)"),
    "over-a-minute-bordered": (
        {"test_sample.py": _RED_AND_GREEN, "conftest.py": _A_CLOCK_MOVED_ON}, [], 1,
        r"=+ 1 failed, 1 passed in S \(0:01:15\) =+"),
}


def _real_pytest_run(where: Path, files: dict[str, str], *flags: str) -> tuple[int, str]:
    """What `pytest <flags> --durations=25` really prints for the sample in `files`.

    Real output, not a remembered line: the first build of this step matched a `====`
    border that `-q` does not print, and the second a `, ` after the first category that
    a one-category summary does not have. A hand-written sample agreed with both.
    """
    where.mkdir()
    (where / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    for name, body in files.items():
        (where / name).write_text(body, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "PY_COLORS", "FORCE_COLOR"))}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", *flags, "--durations=25", "-p", "no:cacheprovider",
         "-c", "pytest.ini", "test_sample.py"],
        cwd=where, env=env, capture_output=True, text=True, timeout=120,
    )
    return done.returncode, done.stdout + done.stderr


_needs_bash = pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform == "win32",
    reason="runs the step's bash script; the backend suite's CI hosts have bash",
)


@_needs_bash
@pytest.mark.parametrize("shape", sorted(_SUMMARY_SHAPES))
def test_a_run_that_printed_its_summary_is_not_reported_as_a_summaryless_death(tmp_path, shape):
    """GRPH-2484, both bounces: the step asks "did pytest print a summary" and twice
    answered no to a line pytest really prints. First the pattern required the `====`
    border, and the leg runs `pytest -q`, whose last line is bare. Then it required a
    `, ` or a space after the first category AND a space before `in`, so a summary with
    ONE category (`1 failed in 0.01s`, `1 error in 0.30s`) had no space left to match.
    Each time an ordinary red leg was annotated `::error::The test run printed no summary
    line ... 0xC000013A` — false, and the line the CI-red note quotes.

    Every shape in `_SUMMARY_SHAPES` is real pytest output, checked to be the shape it
    claims before the step reads it. The step must quote that line whole and annotate
    nothing.
    Sabotage: put `[, ].*` back after the first category, put `^=+ ` back at the front,
    drop the `( \\([0-9:]+\\))?`, or drop the `tr -d '\\r'`.
    """
    files, flags, exit_status, last_line = _SUMMARY_SHAPES[shape]
    status, out = _real_pytest_run(tmp_path / "sample", files, *flags)
    raw_last = out.rstrip().splitlines()[-1]
    last = re.sub(r"\x1b\[[0-9;]*m", "", raw_last)
    # Each shape is the shape it claims to be, or the case proves nothing.
    assert status == exit_status, out
    assert re.fullmatch(last_line.replace("S", r"[0-9]+\.[0-9]{2}s"), last), out
    assert ("\x1b[" in raw_last) == shape.endswith("-colour"), raw_last
    if shape == "quiet-crlf":
        out = out.replace("\n", "\r\n")
    leg = tmp_path / "fleet"
    leg.mkdir()
    (leg / "shard-suite.log").write_bytes(out.encode("utf-8"))
    recorded = f"{status}\r\n" if shape == "quiet-crlf" else f"{status}\n"
    (leg / "shard-exit.txt").write_bytes(recorded.encode("utf-8"))

    said = _run_exit_namer(leg)
    assert "::error::" not in said, said
    assert "0xC000013A" not in said and "no test reported a failure" not in said, said
    assert said == f"The suite ran to its summary line (exit {status}): {last}\n", said


@_needs_bash
@pytest.mark.parametrize("recorded, names", [
    (None, "left no exit code"),
    ("-1073741510", "exited -1073741510. That is the Ctrl-C exit"),
    ("3221225786", "exited 3221225786. That is the Ctrl-C exit"),
])
def test_a_leg_ended_mid_run_names_the_exit_and_the_tests_in_flight(tmp_path, recorded, names):
    """Acceptance 4: dots and no summary. One `::error::` line names the exit code, says
    no test reported a failure, and the tests still running are listed under it — whether
    the step's shell lived to record the exit status or was ended by the same event."""
    leg = tmp_path / "fleet"
    (leg / "test-trail").mkdir(parents=True)
    (leg / "shard-suite.log").write_bytes(
        b"........................................................................ [ 12%]\r\n"
        b"........................................................................ [ 25%]\r\n"
        b"....................................."
    )
    if recorded is not None:
        (leg / "shard-exit.txt").write_text(recorded + "\n", encoding="utf-8")
    (leg / "test-trail" / "gw0.txt").write_bytes(
        b"start\ttests/a.py::done\r\nend\ttests/a.py::done\r\nstart\ttests/b.py::running\r\n"
    )
    (leg / "test-trail" / "gw1.txt").write_bytes(b"start\ttests/c.py::also\r\nend\ttests/c.py::also\r\n")

    said = _run_exit_namer(leg)
    errors = [line for line in said.splitlines() if line.startswith("::error::")]
    assert len(errors) == 1, said
    assert "printed no summary line; no test reported a failure" in errors[0]
    assert names in errors[0] and "0xC000013A" in errors[0], errors[0]
    after = said.split("Tests started and not finished when it ended:\n", 1)[1]
    assert after.split() == ["tests/b.py::running"], said


@_needs_bash
def test_the_exit_namer_claims_no_ctrl_c_it_cannot_see(tmp_path):
    """The step runs after ANY failed step in the job. A leg whose install failed never
    ran pytest, and a pytest that stopped on its own (a usage error is exit 4, no summary)
    was not ended by a console event: neither may be annotated as the 0xC000013A death."""
    never = tmp_path / "never" / "fleet"
    never.mkdir(parents=True)
    said = _run_exit_namer(never)
    assert "::error::" not in said and "never started" in said, said

    usage = tmp_path / "usage" / "fleet"
    usage.mkdir(parents=True)
    (usage / "shard-suite.log").write_text(
        "ERROR: usage: __main__.py [options] [file_or_dir] [file_or_dir] [...]\n"
        "__main__.py: error: unrecognized arguments: --nope\n", encoding="utf-8")
    (usage / "shard-exit.txt").write_text("4\n", encoding="utf-8")
    said = _run_exit_namer(usage)
    error = next(line for line in said.splitlines() if line.startswith("::error::"))
    assert "exited 4, not a code this step reads as the Ctrl-C exit" in error, error
    assert "ended the process" not in error and "does to every process" not in error, error
    assert "(none recorded in test-trail/)" in said, said


# --- a red test on a host that ran out of memory (GRPH-2921) ---------------------------------

_OOM_LINES = (
    "2026-12-23T17:46:03+0000 ms-s1-ubt kernel: python invoked oom-killer: gfp_mask=0x140cca\n"
    "2026-12-23T17:46:03+0000 ms-s1-ubt kernel: oom-kill:constraint=CONSTRAINT_NONE,task=python\n"
    "2026-12-23T17:46:03+0000 ms-s1-ubt kernel: Out of memory: Killed process 4242 (python)\n"
)
_QUIET_KERNEL = "2026-12-23T17:46:03+0000 ms-s1-ubt kernel: eth0: link becomes ready\n"
# What journalctl prints, with exit 0, for a user outside its groups (src/shared/journal-util.c).
_NO_ACCESS = "Hint: You are currently not seeing messages from other users and the system.\n"


_DROP_IN = "MemoryMax=3221225472\nOOMPolicy=continue\n"
_NO_DROP_IN = "MemoryMax=infinity\nOOMPolicy=stop\n"
_RUNNER_CGROUP = "0::/system.slice/actions.runner.asc-me-graphban.ms-s1-ubt-ci-10.service\n"


def _run_oom_step(job: str, tmp_path: Path, *, out: str = "", err: str = "", code: int = 0,
                  cgroup: str = _RUNNER_CGROUP, unit: str = _DROP_IN) -> str:
    """Run `job`'s own window and OOM steps, with a journalctl that answers as given.

    The stub refuses any call but the kernel log since the window the first step recorded,
    so a step that asks for another window, or for the whole journal, is caught here.
    `cgroup` is the job's /proc/self/cgroup, and the systemctl stub answers `unit` only for
    the runner unit named there (GRPH-3064).
    """
    steps = _workflow()["jobs"][job]["steps"]
    window = next(s for s in steps if s.get("id") == "oom_window")
    report = next(s for s in steps if "host_oom.sh" in str(s.get("run", "")))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "out").write_text(out)
    (tmp_path / "err").write_text(err)
    output = tmp_path / "github_output"
    (tmp_path / "cgroup").write_text(cgroup)
    (tmp_path / "unit").write_text(unit)
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        "#!/usr/bin/env bash\n"
        'case " $* " in *" show actions.runner.asc-me-graphban.ms-s1-ubt-ci-10.service "*) ;;'
        ' *) echo "asked: $*" >&2; exit 64;; esac\n'
        f'cat "{tmp_path}/unit"\n')
    systemctl.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
           "GITHUB_OUTPUT": str(output), "HOST_OOM_CGROUP_FILE": str(tmp_path / "cgroup")}

    def run(script: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", "-e", "-c", script], cwd=REPO / "backend", env=env,
                              capture_output=True, text=True, timeout=60)

    assert run(window["run"]).returncode == 0
    key, _, since = output.read_text().strip().partition("=")
    assert key == "since" and since.isdigit(), output.read_text()
    stub = bin_dir / "journalctl"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'case " $* " in *" -k "*" --since @{since} "*) ;; *) echo "asked: $*" >&2; exit 64;; esac\n'
        f'cat "{tmp_path}/out"; cat "{tmp_path}/err" >&2; exit {code}\n')
    stub.chmod(0o755)
    done = run(report["run"].replace("${{ steps.oom_window.outputs.since }}", since))
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stderr == "", done.stderr
    return done.stdout


@pytest.mark.parametrize("job", ["backend-sqlite", "backend-postgres"])
def test_a_red_backend_shard_ends_by_looking_for_a_host_oom(job):
    """The window opens before anything is installed or tested, and the look is the last
    step, on failure only.

    Sabotage: delete either step from a job, or drop `failure()`.
    """
    steps = _workflow()["jobs"][job]["steps"]
    window = next(i for i, s in enumerate(steps) if s.get("id") == "oom_window")
    assert str(steps[window - 1].get("uses", "")).startswith("actions/checkout@") and window == 1
    last = steps[-1]
    assert "scripts/host_oom.sh" in str(last.get("run", "")), last
    assert last["if"] == "failure() && steps.oom_window.outcome == 'success'"


@pytest.mark.parametrize("job", ["backend-sqlite", "backend-postgres"])
def test_a_host_oom_during_a_red_job_is_printed_in_its_log(job, tmp_path):
    """The kernel's own lines reach the log, and only the OOM ones, with the memory left."""
    said = _run_oom_step(job, tmp_path, out=_QUIET_KERNEL + _OOM_LINES)
    assert _OOM_LINES in said, said
    assert "::warning title=Host out of memory::" in said, said
    assert "MemAvailable:" in said, said
    assert "eth0" not in said, said


def test_an_oom_on_a_runner_without_its_drop_in_names_the_missing_limits(tmp_path):
    """GRPH-3064: run 51829059283's gw3 died in a global OOM on ms-s1-ubt-ci-10, whose unit
    had MemoryMax=infinity and OOMPolicy=stop; the log should say the runner, not the code,
    was out of bounds.

    Sabotage: drop `runner_unit_limits` from the OOM branch, or the infinity/continue test.
    """
    said = _run_oom_step("backend-postgres", tmp_path, out=_OOM_LINES, unit=_NO_DROP_IN)
    assert ("Runner unit actions.runner.asc-me-graphban.ms-s1-ubt-ci-10.service: "
            "MemoryMax=infinity OOMPolicy=stop") in said, said
    assert "::warning title=Runner has no memory drop-in::" in said, said
    assert "docs/ci-runners.md" in said, said


def test_an_oom_on_a_runner_with_its_drop_in_prints_the_limits_without_a_warning(tmp_path):
    said = _run_oom_step("backend-postgres", tmp_path, out=_OOM_LINES, unit=_DROP_IN)
    assert "MemoryMax=3221225472 OOMPolicy=continue" in said, said
    assert "Runner has no memory drop-in" not in said, said


@pytest.mark.parametrize("cgroup, unit, says", [
    ("0::/\n", _DROP_IN, "not found in this job's cgroup"),
    (_RUNNER_CGROUP, "", "its limits could not be read"),
])
def test_a_runner_unit_that_cannot_be_read_is_said_so(cgroup, unit, says, tmp_path):
    said = _run_oom_step("backend-postgres", tmp_path, out=_OOM_LINES, cgroup=cgroup, unit=unit)
    assert says in said and "Runner has no memory drop-in" not in said, said


@pytest.mark.parametrize("out", [_QUIET_KERNEL, "-- No entries --\n"])
def test_a_red_job_on_a_host_with_no_oom_prints_nothing_extra(out, tmp_path):
    assert _run_oom_step("backend-postgres", tmp_path, out=out) == ""


def test_group_trial_calls_ci_and_does_not_copy_the_suites():
    """GRPH-3612. The drain dispatches group-trial.yml; the suites stay in ci.yml."""
    trial = yaml.safe_load((REPO / ".github" / "workflows" / "group-trial.yml").read_text())
    on = trial[True]
    assert "workflow_dispatch" in on
    inputs = on["workflow_dispatch"]["inputs"]
    assert "base_sha" in inputs and "heads" in inputs
    jobs = trial["jobs"]
    assert jobs["suites"]["uses"] == "./.github/workflows/ci.yml"
    assert jobs["suites"]["with"]["trial"] is True
    text = (REPO / ".github" / "workflows" / "group-trial.yml").read_text()
    for copied in ("pytest", "pnpm test", "backend-sqlite", "attest_ci"):
        assert copied not in text, copied
    ci = _workflow()
    call = _trigger(WORKFLOW)["workflow_call"]["inputs"]
    assert "trial" in call and "checkout_sha" in call
    gate = yaml.safe_dump(ci["jobs"]["ci"])
    assert "inputs.trial" in gate
    assert "attest_ci.py" in gate
    assert "result" in jobs
    assert "attest_ci" not in yaml.safe_dump(jobs["result"])


def test_a_trial_run_does_not_share_main_concurrency():
    group = _workflow()["concurrency"]["group"]
    assert "inputs.trial" in group and "trial-" in group
    trial = yaml.safe_load((REPO / ".github" / "workflows" / "group-trial.yml").read_text())
    assert "inputs.nonce" in trial["concurrency"]["group"]
    assert trial["concurrency"]["cancel-in-progress"] is False


def test_required_ci_checkout_is_unchanged_outside_a_trial():
    """Empty checkout_sha leaves actions/checkout on its default ref, as today."""
    text = (REPO / ".github" / "workflows" / "ci.yml").read_text()
    assert "inputs.checkout_sha || github.sha" not in text
    ci = _workflow()
    skip = {"fleet-shadow", "security-scans"}
    for name, job in ci["jobs"].items():
        if name in skip:
            continue
        for step in job.get("steps") or []:
            uses = str(step.get("uses") or "")
            if not uses.startswith("actions/checkout"):
                continue
            ref = (step.get("with") or {}).get("ref")
            assert ref == "${{ inputs.checkout_sha }}", (name, ref)
    shadow = next(s for s in ci["jobs"]["fleet-shadow"]["steps"]
                  if str(s.get("uses", "")).startswith("actions/checkout"))
    assert "ref" not in (shadow.get("with") or {})
    scans = next(s for s in ci["jobs"]["security-scans"]["steps"]
                 if str(s.get("uses", "")).startswith("actions/checkout"))
    assert scans["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"


def test_group_trial_gives_write_only_to_merge_and_cleanup():
    trial = yaml.safe_load((REPO / ".github" / "workflows" / "group-trial.yml").read_text())
    assert trial["permissions"]["contents"] == "read"
    jobs = trial["jobs"]
    assert jobs["merge"]["permissions"]["contents"] == "write"
    assert jobs["cleanup"]["permissions"]["contents"] == "write"
    assert jobs["suites"]["permissions"]["contents"] == "read"
    assert jobs["result"]["permissions"]["contents"] == "read"


@pytest.mark.parametrize("err, code", [(_NO_ACCESS, 0), ("No journal files were opened.\n", 1)])
def test_a_kernel_log_that_cannot_be_read_is_not_reported_as_no_oom(err, code, tmp_path):
    """Exit 0 with a hint is how journalctl refuses a user outside its groups, so an empty
    answer there is "nobody looked", not "no OOM"."""
    said = _run_oom_step("backend-postgres", tmp_path, err=err, code=code)
    assert "could not be read" in said and err.strip() in said, said
    assert "::warning" not in said, said


# ---- the small check beside full CI (GRPH-3611, GRPH-P172 v1.1) -------------------------

_SMALL_PLAN = {
    "mode": "small",
    "tests": [{"path": "backend/tests/test_guard.py", "reasons": ["project-wide guard"]}],
    "reasons": ["backend/tests/test_guard.py: project-wide guard"],
    "left_out": [],
    "full_run_in_group": [],
}
_GUARD_FAILED = "FAILED tests/test_guard.py::test_g - boom\n"
_OTHER_FAILED = "FAILED tests/test_other.py::test_o - boom\n"


def _backend_job(conclusion="success", *, minutes=10, pytest_minutes=None, job_id=None):
    job = {"name": "Backend tests (SQLite) (1/3)", "conclusion": conclusion,
           "started_at": "2027-01-01T00:00:00Z",
           "completed_at": f"2027-01-01T00:{minutes:02d}:00Z"}
    if job_id:
        job["id"] = job_id
    if pytest_minutes is not None:
        job["steps"] = [{"name": "pytest (this shard)", "conclusion": conclusion,
                         "started_at": "2027-01-01T00:00:00Z",
                         "completed_at": f"2027-01-01T00:{pytest_minutes:02d}:00Z"}]
    return job


def _pr_run(n, klass="passed", *, day=1, full=600.0, small=60.0, **more):
    """One collected PR record, as `--small-check` writes it."""
    return {"commit": f"c{n}", "run_id": 1000 + n, "class": klass,
            "at": f"2027-01-{day:02d}T00:00:00Z", "failed": [], "caught": [],
            "left_to_group": [],
            "cost": {"full_backend_seconds": full, "small_check_seconds": small}, **more}


def test_the_replay_puts_every_failed_head_in_exactly_one_class():
    """Acceptance: every recorded failed head is in one class, and the totals add up.

    Sabotage: drop a class from CLASSES, or leave a head unclassified, and the totals
    no longer equal the number of heads.
    """
    heads = [
        {"commit": "aaa", "plan": _SMALL_PLAN, "log_complete": True, "log": _GUARD_FAILED},
        {"commit": "bbb", "plan": _SMALL_PLAN, "log_complete": True, "log": _OTHER_FAILED},
        {"commit": "ccc", "plan": _SMALL_PLAN, "log_complete": True,
         "jobs": [_backend_job("cancelled")],
         "log": "The job has exceeded the maximum execution time of 15 minutes\n"},
        {"commit": "ddd", "plan": _SMALL_PLAN, "log_complete": True,
         "log": "FAILED tests/test_migrate.py::test_heads - Multiple head revisions are present\n"},
        {"commit": "eee", "plan": _SMALL_PLAN, "failed_tests": ["tests/test_other.py::test_o"],
         "recorded_total": 4, "log_complete": False},
    ]
    replay = fleet_shadow.replay_heads(heads)
    classes = [row["class"] for row in replay["heads"]]
    assert classes == ["caught", "left_to_group", "host_fault", "migration_heads", "incomplete"]
    assert set(classes) <= set(fleet_shadow.CLASSES)
    counts = replay["counts"]
    assert counts["totals_add_up"] is True
    assert counts["total"] == counts["heads"] == 5
    assert sum(counts[name] for name in fleet_shadow.CLASSES) == 5
    left = next(row for row in replay["heads"] if row["class"] == "left_to_group")
    assert left["left_to_group"] == ["tests/test_other.py::test_o"]
    assert replay["left_out_most_often"] == {"tests/test_other.py::test_o": 1}


def test_the_replay_has_one_row_for_each_head_however_many_runs_failed_on_it():
    """Two failed runs of one commit are one head. A real failure in one run outranks a
    machine fault in the other, and the totals count heads, not runs."""
    replay = fleet_shadow.replay_heads([
        {"commit": "aaa", "run_id": 1, "plan": _SMALL_PLAN, "jobs": [_backend_job("cancelled")]},
        {"commit": "aaa", "run_id": 2, "plan": _SMALL_PLAN, "log_complete": True,
         "log": _OTHER_FAILED},
        {"commit": "bbb", "run_id": 3, "plan": _SMALL_PLAN, "log_complete": True,
         "log": _GUARD_FAILED},
    ])
    assert [(r["commit"], r["class"], r["failed_runs"]) for r in replay["heads"]] == [
        ("aaa", "left_to_group", 2), ("bbb", "caught", 1)]
    assert replay["heads"][0]["run_ids"] == [1, 2]
    assert replay["counts"]["heads"] == 2 and replay["counts"]["totals_add_up"] is True


def test_a_partial_name_list_without_a_log_is_incomplete_unless_a_named_test_was_selected():
    """Records keep only the first few names. Without the log, left-to-group cannot be proved."""
    incomplete = fleet_shadow.classify_head(
        plan=_SMALL_PLAN, failed_tests=["tests/test_other.py::test_o"],
        recorded_total=6, log_complete=False)
    assert incomplete["class"] == "incomplete"
    unread = fleet_shadow.classify_head(
        plan=_SMALL_PLAN, failed_tests=[], log="", log_complete=False,
        jobs=[_backend_job("failure")])
    assert unread["class"] == "incomplete"
    assert "job log was not read" in unread["why"]
    caught = fleet_shadow.classify_head(
        plan=_SMALL_PLAN, failed_tests=["tests/test_guard.py::test_g"],
        recorded_total=6, log_complete=False)
    assert caught["class"] == "caught"
    # A shard stopped by its time limit may hide a selected failure: the names are not whole.
    cut_short = fleet_shadow.classify_head(
        plan=_SMALL_PLAN, failed_tests=[], log=_OTHER_FAILED, log_complete=True,
        jobs=[_backend_job("failure"), _backend_job("cancelled")])
    assert cut_short["class"] == "incomplete"
    assert "stopped before it finished" in cut_short["why"]


def test_a_job_log_is_read_through_githubs_redirect_to_storage():
    """Bounce point 1. GitHub answers a job-log request with a redirect to blob storage,
    and storage refuses a request that carries GitHub's token. The token goes to the first
    host only, and the log comes back.

    Sabotage: put the token in the ordinary headers and storage answers 401: no log is read,
    and every failed head reads as incomplete.
    """
    import http.server
    import threading

    seen = {}

    class Forge(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen[self.path] = self.headers.get("Authorization")
            if self.path == "/jobs/7/logs":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/blob")
                self.end_headers()
            elif self.headers.get("Authorization"):
                self.send_response(401)
                self.end_headers()
            else:
                body = ("2027-01-01T00:00:00.0000000Z " + _OTHER_FAILED).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Forge)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        text = fleet_shadow._github_text(
            f"http://127.0.0.1:{server.server_port}/jobs/7/logs", "the-token")
    finally:
        server.shutdown()
        server.server_close()
    assert seen["/jobs/7/logs"] == "Bearer the-token"
    assert seen["/blob"] is None, "the token followed the redirect to storage"
    assert text is not None, "the job log was not read"
    assert fleet_shadow.failing_ids(text) == ["tests/test_other.py::test_o"]


def test_each_red_backend_log_is_read_and_an_unread_one_is_named():
    """A log that was not read is named with its reason, and the names are then not whole."""
    jobs = [_backend_job("failure", job_id=7), _backend_job("failure", job_id=8),
            _backend_job("success", job_id=9),
            {"name": "Fleet supervisor tests", "conclusion": "failure", "id": 10}]
    asked = []

    def fetch(url, token):
        asked.append(url)
        return None if url.endswith("/8/logs") else "x\n" * 1000 + _OTHER_FAILED

    logs = fleet_shadow.fetch_job_logs(jobs, "o/r", "tok", fetch=fetch)
    assert [u.rsplit("/", 2)[1] for u in asked] == ["7", "8"], "only red backend jobs are read"
    assert (logs["asked"], logs["read"], logs["complete"]) == (2, 1, False)
    assert logs["unread"][0]["job"] == "Backend tests (SQLite) (1/3)"
    assert logs["text"] == _OTHER_FAILED.strip(), "only the lines that decide a class are kept"
    no_token = fleet_shadow.fetch_job_logs(jobs, "o/r", "", fetch=fetch)
    assert no_token["read"] == 0 and "no token" in no_token["unread"][0]["why"]
    slow = fleet_shadow.fetch_job_logs(jobs, "o/r", "tok", fetch=fetch, budget=10,
                                       clock=iter([0, 0, 60, 60]).__next__)
    assert slow["read"] == 1 and "ran out" in slow["unread"][0]["why"]


def test_the_replay_lists_every_day_since_the_start_and_keeps_only_failed_backend_runs(
        monkeypatch):
    """Bounce point 2. The newest 100 failed runs reached back two days. Every day since the
    start is listed, and a failed run whose backend jobs passed is not a head."""
    import datetime

    urls = []
    monkeypatch.setattr(fleet_shadow, "_pages",
                        lambda url, token, key, **kw: (urls.append(url) or ([], "")))
    fleet_shadow.list_runs("o/r", "tok", since="2026-12-17", status="failure",
                           today=datetime.date(2026, 12, 19))
    assert [u.split("created=")[1] for u in urls] == ["2026-12-17", "2026-12-18", "2026-12-19"]
    assert all("status=failure" in u for u in urls)

    runs = [{"id": 1, "head_sha": "aaa", "created_at": "2026-12-18T00:00:00Z"},
            {"id": 2, "head_sha": "bbb", "created_at": "2026-12-18T00:00:00Z"}]
    jobs = {1: [_backend_job("failure", job_id=7)],
            2: [_backend_job("success"), {"name": "Frontend", "conclusion": "failure"}]}
    monkeypatch.setattr(fleet_shadow, "list_runs",
                        lambda repo, token, **kw: (runs if kw["status"] == "failure" else [], []))
    monkeypatch.setattr(fleet_shadow, "run_jobs", lambda repo, rid, token, attempt=None:
                        (jobs[rid], ""))
    monkeypatch.setattr(fleet_shadow, "_fetch_log", lambda url, token: (_GUARD_FAILED, ""))
    got = fleet_shadow.collect_failed_heads("o/r", since="2026-12-17", token="tok")
    assert [h["commit"] for h in got["heads"]] == ["aaa"]
    assert (got["runs_seen"], got["not_backend"]) == (2, 1)
    assert (got["partial"], got["not_read"], got["superseded"]) == (False, 0, 0)
    head = got["heads"][0]
    assert head["log_complete"] is True and head["logs"]["read"] == 1
    assert head["failed_tests"] == ["tests/test_guard.py::test_g"]


def test_recorded_failed_heads_come_in_through_the_records_file(tmp_path):
    """Bounce point 2. The recorded heads are the failed `suite_green` receipts on items.
    `--records` takes the saved `search_items fields=full` reply. A head whose commit is not
    in the checkout says so, and is incomplete rather than guessed."""
    import attest_ci  # the writer of these receipts: the reader is pinned to what it writes

    def receipt(letter, at="2026-12-20T00:00:00+00:00", **said):
        made = attest_ci.failed_attestation(
            commit=letter * 40, branch="b", run_url="https://github.com/o/r/actions/runs/77",
            run_attempt="2", **{"tests": [], **said})
        return {**made, "recorded_at": at}

    killed = ("Backend tests (Postgres + pgvector) (2/4) timed out — killed by its 30-minute "
              "timeout-minutes, not a test failure")
    items = {"results": [
        {"id": "GRPH-1", "evidence": [
            receipt("a", jobs=["backend-sqlite"], tests=["tests/test_other.py::test_o"],
                    errors={"tests/test_other.py::test_o": "AssertionError: a; b"}),
            receipt("b", jobs=["backend-postgres", "fleet"], total=9,
                    tests=["tests/test_other.py::test_o", "tests/test_more.py::test_m"]),
            receipt("c", jobs=["frontend"]),
            receipt("d", jobs=["backend-sqlite"], at="2026-12-01T00:00:00+00:00"),
            {"kind": "attestation", "commit": "e" * 40,
             "predicates": [{"name": "suite_green", "passed": True, "detail": "green"}]}]},
        {"id": "GRPH-2", "evidence": [
            receipt("f", jobs=["backend-postgres", "fleet"],
                    killed=["Fleet supervisor tests timed out", killed])]},
    ]}
    heads, stats = fleet_shadow.heads_from_records(items, since="2026-12-17")
    assert [h["commit"][0] for h in heads] == ["a", "b", "f"]
    assert stats == {"items": 2, "failed_receipts": 5, "before_since": 1, "undated": 0,
                     "not_backend": 1, "heads": 3, "first_date": "2026-12-20",
                     "last_date": "2026-12-20"}
    first, second, third = heads
    assert (first["run_id"], first["run_attempt"]) == (77, 2)
    assert first["recorded_total"] == 1, "one name and no total: the receipt named them all"
    assert second["recorded_total"] == 9
    assert third["jobs"] == [{"name": killed, "conclusion": "cancelled"}], (
        "only the killed backend job is kept")
    assert second["failing_jobs"] == ["backend-postgres", "fleet"]

    records = tmp_path / "records.json"
    records.write_text(json.dumps(items))
    out = tmp_path / "replay.json"
    assert fleet_shadow.main(["--replay", "--records", str(records), "--repo", str(REPO),
                              "--out", str(out)]) == 0
    replay = json.loads(out.read_text())
    assert replay["counts"]["heads"] == 3 and replay["counts"]["totals_add_up"] is True
    rows = {row["commit"][0]: row for row in replay["heads"]}
    assert rows["a"]["class"] == "incomplete"
    assert "is not in this checkout" in rows["a"]["why"]
    assert rows["f"]["class"] == "host_fault", "a time limit needs no commit to be classed"
    assert replay["collection"]["records"]["not_backend"] == 1


def test_the_small_check_comparison_is_a_step_of_the_gate_and_adds_no_job():
    """Acceptance: no new check on the PR, and the comparison cannot change its result.

    A new job would appear in the fleet's check rollup. A pending advisory job holds the
    PR; a failed one reads as red. The comparison is a step of `CI`, continues on error,
    has a time limit, and runs no test.
    """
    jobs = _workflow()["jobs"]
    assert "small-check" not in jobs
    gate = jobs["ci"]
    step = next(s for s in gate["steps"]
                if s.get("name") == "Compare the small check with this run's full results")
    assert step.get("continue-on-error") is True
    assert "always()" in str(step.get("if"))
    assert "pull_request" in str(step.get("if"))
    run = step.get("run") or ""
    assert "pytest" not in run
    assert "scan_ci.py --backend-plan" in run
    assert "fleet_shadow.py --small-check" in run
    assert "--run-id" in run and "--run-attempt" in run, "the record names its run"
    assert "attest_ci" not in run
    assert "GRAPHBAN_GATE_KEY" not in (step.get("env") or {})
    # Bounce point 10: a slow download cannot hold the PR. The script's own budget for
    # reading logs ends well inside the step's limit, so the record is still written.
    limit = step.get("timeout-minutes")
    assert isinstance(limit, int) and limit <= 5
    assert fleet_shadow.LOG_BUDGET + fleet_shadow.LOG_TIMEOUT < limit * 60 - 60
    upload = next(s for s in gate["steps"] if s.get("uses") == "actions/upload-artifact@v4"
                  and (s.get("with") or {}).get("name") == fleet_shadow.ARTIFACT)
    assert upload.get("continue-on-error") is True
    assert upload["with"].get("overwrite") is True, "a rerun replaces its record"
    assert isinstance(upload.get("timeout-minutes"), int)


def test_only_the_gate_job_may_read_the_runs_jobs_and_logs():
    """Bounce point 1. The default token cannot read a job log. The gate job asks for that
    and for the checkout, and no other job of the workflow is given it."""
    workflow = _workflow()
    assert workflow["jobs"]["ci"]["permissions"] == {"contents": "read", "actions": "read"}
    others = {name for name, job in workflow["jobs"].items()
              if name != "ci" and "actions" in (job.get("permissions") or {})}
    assert others == set()
    assert "actions" not in (workflow.get("permissions") or {})


def test_the_small_check_record_never_fails_its_step(tmp_path):
    out = tmp_path / "record.json"
    code = fleet_shadow.main(["--small-check", "--plan-file", str(tmp_path / "absent.json"),
                              "--needs-json", "not json", "--out", str(out)])
    assert code == 0
    record = json.loads(out.read_text())
    assert record["runs_no_test"] is True
    assert record["left_to_group_is_fault"] is False
    assert record["suite_green"] == "never emitted by this comparison"
    assert record["class"] == "incomplete", "no result read is not a pass"
    assert record["job_list"]["read"] is False


def test_the_record_of_a_run_names_its_run_and_reads_the_red_jobs_logs(tmp_path, monkeypatch,
                                                                       capsys):
    """The step's own path: the run's jobs and each red backend job's log come from GitHub,
    and the record names head, run and attempt so the collection keeps one per head and run.

    Sabotage: drop the log read from `_small_main` and the class is incomplete.
    """
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(_SMALL_PLAN))
    asked = []
    monkeypatch.setattr(fleet_shadow, "run_jobs", lambda repo, rid, token, attempt=None: (
        asked.append((repo, rid, attempt)) or [_backend_job("failure", job_id=7)], ""))
    monkeypatch.setattr(fleet_shadow, "_fetch_log", lambda url, token: (_OTHER_FAILED, ""))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    out = tmp_path / "record.json"
    needs = json.dumps({"backend-sqlite": {"result": "failure"}})
    assert fleet_shadow.main([
        "--small-check", "--plan-file", str(plan), "--needs-json", needs,
        "--github-repo", "o/r", "--run-id", "55", "--run-attempt", "2", "--token", "tok",
        "--head", "abc", "--base", "def", "--repo", str(REPO), "--out", str(out)]) == 0
    record = json.loads(out.read_text())
    assert "::notice title=Small check beside full CI::class left_to_group" in (
        capsys.readouterr().out)
    assert asked == [("o/r", "55", "2")]
    assert (record["commit"], record["run_id"], record["run_attempt"]) == ("abc", "55", "2")
    assert record["class"] == "left_to_group"
    assert record["logs"] == {"asked": 1, "read": 1, "unread": [], "complete": True}
    assert "text" not in record["logs"]
    # The record, the step summary and the run's annotations all say the job list was read.
    assert record["job_list"] == {"read": True, "jobs": 1, "backend_jobs": 1, "why": "",
                                  "said": "read, 1 jobs, 1 of them backend test jobs"}
    assert record["backend_jobs_finished"] is True and record["run_cancelled"] is False
    notice = fleet_shadow._notice(record)
    assert notice.startswith("class left_to_group; the run's job list: read, 1 jobs")
    assert "job logs read 1 of 1" in notice and "\n" not in notice


def test_a_failure_left_to_the_group_is_recorded_and_is_not_a_fault():
    record = fleet_shadow.compare_small_check(
        _SMALL_PLAN, log=_OTHER_FAILED, log_complete=True,
        jobs=[_backend_job("failure")])
    assert record["failed"] == ["tests/test_other.py::test_o"]
    assert record["left_to_group"] == ["tests/test_other.py::test_o"]
    assert record["caught"] == []
    assert record["class"] == "left_to_group"
    assert record["left_to_group_is_fault"] is False
    assert record["list"] == ["backend/tests/test_guard.py"]
    assert record["reasons"]


def test_small_check_time_uses_the_shard_weights_and_counts_files_without_one():
    """Bounce point 5. Guards are about a tenth of the test files and a sixth of the test
    time, so a share by file count is too low. The share comes from the shard weights. A
    file with no weight counts as the median, and is counted.

    Sabotage: take the share from the number of files and the estimate is 120 s, not 450.
    """
    tests = [f"backend/tests/test_{name}.py" for name in ("guard", "a", "b", "c", "new")]
    weights = {"tests/test_guard.py": 30.0, "tests/test_a.py": 2.0, "tests/test_b.py": 4.0,
               "tests/test_c.py": 2.0}  # test_new.py has no weight: median 3.0
    cost = fleet_shadow.estimate_seconds(
        _SMALL_PLAN, [_backend_job(minutes=10)], weights=weights, all_tests=tests)
    assert cost["share"] == round(30 / 41, 4)
    assert cost["share_basis"] == "backend/tests/shard_weights.json"
    assert (cost["unweighted_files"], cost["unweighted_selected"]) == (1, 0)
    assert cost["unweighted_counted_as"] == 3.0
    assert cost["small_check_seconds"] == round(600 * 30 / 41, 1)

    # Where the pytest step was timed, the share applies to it, and each engine's job
    # still pays its setup: 480 s of tests, 120 s of setup in one job.
    timed = fleet_shadow.estimate_seconds(
        _SMALL_PLAN, [_backend_job(minutes=10, pytest_minutes=8)], weights=weights,
        all_tests=tests)
    assert (timed["test_seconds"], timed["setup_seconds"]) == (480.0, 120.0)
    assert timed["small_check_seconds"] == round(480 * 30 / 41 + 120 * 2, 1)

    plan = {"mode": "small", "tests": [{"path": "backend/tests/test_new.py"}]}
    bare = fleet_shadow.estimate_seconds(plan, [_backend_job()], weights=weights,
                                         all_tests=tests)
    assert bare["unweighted_selected"] == 1 and bare["share"] == round(3 / 41, 4)

    real = fleet_shadow.read_weights(REPO)
    assert real, "backend/tests/shard_weights.json was not read"
    share = fleet_shadow.weight_share([], fleet_shadow.backend_test_files(REPO), real)
    assert share["test_files"] > 100 and share["unweighted_files"] < share["test_files"] // 10
    report = fleet_shadow.report(None, [
        _pr_run(1, cost={**cost, "full_backend_seconds": 600.0}),
        _pr_run(2, cost={**bare, "full_backend_seconds": 600.0})])
    assert report["unweighted"] == {"runs_with_an_unweighted_selected_file": 1,
                                    "most_selected_files_without_a_weight": 1,
                                    "most_test_files_without_a_weight": 1}


def test_the_replay_gives_no_rate_and_is_never_added_to_the_pr_runs():
    """Bounce point 3. The replay holds only failed heads, so it has no rate of its own.
    With 100 passing PR runs, 10 left-to-group heads in the replay gave a chance of 0.1,
    and 120 gave 1.2. The chance comes from PR runs alone.

    Sabotage: add the replay's left-to-group count to the PR count and the chance is 0.1.
    """
    replay = fleet_shadow.replay_heads(
        [{"commit": f"r{n}", "plan": _SMALL_PLAN, "log_complete": True, "log": _OTHER_FAILED}
         for n in range(120)])
    assert replay["counts"]["left_to_group"] == 120
    present = [_pr_run(n, day=1 + n % 9) for n in range(100)]
    report = fleet_shadow.report(replay, present)
    assert report["p_left_to_group"] == 0.0
    assert report["left_to_group"] == 0 and report["real_failures"] == 0
    assert {size: rate["total"] for size, rate in report["group_fail_rate"].items()} == {
        "1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 0.0}
    assert report["replay"]["left_to_group"] == 120, "the replay is reported, apart"
    assert report["replay"]["real_failures"] == 120
    alone = fleet_shadow.report(replay, [])
    assert alone["p_left_to_group"] is None and alone["group_fail_rate"] == {}
    assert alone["machine_time_per_merged_change"] == {}


def test_a_run_the_small_check_would_stop_is_not_left_to_the_group():
    """Bounce point 4. A run with one test caught and one left out is stopped by the small
    check, so it never reaches a group. Ten such PRs gave a chance of 0.1 and give 0.

    Sabotage: count every run that lists a left-out test and the chance is 0.1.
    """
    both = fleet_shadow.compare_small_check(
        _SMALL_PLAN, log=_GUARD_FAILED + _OTHER_FAILED, log_complete=True,
        jobs=[_backend_job("failure")])
    assert both["class"] == "caught"
    assert both["caught"] and both["left_to_group"], "both lists are still recorded"
    present = [_pr_run(n, day=1 + n % 9) for n in range(90)]
    present += [{**both, "commit": f"x{n}", "run_id": n, "at": "2027-01-02T00:00:00Z"}
                for n in range(10)]
    report = fleet_shadow.report(None, present)
    assert report["runs"] == 100
    assert (report["real_failures"], report["caught"], report["left_to_group"]) == (10, 10, 0)
    assert report["p_left_to_group"] == 0.0
    assert report["left_out_most_often"] == {}, "only runs left to the group are listed"


def test_a_failed_groups_cost_is_divided_among_its_members():
    """Bounce point 6. A failed group is split by running each member alone, as the trial
    does: `size` more full runs, divided among `size` members. The cost was a fixed two full
    runs per change at every size.

    Sabotage: charge each change two full runs for a failed group and size 4 reads 622.7.
    """
    present = [_pr_run(n, day=1 + n % 9) for n in range(90)]
    present += [_pr_run(100 + n, "left_to_group", left_to_group=["tests/test_other.py::t"])
                for n in range(10)]
    report = fleet_shadow.report(None, present)
    assert report["p_left_to_group"] == 0.1
    assert (report["today_machine_seconds"], report["small_check_seconds"]) == (600.0, 60.0)
    assert report["machine_time_per_merged_change"]["4"] == round(
        60 + (150 + (1 - 0.9 ** 4) * 600) / 0.9 ** 4, 1) == 603.1
    assert [fleet_shadow.split_runs(n) for n in (1, 2, 3, 4, 5)] == [0, 2, 3, 4, 5]
    for size in (2, 3, 4, 5):
        fail = 1 - 0.9 ** size
        cost = report["group_cost"][str(size)]
        assert cost["failed_group_runs"] == size
        # `size` full runs among `size` members: one full run each, and only when it fails.
        assert cost["failed_group_seconds_per_change"] == 600.0
        assert cost["p_group_fails"] == round(fail, 4)
        # Each group a change enters costs its share of the run and of a split; it enters
        # groups until one passes.
        expect = 60 + (600 / size + fail * 600) / (1 - fail)
        assert report["machine_time_per_merged_change"][str(size)] == round(expect, 1)
    alone = report["group_cost"]["1"]
    assert alone["failed_group_runs"] == 0 and alone["failed_group_seconds_per_change"] == 0
    assert report["machine_time_per_merged_change"]["1"] == round(60 + 600 / 0.9, 1)
    assert report["left_out_most_often"] == {"tests/test_other.py::t": 10}


def test_the_trials_group_sizes_and_failure_rate_enter_the_estimate():
    """Bounce point 7. Trial groups hold changes that each passed the full suite alone, so
    the trial's failure rate is what changes cause together. It adds to the groups the
    small check leaves a failure to. A size the trial did not record is scaled from the
    sizes it did, and the report says which.
    """
    trial = {"results": [
        {"group": ["A", "B"], "outcome": "passed"}, {"group": ["C", "D"], "outcome": "passed"},
        {"group": ["E", "F"], "outcome": "passed"}, {"group": ["G", "H"], "outcome": "failed"},
        {"group": ["I", "J", "K"], "outcome": "conflict"},
        {"group": ["P", "Q", "R"], "outcome": "passed"},
        {"group": ["L", "M"], "outcome": "stale"}, {"group": ["N", "O"], "outcome": "unknown"}]}
    present = [_pr_run(n, day=1 + n % 9) for n in range(100)]
    plain = fleet_shadow.report(None, present)
    tried = fleet_shadow.report(None, present, trial=trial)
    assert tried["trial"] == {"recorded": True, "groups": 6, "failed": 2, "fail_rate": 0.3333,
                              "sizes": {"2": {"ran": 4, "failed": 1},
                                        "3": {"ran": 2, "failed": 1}}}
    two = tried["group_fail_rate"]["2"]
    assert two["from_changes_failing_together"] == 0.25 and two["total"] == 0.25
    assert two["failing_together_from"] == "the trial's 4 groups of 2"
    four = tried["group_fail_rate"]["4"]
    assert 0 < four["total"] < 1 and "scaled from the trial's 6 groups" in four[
        "failing_together_from"]
    assert plain["group_fail_rate"]["2"]["total"] == 0.0
    assert "no group" in plain["group_fail_rate"]["2"]["failing_together_from"]
    assert tried["machine_time_per_merged_change"]["2"] == round(
        60 + (300 + 0.25 * 600) / 0.75, 1)
    assert tried["machine_time_per_merged_change"]["2"] > plain[
        "machine_time_per_merged_change"]["2"]
    # The trial formed four pairs and two groups of three: 8 changes in pairs, 6 in threes.
    machine = tried["machine_time_per_merged_change"]
    assert machine["3"] == round(60 + (200 + 0.5 * 600) / 0.5, 1)
    assert tried["machine_time_at_the_trial_group_sizes"] == round(
        (8 * machine["2"] + 6 * machine["3"]) / 14, 1)
    assert plain["machine_time_at_the_trial_group_sizes"] is None


def test_the_report_shows_the_switch_progress_for_each_group_size():
    """Acceptance: days, runs, real failures, caught, left to the group, machine time.

    Bounce point 9: groups start at 3 and can be raised to 4 or 5, so readiness is reported
    for each of those sizes, by name.
    """
    present = [_pr_run(n, day=1 + n % 9) for n in range(99)]
    present += [_pr_run(200, "caught"), _pr_run(201, "left_to_group"),
                _pr_run(202, "host_fault"), _pr_run(203, "incomplete")]
    report = fleet_shadow.report(None, present)
    for key in ("days", "runs", "real_failures", "caught", "left_to_group",
                "machine_time_per_merged_change", "group_fail_rate"):
        assert key in report, key
    assert (report["days"], report["runs"], report["records"]) == (8, 101, 103)
    assert (report["real_failures"], report["caught"], report["left_to_group"]) == (2, 1, 1)
    assert (report["undecided"], report["decided_runs"]) == (2, 101)
    assert report["not_counted"] == {"superseded": 0, "host_fault": 1, "incomplete": 1,
                                     "unfinished": 0, "other": 0, "total": 2}
    assert set(report["group_fail_rate"]) == {"1", "2", "3", "4", "5"}
    switch = report["switch"]
    assert (switch["days_needed"], switch["runs_needed"]) == (7, 100)
    assert set(switch["sizes"]) == {"3", "4", "5"}
    assert [switch["sizes"][k]["group_size"] for k in ("3", "4", "5")] == [3, 4, 5]
    machine = report["machine_time_per_merged_change"]
    assert machine["3"] > machine["4"] > machine["5"]
    # Half of 600 s is 300: a small check of 60 s reaches it at three and above.
    assert switch["ready_sizes"] == [3, 4, 5] and switch["smallest_ready_size"] == 3
    assert switch["ready"] is True
    assert report["left_to_group_is_fault"] is False

    heavy = fleet_shadow.report(None, [{**r, "cost": {"full_backend_seconds": 600.0,
                                                      "small_check_seconds": 110.0}}
                                       for r in present])
    assert heavy["switch"]["ready_sizes"] == [4, 5]
    assert heavy["switch"]["sizes"]["3"]["ready"] is False
    assert heavy["switch"]["smallest_ready_size"] == 4
    summary = fleet_shadow._report_summary(heavy)
    assert "switch ready at group size 3: False" in summary
    assert "switch ready at group size 4: True" in summary

    early = fleet_shadow.report(None, present[:50])
    assert early["switch"]["ready"] is False and early["switch"]["ready_sizes"] == []
    short = fleet_shadow.report(None, [{**r, "at": "2027-01-01T00:00:00Z"} for r in present])
    assert short["days"] == 0 and short["switch"]["ready"] is False


def test_the_collection_joins_one_record_for_each_head_and_run(monkeypatch, tmp_path):
    """Bounce point 8. Each PR run uploads one `small-check` artifact, and the report needs
    one list. `--collect` downloads and joins them, one record per head and run, and counts
    the expired ones and the runs that left none.

    Sabotage: keep every downloaded record and the rerun of one run is counted twice.
    """
    import io
    import zipfile

    def zipped(record):
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as archive:
            archive.writestr("small-check.json", json.dumps(record))
        return body.getvalue()

    def artifact(n, run, *, expired=False, day=2):
        return {"id": n, "expired": expired, "created_at": f"2027-01-{day:02d}T00:00:00Z",
                "archive_download_url": f"https://api.github.com/artifacts/{n}/zip",
                "workflow_run": {"id": run, "head_sha": f"sha{run}"}}

    bodies = {
        "https://api.github.com/artifacts/1/zip": zipped(
            {"commit": "sha10", "run_id": "10", "class": "passed", "at": "2027-01-02T01:00:00Z"}),
        "https://api.github.com/artifacts/2/zip": zipped(
            {"commit": "sha10", "run_id": "10", "class": "caught", "at": "2027-01-02T00:30:00Z"}),
        "https://api.github.com/artifacts/3/zip": zipped({"class": "left_to_group"}),
        "https://api.github.com/artifacts/5/zip": b"not a zip",
    }
    artifacts = [artifact(1, 10), artifact(2, 10), artifact(3, 11), artifact(4, 12, expired=True),
                 artifact(5, 13)]
    monkeypatch.setattr(fleet_shadow, "_pages", lambda url, token, key, **kw: (artifacts, ""))
    monkeypatch.setattr(fleet_shadow, "_github_bytes",
                        lambda url, token="", **kw: (bodies[url], ""))
    runs = [{"id": n} for n in (10, 11, 12, 13, 14, 15)]
    monkeypatch.setattr(fleet_shadow, "list_runs", lambda repo, token, **kw: (
        (runs if kw["status"] == "success" else []), []))
    jobs = {14: [_backend_job("success")], 15: [_backend_job("skipped")]}
    monkeypatch.setattr(fleet_shadow, "run_jobs",
                        lambda repo, rid, token, attempt=None: (jobs[rid], ""))
    joined = fleet_shadow.collect_small_checks("o/r", "tok")
    assert joined["counts"] == {"artifacts": 5, "expired": 1, "unreadable": 1, "duplicates": 1,
                                "records": 2, "pr_runs": 6, "missing": 1,
                                "no_backend_change": 1, "superseded": 0, "from_cache": 0,
                                "not_read": 0}
    assert joined["partial"] is True, "an artifact that could not be read is said"
    assert joined["since"] == "2027-01-02"
    assert [(r["commit"], str(r["run_id"]), r["class"]) for r in joined["records"]] == [
        ("sha11", "11", "left_to_group"), ("sha10", "10", "passed")]
    assert len(joined["unread"]) == 1 and "artifact 5" in joined["unread"][0]

    # The joined file is what --report reads.
    present = tmp_path / "present.json"
    out = tmp_path / "joined.json"
    assert fleet_shadow.main(["--collect", "--github-repo", "o/r", "--token", "tok",
                              "--out", str(out)]) == 0
    present.write_text(out.read_text())
    report_out = tmp_path / "report.json"
    assert fleet_shadow.main(["--report", "--present-file", str(present),
                              "--out", str(report_out)]) == 0
    report = json.loads(report_out.read_text())
    assert report["runs"] == 2 and report["left_to_group"] == 1


def test_dropping_a_replay_class_makes_the_totals_fail():
    """Sabotage of the caller: a head whose class is missing must not look like a clean total."""
    replay = fleet_shadow.replay_heads([
        {"commit": "aaa", "plan": _SMALL_PLAN, "log_complete": True, "log": _GUARD_FAILED},
    ])
    replay["heads"][0]["class"] = "not-a-class"
    counts = fleet_shadow._count_classes(replay["heads"])
    assert counts["totals_add_up"] is False
    assert counts["total"] != counts["heads"]


# ---- second review of GRPH-3611: completed runs, unread logs, the request limit ---------

def _limits(left, limit=5000):
    return {"x-ratelimit-remaining": str(left), "x-ratelimit-limit": str(limit)}


def test_only_a_completed_run_counts_towards_the_switch():
    """A newer push cancels a PR's older run, and the `CI` job still runs there and leaves
    a record. 40 passed runs of 3,000 s plus 60 cancelled ones of 300 s read as 100 runs,
    300 s today, and a switch that was ready. The owner's bar is 100 COMPLETED runs.

    Sabotage: count every record towards `runs` and the 60 cancelled runs make the hundred.
    """
    passed = [_pr_run(n, day=1 + n % 9, full=3000.0, small=600.0) for n in range(40)]
    cancelled = [{"commit": f"x{n}", "run_id": 5000 + n, "class": "superseded",
                  "run_cancelled": True, "backend_jobs_finished": False,
                  "at": f"2027-01-{20 + n % 9:02d}T00:00:00Z",
                  "cost": {"full_backend_seconds": 300.0, "small_check_seconds": 30.0}}
                 for n in range(60)]
    report = fleet_shadow.report(None, passed + cancelled)
    assert report["runs"] == 40, "a cancelled run is not a completed run"
    assert report["today_machine_seconds"] == 3000.0
    assert report["small_check_seconds"] == 600.0
    assert report["switch"]["ready"] is False and report["switch"]["runs"] == 40
    assert report["days"] == 8, "the days span the counted runs, not the cancelled ones"
    assert report["records"] == 100 and report["superseded"] == 60
    assert report["not_counted"] == {"superseded": 60, "host_fault": 0, "incomplete": 0,
                                     "unfinished": 0, "other": 0, "total": 60}
    alone = fleet_shadow.report(None, passed)
    for key in ("runs", "days", "today_machine_seconds", "p_left_to_group",
                "machine_time_per_merged_change"):
        assert report[key] == alone[key], key
    summary = fleet_shadow._report_summary(report)
    assert "completed PR runs with backend changes: 40 (need 100) of 100 records" in summary
    assert "superseded by a newer push 60" in summary

    # The hundred is reached by completed runs only, and then it is ready.
    full = [_pr_run(n, day=1 + n % 9, full=3000.0, small=600.0) for n in range(100)]
    assert fleet_shadow.report(None, full + cancelled)["switch"]["ready"] is True

    # What the step writes for a cancelled run, whatever its jobs say.
    record = fleet_shadow.compare_small_check(
        _SMALL_PLAN, jobs=[_backend_job("cancelled", minutes=5), _backend_job("success")],
        needs={"backend-sqlite": {"result": "cancelled"}}, run_cancelled=True)
    assert (record["class"], record["run_cancelled"]) == ("superseded", True)
    assert record["backend_jobs_finished"] is False
    assert fleet_shadow.is_completed_run(record) is False

    # Host-fault and incomplete runs, and a decided run with a shard that did not finish,
    # are not completed runs either. Each is counted apart.
    stopped = fleet_shadow.compare_small_check(
        _SMALL_PLAN, log=_GUARD_FAILED, log_complete=True,
        jobs=[_backend_job("failure"), _backend_job("cancelled", minutes=5)])
    assert (stopped["class"], stopped["backend_jobs_finished"]) == ("caught", False)
    mixed = fleet_shadow.report(None, passed + [
        {**stopped, "commit": "u1", "run_id": 1, "at": "2027-01-03T00:00:00Z"},
        _pr_run(900, "host_fault", full=300.0), _pr_run(901, "incomplete", full=300.0)])
    assert mixed["runs"] == 40 and mixed["today_machine_seconds"] == 3000.0
    assert mixed["not_counted"] == {"superseded": 0, "host_fault": 1, "incomplete": 1,
                                    "unfinished": 1, "other": 0, "total": 3}
    assert (mixed["caught"], mixed["undecided"]) == (0, 2)


def test_the_step_tells_the_record_that_its_run_was_cancelled():
    """The job's own state reaches the record. `job.status`, not `cancelled()`: see below."""
    step = next(s for s in _workflow()["jobs"]["ci"]["steps"]
                if s.get("name") == "Compare the small check with this run's full results")
    assert step["env"]["RUN_CANCELLED"] == "${{ job.status == 'cancelled' }}"
    assert '--run-cancelled "$RUN_CANCELLED"' in step["run"]
    assert "always()" in step["if"], "the step still runs in a cancelled run, to say so"


_STATUS_CALL = re.compile(r"\$\{\{[^}]*\b(always|cancelled|failure|success)\s*\(")


def _status_calls_outside_if(node, where=""):
    """Every `${{ }}` that calls a status function anywhere but in an `if:`."""
    found = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key != "if":
                found += _status_calls_outside_if(value, f"{where}.{key}")
    elif isinstance(node, list):
        for n, value in enumerate(node):
            found += _status_calls_outside_if(value, f"{where}[{n}]")
    elif isinstance(node, str) and _STATUS_CALL.search(node):
        found.append(where)
    return found


def test_no_workflow_calls_a_status_function_outside_an_if():
    """GitHub allows `always()`, `cancelled()`, `failure()` and `success()` only in an `if:`.
    Anywhere else the whole workflow file is invalid: the push gets one failed run named
    after the file, and no job runs, so the pull request has no CI at all. The first push
    of this rework had `RUN_CANCELLED: ${{ cancelled() }}` in a step's `env` and did that.

    Sabotage: put `${{ cancelled() }}` back in the step's `env`.
    """
    assert _status_calls_outside_if({"steps": [{"if": "always() && ${{ failure() }}",
                                                "env": {"A": "${{ job.status }}"}}]}) == []
    assert _status_calls_outside_if({"steps": [{"env": {"A": "${{ cancelled() }}"}}]}) == [
        ".steps[0].env.A"]
    for path in sorted((REPO / ".github" / "workflows").glob("*.yml")):
        found = _status_calls_outside_if(yaml.safe_load(path.read_text(encoding="utf-8")))
        assert found == [], f"{path.name}: a status function outside an `if:` at {found}"


def test_the_collection_reads_the_runs_own_conclusion(monkeypatch):
    """A `CI` job that starts after the cancel is not told about it, so its record can say
    `passed` or `caught` for a run that GitHub concluded as cancelled. The collection lists
    the cancelled pull request runs and calls those records superseded.

    Sabotage: do not list the cancelled runs and the record stays a completed run.
    """
    import io
    import zipfile

    monkeypatch.setattr(fleet_shadow, "BUDGET", fleet_shadow.Budget())

    def zipped(record):
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as archive:
            archive.writestr("small-check.json", json.dumps(record))
        return body.getvalue()

    bodies = {
        "https://api.github.com/a/1/zip": zipped(_pr_run(1, full=300.0, run_id="41")),
        "https://api.github.com/a/2/zip": zipped(_pr_run(2, full=3000.0, run_id="42")),
    }
    artifacts = [{"id": n, "created_at": "2027-01-02T00:00:00Z",
                  "archive_download_url": f"https://api.github.com/a/{n}/zip",
                  "workflow_run": {"id": 40 + n, "head_sha": f"sha{n}"}} for n in (1, 2)]
    monkeypatch.setattr(fleet_shadow, "_pages", lambda url, token, key, **kw: (artifacts, ""))
    monkeypatch.setattr(fleet_shadow, "_github_bytes",
                        lambda url, token="", **kw: (bodies[url], ""))
    asked = []

    def list_runs(repo, token, **kw):
        asked.append((kw["status"], kw["event"]))
        return ([{"id": 41, "conclusion": "cancelled"}] if kw["status"] == "cancelled" else []), []

    monkeypatch.setattr(fleet_shadow, "list_runs", list_runs)
    joined = fleet_shadow.collect_small_checks("o/r", "tok")
    assert ("cancelled", "pull_request") in asked
    by_run = {str(r["run_id"]): r for r in joined["records"]}
    assert (by_run["41"]["class"], by_run["41"]["class_in_run"]) == ("superseded", "passed")
    assert by_run["41"]["run_cancelled"] is True and "cancelled" in by_run["41"]["why"]
    assert by_run["42"]["class"] == "passed" and "class_in_run" not in by_run["42"]
    assert joined["counts"]["superseded"] == 1
    report = fleet_shadow.report(None, joined["records"])
    assert (report["runs"], report["records"], report["superseded"]) == (1, 2, 1)
    assert report["today_machine_seconds"] == 3000.0


def test_a_stopped_job_whose_log_was_not_read_is_incomplete():
    """In a replay of 1,035 heads, 498 were called a host fault for a job "stopped by its
    time limit" that "named no failing test", and 261 of those had logs nobody read. A
    stopped job may have failed a test first. Without its log the head is incomplete.

    Sabotage: decide `host_fault` before asking whether the logs were read.
    """
    stopped = [_backend_job("cancelled", job_id=7)]
    unread = fleet_shadow.classify_head(plan=_SMALL_PLAN, failed_tests=[], jobs=stopped,
                                        log_complete=False)
    assert unread["class"] == "incomplete"
    assert "its log was not read" in unread["why"]
    limit = fleet_shadow.classify_head(
        plan=_SMALL_PLAN, failed_tests=[], jobs=stopped, log_complete=True,
        log="The job has exceeded the maximum execution time of 30 minutes\n")
    assert limit["class"] == "host_fault" and "by its time limit" in limit["why"]
    half = fleet_shadow.classify_head(
        plan=_SMALL_PLAN, failed_tests=[], jobs=stopped + [_backend_job("failure", job_id=8)],
        log_complete=False,
        log="The job has exceeded the maximum execution time of 30 minutes\n")
    assert half["class"] == "incomplete", "one log named a limit, the other was not read"
    no_limit = fleet_shadow.classify_head(plan=_SMALL_PLAN, failed_tests=[], jobs=stopped,
                                          log_complete=True, log="")
    assert no_limit["class"] == "host_fault"
    assert "name no time limit" in no_limit["why"], "a read log with no limit is not called one"
    # A receipt says "killed by its 30-minute timeout-minutes" only when it read that in the
    # job's own log. "its timeout-minutes, or a cancel" proves nothing.
    import attest_ci

    def receipt(letter, why):
        made = attest_ci.failed_attestation(
            commit=letter * 40, branch="b", jobs=["backend-postgres"], tests=[],
            run_url="https://github.com/o/r/actions/runs/9", run_attempt="1",
            killed=[f"Backend tests (Postgres + pgvector) (2/4) timed out — killed by {why}, "
                    "not a test failure"])
        return {**made, "recorded_at": "2026-12-20T00:00:00+00:00"}

    heads, _stats = fleet_shadow.heads_from_records({"results": [{"id": "GRPH-1", "evidence": [
        receipt("a", "its 30-minute timeout-minutes"),
        receipt("b", "its timeout-minutes, or a cancel")]}]})
    assert [h["time_limit_proved"] for h in heads] == [True, False]
    rows = fleet_shadow.replay_heads(heads, plan_for=lambda head: (_SMALL_PLAN, ""))["heads"]
    assert [row["class"] for row in rows] == ["host_fault", "incomplete"]


def test_an_undated_receipt_takes_the_date_of_its_commit(tmp_path):
    """GRPH-3694. Sabotage: give an undated receipt `since` as its date again and the old
    commit is counted."""
    import subprocess

    def commit(day, name):
        (tmp_path / name).write_text(name)
        env = {**os.environ, "GIT_AUTHOR_DATE": f"{day}T12:00:00+00:00",
               "GIT_COMMITTER_DATE": f"{day}T12:00:00+00:00",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", "-C", str(tmp_path), "add", name], check=True, env=env)
        subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", name], check=True,
                       env=env)
        return subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    old, new = commit("2026-11-07", "a"), commit("2027-01-01", "b")

    def receipt(sha):
        return {"kind": "attestation", "commit": sha, "predicates": [
            {"name": "suite_green", "passed": False,
             "detail": "failing jobs: backend-sqlite; first failing tests: tests/test_x.py::t"}]}

    data = {"results": [{"id": "GRPH-1", "evidence": [
        receipt(old), receipt(new), receipt("f" * 40)]}]}
    heads, stats = fleet_shadow.heads_from_records(data, since="2026-12-17", repo=tmp_path)
    assert [h["commit"] for h in heads] == [new]
    assert (stats["before_since"], stats["undated"], stats["heads"]) == (1, 1, 1)
    assert (stats["first_date"], stats["last_date"]) == ("2027-01-01", "2027-01-01")
    summary = fleet_shadow._replay_summary({
        "counts": {}, "since": "2026-12-17", "first_head_date": "2027-01-01",
        "last_head_date": "2027-01-01", "collection": {"records": stats}})
    assert "2027-01-01 to 2027-01-01" in summary and "not counted: 1" in summary


def test_a_superseded_run_is_not_a_failed_head(monkeypatch):
    """The `CI` job of a cancelled run ends in failure, so it can post a failed receipt. The
    run's own conclusion tells a cancelled run from a time limit. A superseded run is left
    out of the heads and counted, as a run with no backend failure is.

    Sabotage: keep a head whose run was cancelled and it is classed as a host fault.
    """
    monkeypatch.setattr(fleet_shadow, "BUDGET", fleet_shadow.Budget())
    jobs = [_backend_job("cancelled", job_id=7)]
    monkeypatch.setattr(fleet_shadow, "run_jobs",
                        lambda repo, rid, token, attempt=None: (jobs, ""))
    monkeypatch.setattr(fleet_shadow, "_fetch_log", lambda url, token: ("no test here\n", ""))
    conclusions = {11: "cancelled", 12: "failure"}
    asked = []
    monkeypatch.setattr(fleet_shadow, "run_conclusion", lambda repo, rid, token, attempt=None: (
        asked.append((rid, attempt)) or conclusions[rid], ""))
    heads = [{"commit": "aaa", "run_id": 11, "run_attempt": 2, "failed_tests": []},
             {"commit": "bbb", "run_id": 12, "run_attempt": 1, "failed_tests": []},
             {"commit": "ccc", "run_id": 13, "run_attempt": 1, "failed_tests": [],
              "time_limit_proved": True}]
    for head in heads:
        assert fleet_shadow.read_recorded_logs(head, "o/r", "tok") == ""
    assert asked == [(11, 2), (12, 1)], "a proved time limit needs no second question"
    assert [bool(h.get("superseded")) for h in heads] == [True, False, False]
    replay = fleet_shadow.replay_heads(heads, plan_for=lambda head: (_SMALL_PLAN, ""))
    assert [row["commit"] for row in replay["heads"]] == ["bbb", "ccc"]
    assert replay["superseded_runs_left_out"] == 1
    assert replay["counts"]["heads"] == 2 and replay["counts"]["totals_add_up"] is True
    assert [row["class"] for row in replay["heads"]] == ["host_fault", "host_fault"]
    assert "name no time limit" in replay["heads"][0]["why"]

    # A listed run that GitHub itself calls cancelled costs no request and is no head.
    monkeypatch.setattr(fleet_shadow, "list_runs", lambda repo, token, **kw: (
        [{"id": 21, "head_sha": "ddd", "conclusion": "cancelled"},
         {"id": 22, "head_sha": "eee", "conclusion": "failure"}]
        if kw["status"] == "failure" else [], []))
    read = []
    monkeypatch.setattr(fleet_shadow, "run_jobs", lambda repo, rid, token, attempt=None: (
        read.append(rid) or jobs, ""))
    got = fleet_shadow.collect_failed_heads("o/r", token="tok")
    assert (got["superseded"], read, [h["commit"] for h in got["heads"]]) == (1, [22], ["eee"])


def test_reading_stops_before_the_request_limit_and_the_next_run_continues(
        monkeypatch, tmp_path):
    """A full replay took about 4,700 of the 5,000 requests an hour the owner's sessions and
    the drains share, and the drains were refused. Reading stops while 2,000 are left, the
    output says it is partial, and a cache file lets the next run ask only for the rest.

    Sabotage: never stop, and the five runs take every request the fake account has.
    """
    budget = fleet_shadow.Budget()
    budget.note(_limits(2001))
    assert budget.spent() == ""
    budget.note(_limits(2000))
    assert "2000 of 5000 left" in budget.spent() and "2000 are kept" in budget.spent()
    small = fleet_shadow.Budget()
    small.note(_limits(30, 60))
    assert small.floor() == 24 and small.spent() == "", "a small limit is not refused outright"
    storage = fleet_shadow.Budget()
    storage.note(_limits(2002))
    storage.note({})  # a download from storage carries no count: it still used a request
    assert storage.remaining == 2001
    refused = fleet_shadow.Budget()
    refused.note(_limits(0), 403)
    assert "used up" in refused.spent()
    slowed = fleet_shadow.Budget()
    slowed.note({**_limits(4000), "retry-after": "60"}, 403)  # GitHub's second kind of limit
    assert "asked for a wait" in slowed.spent()
    denied = fleet_shadow.Budget()
    denied.note(_limits(4000), 403)  # a plain refusal is not a limit: reading goes on
    assert denied.spent() == ""

    left = {"n": 2004}
    monkeypatch.setattr(fleet_shadow, "BUDGET", fleet_shadow.Budget())

    def spend():
        left["n"] -= 1
        fleet_shadow.BUDGET.note(_limits(left["n"]))

    runs = [{"id": n, "head_sha": f"sha{n}", "conclusion": "failure", "run_attempt": 1}
            for n in (1, 2, 3, 4, 5)]
    monkeypatch.setattr(fleet_shadow, "list_runs", lambda repo, token, **kw: (
        runs if kw["status"] == "failure" else [], []))
    asked = []

    def run_jobs(repo, rid, token, attempt=None):
        asked.append(rid)
        spend()
        return [_backend_job("failure", job_id=100 + rid)], ""

    def fetch_log(url, token):
        spend()
        return _OTHER_FAILED, ""

    monkeypatch.setattr(fleet_shadow, "run_jobs", run_jobs)
    monkeypatch.setattr(fleet_shadow, "_fetch_log", fetch_log)
    cache_file = tmp_path / "replay.cache"
    first = fleet_shadow.collect_failed_heads("o/r", token="tok",
                                              cache=fleet_shadow.Cache(str(cache_file)))
    assert asked == [1, 2], "reading stopped with 2,000 requests left"
    assert left["n"] == 2000, "2,000 requests are left for the owner and the drains"
    assert [h["commit"] for h in first["heads"]] == ["sha1", "sha2"]
    assert (first["not_read"], first["partial"]) == (3, True)
    assert "GitHub's request limit" in first["stopped"]
    assert sorted(json.loads(cache_file.read_text())["runs"]) == ["1/1", "2/1"]

    # An hour later: the two runs come from the file, and only the other three are asked for.
    left["n"] = 5000
    monkeypatch.setattr(fleet_shadow, "BUDGET", fleet_shadow.Budget())
    asked.clear()
    second = fleet_shadow.collect_failed_heads("o/r", token="tok",
                                               cache=fleet_shadow.Cache(str(cache_file)))
    assert asked == [3, 4, 5]
    assert (second["from_cache"], second["not_read"], second["partial"]) == (2, 0, False)
    assert [h["commit"] for h in second["heads"]] == [f"sha{n}" for n in (1, 2, 3, 4, 5)]

    # A log that could not be read now is asked for again; one that no longer exists is not.
    monkeypatch.setattr(fleet_shadow, "_fetch_log", lambda url, token: (None, "HTTP 403"))
    assert fleet_shadow._read_run(runs[0], "o/r", "tok")["keep"] is False
    monkeypatch.setattr(fleet_shadow, "_fetch_log", lambda url, token: (None, "HTTP 404"))
    assert fleet_shadow._read_run(runs[0], "o/r", "tok")["keep"] is True


def test_a_partial_replay_and_a_partial_collection_say_so(monkeypatch, tmp_path):
    """The counts of a replay that stopped early are not the result. The output says it is
    partial first, in the file, in the summary, and in the report that reads it."""
    monkeypatch.setattr(fleet_shadow, "BUDGET", fleet_shadow.Budget())
    monkeypatch.setattr(fleet_shadow, "collect_failed_heads", lambda repo, **kw: {
        "heads": [{"commit": "aaa", "plan": _SMALL_PLAN, "log_complete": True,
                   "log": _GUARD_FAILED}],
        "runs_seen": 4, "not_backend": 0, "superseded": 2, "already_read": 0, "from_cache": 0,
        "not_read": 3, "unread": [], "partial": True,
        "stopped": "GitHub's request limit: 2000 of 5000 left this hour"})
    out, summary = tmp_path / "replay.json", tmp_path / "summary.md"
    assert fleet_shadow.main(["--replay", "--github-repo", "o/r", "--repo", str(REPO),
                              "--out", str(out), "--summary", str(summary)]) == 0
    replay = json.loads(out.read_text())
    assert replay["partial"] is True and "request limit" in replay["stopped"]
    assert replay["collection"]["github"]["not_read"] == 3
    assert replay["superseded_runs_left_out"] == 2
    assert replay["requests"]["cache"] == f"{out}.cache"
    assert "PARTIAL, not the result: GitHub's request limit" in summary.read_text()
    report = fleet_shadow.report(replay, [])
    assert report["replay"]["partial"] is True
    assert "the replay is PARTIAL" in fleet_shadow._report_summary(report)

    # --collect: the second artifact is not downloaded, the next run reads it from GitHub
    # and the first from the file.
    import io
    import zipfile

    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as archive:
        archive.writestr("small-check.json", json.dumps({"class": "passed"}))
    artifacts = [{"id": n, "created_at": "2027-01-02T00:00:00Z",
                  "archive_download_url": f"https://api.github.com/a/{n}/zip",
                  "workflow_run": {"id": 30 + n, "head_sha": f"sha{n}"}} for n in (1, 2)]
    monkeypatch.setattr(fleet_shadow, "_pages", lambda url, token, key, **kw: (artifacts, ""))
    monkeypatch.setattr(fleet_shadow, "list_runs", lambda repo, token, **kw: ([], []))
    downloads = []

    def download(url, token="", **kw):
        downloads.append(url)
        fleet_shadow.BUDGET.note(_limits(2000))
        return body.getvalue(), ""

    monkeypatch.setattr(fleet_shadow, "_github_bytes", download)
    joined_file = tmp_path / "present.json"
    assert fleet_shadow.main(["--collect", "--github-repo", "o/r", "--token", "tok",
                              "--out", str(joined_file)]) == 0
    joined = json.loads(joined_file.read_text())
    assert len(downloads) == 1 and joined["counts"]["not_read"] == 1
    assert joined["partial"] is True and "request limit" in joined["stopped"]
    report_file, said = tmp_path / "report.json", tmp_path / "report.md"
    assert fleet_shadow.main(["--report", "--present-file", str(joined_file),
                              "--out", str(report_file), "--summary", str(said)]) == 0
    assert "request limit" in json.loads(report_file.read_text())["present_partial"]
    assert "PARTIAL, not the result" in said.read_text()

    monkeypatch.setattr(fleet_shadow, "BUDGET", fleet_shadow.Budget())
    downloads.clear()
    monkeypatch.setattr(fleet_shadow, "_github_bytes", lambda url, token="", **kw: (
        downloads.append(url) or body.getvalue(), ""))
    assert fleet_shadow.main(["--collect", "--github-repo", "o/r", "--token", "tok",
                              "--out", str(joined_file)]) == 0
    joined = json.loads(joined_file.read_text())
    assert downloads == ["https://api.github.com/a/2/zip"]
    assert (joined["counts"]["from_cache"], joined["counts"]["records"]) == (1, 2)
    assert joined["partial"] is False


def test_a_request_is_not_made_once_the_limit_is_near(monkeypatch):
    """The count comes from GitHub's own reply headers, and the next request is not sent."""
    import http.server
    import threading

    hits = []

    class Forge(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("x-ratelimit-remaining", "2000")
            self.send_header("x-ratelimit-limit", "5000")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    monkeypatch.setattr(fleet_shadow, "BUDGET", fleet_shadow.Budget())
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Forge)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        first = fleet_shadow._github_json(f"{base}/one", "tok")
        second = fleet_shadow._github_json(f"{base}/two", "tok")
    finally:
        server.shutdown()
        server.server_close()
    assert first == ({}, "")
    assert hits == ["/one"], "a request was sent with only 2,000 left"
    assert second[0] is None and "not asked: GitHub's request limit" in second[1]
    assert (fleet_shadow.BUDGET.remaining, fleet_shadow.BUDGET.limit) == (2000, 5000)


# The failed receipt that run 53092871810 posted for d94b1753537b on 2027-01-01, as the item
# recorded it. A newer push had cancelled that run: GitHub's conclusion for it is `cancelled`.
_SUPERSEDED_RECEIPT = {
    "kind": "attestation", "adapter": "github-actions",
    "commit": "d94b1753537b0e7a4743d1440c5ae4fe1c344a6a",
    "run_ref": "https://github.com/o/r/actions/runs/53092871810/attempts/1",
    "recorded_at": "2027-01-01T06:04:19.647255+00:00",
    "predicates": [{"name": "suite_green", "passed": False, "detail": (
        "CI failed on gb/branch at d94b1753537b — failing jobs: backend-postgres, "
        "backend-sqlite-ratchet, cli-tests, fleet; timed out: CLI tests timed out in step "
        "'Run .venv/bin/python -m pytest -q -n auto' after 0.5 min — killed by its "
        "timeout-minutes, or a cancel, not a test failure — the stack-dump watchdog did not "
        "fire (its job log was read and has no dump); Fleet supervisor tests timed out in "
        "step 'Run .venv/bin/python -m pytest -q -n auto --durations=25' after 3.1 min — "
        "killed by its timeout-minutes, or a cancel, not a test failure — the stack-dump "
        "watchdog did not fire (its job log was read and has no dump); Backend tests "
        "(Postgres + pgvector) (1/4) timed out in step 'pytest (this shard)' after 1.8 min — "
        "killed by its timeout-minutes, or a cancel, not a test failure — the stack-dump "
        "watchdog did not fire (its job log was read and has no dump); Backend tests "
        "(Postgres + pgvector) (4/4) timed out in step 'pytest (this shard)' after 2.5 min — "
        "killed by its timeout-minutes, or a cancel, not a test failure — the stack-dump "
        "watchdog did not fire (its job log was read and has no dump); Backend every-tool "
        "ratchet (SQLite shards merged) timed out after 2.0 min — killed by its "
        "timeout-minutes, or a cancel, not a test failure — its job log could not be read "
        "(`gh api` exited 1: gh: HTTP 404), so whether the stack-dump watchdog fired is not "
        "known")}]}


def test_the_receipt_of_a_run_that_a_newer_push_cancelled_is_not_a_host_fault(monkeypatch):
    """Recorded data, not a made-up case. Run 53092871810 was cancelled by a newer push, its
    `CI` job still ran, and it posted this failed receipt. At d94b17535 the replay called
    the head a host fault, "stopped by its time limit". The receipt names no limit. Unread,
    the head is incomplete. Once GitHub says the run was cancelled, it is not a head at all.
    """
    data = {"results": [{"id": "GRPH-3611", "evidence": [_SUPERSEDED_RECEIPT]}]}
    heads, stats = fleet_shadow.heads_from_records(data)
    assert stats["heads"] == 1 and len(heads) == 1
    head = heads[0]
    assert (head["run_id"], head["run_attempt"]) == (53092871810, 1)
    assert [j["conclusion"] for j in head["jobs"]] == ["cancelled"] * len(head["jobs"])
    assert len(head["jobs"]) >= 2, "the two stopped Postgres shards are backend test jobs"

    def plan_for(head):
        return _SMALL_PLAN, ""

    unread = fleet_shadow.replay_heads([dict(head)], plan_for=plan_for)
    assert [row["class"] for row in unread["heads"]] == ["incomplete"], unread["heads"][0]["why"]
    assert "time limit" not in unread["heads"][0]["why"].split("so a failing test")[0]
    assert head["time_limit_proved"] is False, "`or a cancel` proves no time limit"

    monkeypatch.setattr(fleet_shadow, "BUDGET", fleet_shadow.Budget())
    jobs = [_backend_job("cancelled", minutes=2, job_id=164412060239),
            _backend_job("cancelled", minutes=3, job_id=164412060256),
            _backend_job("success", job_id=164412060245)]
    monkeypatch.setattr(fleet_shadow, "run_jobs",
                        lambda repo, rid, token, attempt=None: (jobs, ""))
    monkeypatch.setattr(fleet_shadow, "run_conclusion",
                        lambda repo, rid, token, attempt=None: ("cancelled", ""))
    monkeypatch.setattr(fleet_shadow, "_fetch_log", lambda url, token: pytest.fail(
        "no log of a superseded run is asked for"))
    assert fleet_shadow.read_recorded_logs(head, "o/r", "tok") == ""
    assert head["superseded"] is True
    replay = fleet_shadow.replay_heads([head], plan_for=plan_for)
    assert replay["heads"] == [] and replay["superseded_runs_left_out"] == 1
    assert replay["counts"]["heads"] == 0 and replay["counts"]["totals_add_up"] is True

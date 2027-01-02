"""A superseded PR run is cancelled; a trunk run never is (GRPH-2822).

Only the head's `suite_green` is ever read — by the drain and by the sign-off gate — so a CI
run for a commit that is no longer its PR's head only holds self-hosted runners the head's run
waits behind. Both `ci.yml` and `stale-base.yml` therefore carry a workflow-level
`concurrency` block keyed on the PR head ref with `cancel-in-progress` for pull requests.

A push to `main` or `stable` must never be cancelled or replaced: each merged commit's run
attests the items it carries. Its group has to be unique to the commit, because GitHub also
replaces a PENDING run when a newer one joins its group, whatever `cancel-in-progress` says.

These tests read the workflow text, so an edit that drops either rule fails the backend suite
(the backend paths filter includes both workflow files).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"
FILES = ["ci.yml", "stale-base.yml"]


def _concurrency(name: str) -> dict:
    doc = yaml.safe_load((WORKFLOWS / name).read_text())
    conc = doc.get("concurrency")
    assert isinstance(conc, dict), f"{name} has no workflow-level concurrency block"
    return conc


def _eval(expr: str, event: dict) -> str:
    """Evaluate the small GitHub expression subset these blocks use.

    Supports `${{ a == 'b' && X || Y }}` ternaries, `format('...{0}...', ...)` and context
    paths. Anything else raises, so a rewrite into an unsupported form is noticed here
    rather than silently passing.
    """

    def value(tok: str) -> object:
        tok = tok.strip()
        m = re.fullmatch(r"format\('([^']*)'((?:\s*,\s*[\w.]+)*)\)", tok)
        if m:
            args = [str(value(a)) for a in m.group(2).split(",")[1:]]
            return m.group(1).format(*args)
        if re.fullmatch(r"'[^']*'", tok):
            return tok[1:-1]
        if tok in ("true", "false"):
            return tok == "true"
        m = re.fullmatch(r"(.+?)\s*==\s*(.+)", tok)
        if m:
            return value(m.group(1)) == value(m.group(2))
        m = re.fullmatch(r"(.+?)\s*!=\s*(.+)", tok)
        if m:
            return value(m.group(1)) != value(m.group(2))
        if re.fullmatch(r"(?:github|inputs)\.[\w.]+", tok):
            return event[tok]
        raise AssertionError(f"unsupported expression term: {tok!r}")

    def run(body: str) -> object:
        # `cond && A || B` — the only ternary GitHub expressions have.
        m = re.fullmatch(r"(.+?)\s*&&\s*(.+?)\s*\|\|\s*(.+)", body.strip())
        if m:
            return value(m.group(2)) if value(m.group(1)) else run(m.group(3))
        return value(body)

    out = []
    pos = 0
    for m in re.finditer(r"\$\{\{(.+?)\}\}", expr):
        out.append(expr[pos : m.start()])
        v = run(m.group(1))
        out.append(str(v).lower() if isinstance(v, bool) else str(v))
        pos = m.end()
    out.append(expr[pos:])
    return "".join(out)


def _pr(head_ref: str, sha: str) -> dict:
    return {
        "github.event_name": "pull_request",
        "github.head_ref": head_ref,
        "github.ref": "refs/pull/1/merge",
        "github.sha": sha,
        "inputs.trial": False,
        "inputs.checkout_sha": "",
    }


def _push(branch: str, sha: str) -> dict:
    return {
        "github.event_name": "push",
        "github.head_ref": "",
        "github.ref": f"refs/heads/{branch}",
        "github.sha": sha,
        "inputs.trial": False,
        "inputs.checkout_sha": "",
    }


def _trial(checkout_sha: str) -> dict:
    """A group-trial.yml dispatch: the called ci.yml sees the caller's github.*."""
    return {
        "github.event_name": "workflow_dispatch",
        "github.head_ref": "",
        "github.ref": "refs/heads/main",
        "github.sha": "dispatch",
        "inputs.trial": True,
        "inputs.checkout_sha": checkout_sha,
    }


@pytest.mark.parametrize("name", FILES)
def test_newer_push_to_a_pr_branch_cancels_the_older_run(name: str) -> None:
    conc = _concurrency(name)
    older = _eval(conc["group"], _pr("gb/line-x-11", "aaa"))
    newer = _eval(conc["group"], _pr("gb/line-x-11", "bbb"))
    assert older == newer, "two pushes to one PR branch must share a group"
    assert _eval(str(conc["cancel-in-progress"]), _pr("gb/line-x-11", "bbb")) == "true"
    other = _eval(conc["group"], _pr("gb/line-y-12", "bbb"))
    assert other != newer, "different PR branches must not cancel each other"


@pytest.mark.parametrize("name", FILES)
def test_stable_pushes_are_never_cancelled_or_replaced(name: str, branch: str = "stable") -> None:
    conc = _concurrency(name)
    assert _eval(str(conc["cancel-in-progress"]), _push(branch, "bbb")) == "false"
    first = _eval(conc["group"], _push(branch, "aaa"))
    second = _eval(conc["group"], _push(branch, "bbb"))
    # A shared group would let GitHub replace the queued older run even without cancel.
    assert first != second, f"pushes to {branch} must not share a concurrency group"
    # Nor may a trunk push land in a PR branch's group.
    assert first != _eval(conc["group"], _pr(branch, "aaa"))


def test_the_two_workflows_do_not_share_groups() -> None:
    a = _eval(_concurrency("ci.yml")["group"], _pr("b", "s"))
    b = _eval(_concurrency("stale-base.yml")["group"], _pr("b", "s"))
    assert a != b, "CI and Base freshness would cancel each other"


def test_main_pushes_replace_a_waiting_run_but_never_cancel_a_running_one() -> None:
    """GRPH-3551: one group for main, and no cancel, so GitHub drops only the PENDING run."""
    conc = _concurrency("ci.yml")
    assert _eval(str(conc["cancel-in-progress"]), _push("main", "bbb")) == "false"
    assert _eval(conc["group"], _push("main", "aaa")) == _eval(conc["group"], _push("main", "bbb"))
    assert _eval(conc["group"], _push("main", "aaa")) != _eval(conc["group"], _push("stable", "aaa"))
    assert _eval(conc["group"], _push("main", "aaa")) != _eval(conc["group"], _pr("main", "aaa"))


def test_a_trial_does_not_share_main_or_another_trial() -> None:
    """github.* in a called workflow is the caller's, so a trial on main would otherwise
    land in ci-main and two trials would cancel each other or a main push."""
    conc = _concurrency("ci.yml")
    one = _eval(conc["group"], _trial("aaa111"))
    two = _eval(conc["group"], _trial("bbb222"))
    main = _eval(conc["group"], _push("main", "aaa111"))
    pr = _eval(conc["group"], _pr("gb/line-x-11", "aaa111"))
    assert one != two
    assert one != main and two != main
    assert one != pr
    assert _eval(str(conc["cancel-in-progress"]), _trial("aaa111")) == "false"
    # Pull request and main groups stay what they were when inputs.trial is false.
    assert _eval(conc["group"], _pr("gb/line-x-11", "aaa")) == "ci-pr-gb/line-x-11"
    assert _eval(conc["group"], _push("main", "aaa")) == "ci-ci-main"


def test_base_freshness_still_runs_every_main_push() -> None:
    conc = _concurrency("stale-base.yml")
    assert _eval(conc["group"], _push("main", "aaa")) != _eval(conc["group"], _push("main", "bbb"))


def test_the_changes_job_compares_a_push_with_the_last_passing_commit() -> None:
    text = (WORKFLOWS / "ci.yml").read_text()
    assert "scripts/ci_push_base.py" in text
    assert "github.event.before" not in text.replace("BEFORE_SHA: ${{ github.event.before }}", "")
    assert "--covers" in text


# GRPH-3656: a job cancelled during a full-history checkout leaves ref lock files in the
# runner's clone, and every later full-history fetch there fails until they are removed.
REPAIR = "Remove git lock files a cancelled checkout left"


def _full_history_checkouts() -> list[tuple[str, list[dict], int]]:
    """(`file:job`, its steps, checkout index) for each self-hosted `fetch-depth: 0`."""
    found = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        for name, job in yaml.safe_load(path.read_text())["jobs"].items():
            if "self-hosted" not in str(job.get("runs-on")):
                continue
            for i, step in enumerate(job.get("steps") or []):
                if not str(step.get("uses", "")).startswith("actions/checkout@"):
                    continue
                if str((step.get("with") or {}).get("fetch-depth")) == "0":
                    found.append((f"{path.name}:{name}", job["steps"], i))
    return found


def _repair_script() -> str:
    _, steps, i = _full_history_checkouts()[0]
    assert steps[i - 1].get("name") == REPAIR
    return steps[i - 1]["run"]


def test_every_self_hosted_full_history_checkout_is_repaired_first() -> None:
    found = _full_history_checkouts()
    assert {job for job, _, _ in found} >= {
        "ci.yml:changes", "ci.yml:fleet-shadow", "ci.yml:security-scans", "ci.yml:ci",
        "stale-base.yml:overlap", "group-trial.yml:merge",
    }
    script = _repair_script()
    for job, steps, i in found:
        repair = steps[i - 1] if i else {}
        assert repair.get("name") == REPAIR, f"{job}: no `{REPAIR}` step right before checkout"
        assert repair["run"] == script, f"{job}: its repair script differs from the others"
        assert repair.get("if") == steps[i].get("if"), f"{job}: repair and checkout differ in `if`"
        # Relative to the workspace: a job default such as `backend` does not exist yet.
        assert repair.get("working-directory") == ".", job
        assert repair.get("shell") == "bash", job


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=check,
                          capture_output=True, text=True)


def _repair(workspace: Path, proc_root: Path) -> str:
    proc_root.mkdir(exist_ok=True)
    done = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _repair_script()],
        cwd=workspace, capture_output=True, text=True, check=True,
        env={**os.environ, "GITHUB_WORKSPACE": str(workspace), "PROC_ROOT": str(proc_root)})
    return done.stdout


FETCH = ("fetch", "--unshallow", "origin", "+refs/heads/*:refs/remotes/origin/*")
BRANCHES = ["one", "gb/two", "gb/deep/three"]


def _cancelled_clone(tmp_path: Path) -> tuple[Path, list[Path]]:
    """A shallow clone stopped while git was creating remote refs: locks, no ref files."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    for message in ("first", "second"):
        _git(origin, "commit", "-q", "--allow-empty", "-m", message)
    for branch in BRANCHES:
        _git(origin, "branch", branch)
    sha = _git(origin, "rev-parse", "HEAD").stdout.strip()

    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q")
    _git(work, "remote", "add", "origin", origin.as_uri())
    _git(work, "fetch", "-q", "--no-tags", "--depth=1", "origin", sha)
    locks = []
    for branch in BRANCHES:
        lock = work / ".git" / "refs" / "remotes" / "origin" / f"{branch}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("" if branch == BRANCHES[-1] else f"{sha}\n")
        locks.append(lock)
    return work, locks


def test_the_repair_lets_a_full_history_fetch_succeed_after_a_cancelled_one(tmp_path) -> None:
    work, locks = _cancelled_clone(tmp_path)
    # Files a wider delete would take: in the work tree, elsewhere in .git, outside the
    # clone, and outside the clone behind a symlink under refs.
    outside = tmp_path / "outside"
    outside.mkdir()
    (work / ".git" / "refs" / "link").symlink_to(outside, target_is_directory=True)
    kept = [work / "notes.lock", work / ".git" / "other.lock", outside / "x.lock",
            tmp_path / "origin" / ".git" / "refs" / "heads" / "busy.lock"]
    for path in kept:
        path.write_text("keep")

    said = _repair(work, tmp_path / "proc")

    assert "removed 3 leftover git ref lock file(s)" in said
    assert not any(lock.exists() for lock in locks)
    assert all(path.exists() for path in kept)
    (work / ".git" / "refs" / "link").unlink()
    kept[-1].unlink()
    _git(work, *FETCH)
    assert _git(work, "rev-list", "--count", "refs/remotes/origin/gb/two").stdout.strip() == "2"


def test_the_leftover_locks_do_fail_a_fetch_that_is_not_repaired(tmp_path) -> None:
    work, _ = _cancelled_clone(tmp_path)
    assert _git(work, *FETCH, check=False).returncode != 0


@pytest.mark.parametrize("comm, inside, removed", [
    ("git", True, False), ("git-remote-http", True, False),
    ("git", False, True), ("bash", True, True)])
def test_the_repair_leaves_locks_a_live_git_may_own(tmp_path, comm, inside, removed) -> None:
    work, locks = _cancelled_clone(tmp_path)
    process = tmp_path / "proc" / "4242"
    process.mkdir(parents=True)
    (process / "comm").write_text(comm + "\n")
    (process / "cwd").symlink_to(work.resolve() if inside else tmp_path.resolve())

    said = _repair(work, tmp_path / "proc")

    assert [lock.exists() for lock in locks] == [not removed] * len(locks), said


def test_a_clean_clone_and_a_runner_with_no_clone_pass_through(tmp_path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert "no clone yet" in _repair(empty, tmp_path / "proc")
    assert list(empty.iterdir()) == []

    work, locks = _cancelled_clone(tmp_path)
    for lock in locks:
        lock.unlink()
    before = sorted(p.relative_to(work) for p in work.rglob("*"))
    assert "removed 0 " in _repair(work, tmp_path / "proc")
    assert sorted(p.relative_to(work) for p in work.rglob("*")) == before

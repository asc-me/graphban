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

import re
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

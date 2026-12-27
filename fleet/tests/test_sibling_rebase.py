"""Rebase the siblings of an item that merged (GRPH-2842).

When an item merges, every open sibling branch that shares a file with it is rebased onto
the new trunk by the drain that owns it. A clean replay is pushed with `--force-with-lease`
and keeps the sibling's review state; a conflict pushes nothing and goes to a child with the
hunks and both items' acceptance; a live child, or a remote someone else moved, is left.

Sabotage: make `rebase_branch` skip the push -> the clean test fails; drop the `_live_on`
check -> the live-child test fails; put the remote in front of the base again
(`origin/origin/main`) -> the loop test and every test that rebases fail; mark a failed
rebase as acted on, or drop its note -> the failed-rebase test fails; forget the head this
run pushed -> the second-merge test fails; settle a rebase whose item write was refused
(GRPH-2899) -> the refused-handoff and refused-note tests fail; drop the loop's own
`settle_owed` call -> the refused-write loop test fails. GRPH-3216: hand off on the replay's
conflict without trying the merge -> the merge-commit tests fail; hand the listing row to the
note instead of the item read in full -> the acceptance tests fail; drop the
`_merges_hold_changes` check -> the merge-commit edit test fails.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from gbfleet import until_review as ur

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]
#: The trunk ref as `until._loop` holds it: `wave_base.ref`, already remote-qualified.
BASE = "origin/main"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *_CFG, *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout.strip()


def _write(repo: Path, name: str, text: str, msg: str) -> str:
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


LINES = "".join(f"line {i}\n" for i in range(1, 21))


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    """A bare remote and the drain's clone, with `shared.txt` on main."""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    repo = tmp_path / "repo"
    git(tmp_path, "clone", "-q", str(remote), str(repo))
    git(repo, "checkout", "-q", "-b", "main")
    _write(repo, "shared.txt", LINES, "base")
    _write(repo, "other.txt", "x\n", "other")
    git(repo, "push", "-q", "origin", "main")
    return remote, repo


def _sibling(repo: Path, branch: str, name: str, text: str) -> str:
    git(repo, "checkout", "-q", "-b", branch, "main")
    head = _write(repo, name, text, f"{branch} work")
    git(repo, "push", "-q", "origin", branch)
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-q", "-D", branch)
    return head


def _merge_to_main(repo: Path, name: str, text: str) -> str:
    """Another item lands on main (the merge commit the Merger reports)."""
    git(repo, "checkout", "-q", "main")
    sha = _write(repo, name, text, "merged item")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "fetch", "-q", "origin")
    return sha


class _Planner:
    def __init__(self, details: dict | None = None):
        self.calls: list[tuple[str, dict]] = []
        self.details = details or {}

    def call(self, name, **kw):
        self.calls.append((name, kw))
        if name == "get_item_details":
            return self.details.get(kw["id"], {})
        return {}

    def updates(self) -> list[dict]:
        return [kw for name, kw in self.calls if name == "update_item"]


def _row(item="SIB-1", branch="gb/sib", status="review", evidence=None, desc=""):
    return {"id": item, "branch": branch, "status": status, "prd_id": "P1",
            "evidence": evidence or [], "description": desc}


def _listed(**kw) -> dict:
    """The row as the board lists it: no description (GRPH-3216)."""
    row = _row(**kw)
    del row["description"]
    return row


def _merged(commit: str, item="MRG-1"):
    return {item: SimpleNamespace(ok=True, commit=commit)}


def _remote_tip(repo: Path, branch: str) -> str:
    return git(repo, "ls-remote", "origin", f"refs/heads/{branch}").split()[0]


def _edit(lines_at: dict[int, str]) -> str:
    rows = [f"line {i}\n" for i in range(1, 21)]
    for i, text in lines_at.items():
        rows[i - 1] = text
    return "".join(rows)


def test_a_clean_rebase_is_pushed_and_keeps_the_review_state(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()])

    assert [g.outcome for g in got] == [ur.REBASE_CLEAN]
    assert got[0].shared == ("shared.txt",)
    tip = _remote_tip(repo, "gb/sib")
    assert tip == got[0].head and tip != old
    git(repo, "fetch", "-q", "origin")
    assert subprocess.run(["git", "merge-base", "--is-ancestor", sha, tip],
                          cwd=repo).returncode == 0
    # One note, no status change: the reviewer's claim and the evidence stay.
    (update,) = planner.updates()
    assert "status" not in update
    assert f"gbfleet: head is {tip}" in update["evidence"][0]["detail"]
    assert "MRG-1 merged" in update["evidence"][0]["detail"]


def test_a_sibling_that_shares_no_file_is_left_alone(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "other.txt", "y\n")
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()])

    assert got == [] and planner.updates() == []
    assert _remote_tip(repo, "gb/sib") == old


def test_a_conflict_pushes_nothing_and_goes_to_a_child_with_the_hunks(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({5: "sibling side\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n"}))
    planner = _Planner({
        "MRG-1": {"id": "MRG-1", "description": "x\n## Acceptance\n- merged keeps A\n"},
        "SIB-1": _row(desc="y\n## Acceptance\n- sibling keeps B\n\n---\ncontext")})

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_listed()])

    assert [g.outcome for g in got] == [ur.REBASE_CONFLICT]
    assert got[0].files == ("shared.txt",)
    # The branch stays at its last good head.
    assert _remote_tip(repo, "gb/sib") == old
    (update,) = planner.updates()
    assert update["status"] == "next"
    note = update["evidence"][0]["detail"]
    assert ur.REBASE_CONFLICT_MARK in note and old[:12] in note
    assert "shared.txt" in note and "sibling side" in note and "merged side" in note
    assert "- sibling keeps B" in note and "- merged keeps A" in note
    assert "context" not in note


def test_a_conflict_already_handed_off_is_not_handed_off_again(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({5: "sibling side\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n"}))
    said = f"{ur.REBASE_CONFLICT_MARK} after MRG-1 merged: SIB-1's branch gb/sib at {old[:12]}"
    row = _row(status="next", evidence=[{"kind": "note", "detail": said}])
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[row])

    assert [g.outcome for g in got] == [ur.REBASE_HANDED]
    assert planner.updates() == []


def test_a_sibling_with_a_live_child_is_not_rebased(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    child = SimpleNamespace(branch="gb/build-7", held_items=["SIB-1"],
                            process=SimpleNamespace(poll=lambda: None))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha),
                             rows=[_row(status="in_progress")], live=[child])

    assert [g.outcome for g in got] == [ur.REBASE_LIVE]
    assert _remote_tip(repo, "gb/sib") == old and planner.updates() == []


def test_a_branch_someone_else_moved_is_named_and_left(tmp_path):
    _, repo = _setup(tmp_path)
    first = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    # Another clone pushed on top of the head the drain recorded.
    git(repo, "checkout", "-q", "-b", "gb/sib", "origin/gb/sib")
    moved = _write(repo, "shared.txt", _edit({18: "sibling change\n", 19: "more\n"}), "else")
    git(repo, "push", "-q", "origin", "gb/sib")
    git(repo, "checkout", "-q", "main")
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    row = _row(evidence=[{"kind": "note", "detail": f"gbfleet: head is {first}"}])
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[row])

    assert [g.outcome for g in got] == [ur.REBASE_MOVED]
    assert "moved by someone else" in got[0].reason
    assert _remote_tip(repo, "gb/sib") == moved and planner.updates() == []


def test_the_push_is_leased_against_the_recorded_head(tmp_path):
    """The remote moves between the read and the push: the lease refuses it."""
    _, repo = _setup(tmp_path)
    first = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    git(repo, "checkout", "-q", "-b", "gb/sib", "origin/gb/sib")
    moved = _write(repo, "other.txt", "elsewhere\n", "else")
    git(repo, "push", "-q", "origin", "gb/sib")
    git(repo, "checkout", "-q", "main")
    _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))

    outcome, _, _, _, why = ur.rebase_branch(repo, "gb/sib", "origin/main", first)

    assert outcome == ur.REBASE_MOVED and "moved by someone else" in why
    assert _remote_tip(repo, "gb/sib") == moved


def test_a_merge_is_acted_on_once(tmp_path):
    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    planner = _Planner()
    state = ur.RebaseState()

    first = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()], state=state)
    again = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()], state=state)

    assert len(first) == 1 and again == [] and len(planner.updates()) == 1


def test_a_sibling_another_drain_owns_is_not_rebased(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()],
                             owns=lambda r: r.get("prd_id") == "OTHER")

    assert got == [] and _remote_tip(repo, "gb/sib") == old


def test_a_merge_that_did_not_land_moves_nothing(tmp_path):
    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE,
                             {"MRG-1": SimpleNamespace(ok=False, commit="")}, rows=[_row()])

    assert got == [] and planner.calls == []


def test_a_sibling_in_review_under_a_live_reviewer_is_rebased(tmp_path):
    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    reviewer = SimpleNamespace(branch="gb/review-3", review_items=["SIB-1"], held_items=[],
                               process=SimpleNamespace(poll=lambda: None))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()],
                             live=[reviewer])

    assert [g.outcome for g in got] == [ur.REBASE_CLEAN]
    assert "status" not in planner.updates()[0]


def test_an_exited_child_does_not_hold_the_rebase(tmp_path):
    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    gone = SimpleNamespace(branch="gb/sib", held_items=["SIB-1"],
                           process=SimpleNamespace(poll=lambda: 0))

    got = ur.rebase_siblings(_Planner(), repo, BASE, _merged(sha),
                             rows=[_row(status="in_progress")], live=[gone])

    assert [g.outcome for g in got] == [ur.REBASE_CLEAN]


# ---- the wiring: `until._loop` calls it with the ref it holds -------------------------------

def _loop_box(items, calls, refuse=None):
    """The planner and supervisor of a `--line` run whose board holds `items` and nothing
    to spawn."""
    import json

    import httpx

    from gbfleet.client import ALLOWED_TOOLS, Graphban
    from gbfleet.until import PLANNER_TOOLS
    from tests.test_merge_after_sign_off import _stored
    from tests.test_supervisor import KEY
    from tests.test_until import _error, _mcp
    from conftest import telemetry_ack

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fleet/drain-host":
            return httpx.Response(200, json={"accepted": True})
        if request.url.path == "/api/fleet/merger-lease":
            return httpx.Response(200, json={"held": True, "in_drain": False, "drain": None,
                                             "holder": None, "expires_at": None,
                                             "released": False})
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        tool = body["params"]["name"]
        args = body["params"].get("arguments") or {}
        rid = body["id"]
        calls.append((tool, args))
        if tool == "register_agent":
            return _mcp({"agent_id": "GRPH-P1", "active_role": "planner",
                         "eligible_roles": ["planner"], "tools_off_limits": []}, rid)
        if tool == "get_item_details":
            row = items.get(args.get("id"))
            return _mcp(dict(row), rid) if row else _error("not_found", "no such item", rid)
        if tool == "update_item":
            if refuse is not None and refuse(args):
                return _error("conflict", "refused once", rid)
            it = items[args["id"]]
            it.setdefault("evidence", []).extend(_stored(args.get("evidence")))
            if args.get("status"):
                it["status"] = args["status"]
            return _mcp({"id": args["id"]}, rid)
        if tool == "search_items":
            rows = [dict(r) for r in items.values()
                    if not args.get("status") or r["status"] == args["status"]]
            if args.get("line_id"):
                rows = [r for r in rows if r.get("line_id") == args["line_id"]]
            if args.get("hold"):
                rows = [{"id": r["id"], "status": r["status"], "line_id": r.get("line_id"),
                         "review_claimed_by": "", "blocked_by": []} for r in rows]
            return _mcp({"results": rows}, rid)
        if tool == "collision_clusters":
            return _mcp({"clusters": [], "total": 0}, rid)
        if tool == "propose_allocation":
            return _mcp({"workers": 0, "reviewers": 0, "mapping": [], "rationale": "f"}, rid)
        if tool == "retire_wave":
            return _mcp({"seats_revoked": 0, "agents": 0}, rid)
        if tool == "get_context":
            return _mcp({"maintenance_line": {"id": "L1", "key": "L1"},
                         "gitops": {"merge_method": {"value": None, "source": "unmeasured"}}},
                        rid)
        if tool == "fleet_status":
            return _mcp({"agents": [], "release_ref": {"ref": None, "source": "unmeasured"},
                         "drains": []}, rid)
        return _mcp({}, rid)

    transport = httpx.MockTransport(handler)
    return (Graphban("http://gb.invalid", KEY, allowed=PLANNER_TOOLS, transport=transport),
            Graphban("http://gb.invalid", KEY, allowed=ALLOWED_TOOLS, transport=transport))


def _run_loop(tmp_path, scripts, state, monkeypatch, refuse=None):
    """One `--line` run in which MRG-1 lands on the first tick and no other merge does.

    Returns the clone, the sibling's old head, the merge commit and the sibling's row."""
    from gbfleet import propose as propose_mod
    from gbfleet import supervisor as sup
    from gbfleet import until as until_mod
    from tests.test_supervisor import KEY, _factory

    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    items = {"SIB-1": dict(_row(status="next"), line_id="L1", touchpoints=["shared.txt"],
                           pr=None)}
    calls: list = []
    planner, supervisor = _loop_box(items, calls, refuse)

    def tick(self, wave, **kw):
        """The merger landed MRG-1 this tick: `sha` is its merge commit on the trunk."""
        if "MRG-1" in wave.merged:
            return False
        wave.merged["MRG-1"] = propose_mod.Merged(item="MRG-1", commit=sha, ok=True)
        return True

    monkeypatch.setattr(sup.Merger, "tick", tick)
    monkeypatch.setattr(until_mod, "record_repo", lambda *a, **k: "")
    monkeypatch.setattr(until_mod, "foreign_record", lambda *a, **k: None)
    monkeypatch.setattr("gbfleet.worktree.gh_can_read_prs", lambda *a, **k: True)
    polls = {"n": 0}

    def sleep(_):
        polls["n"] += 1
        assert polls["n"] <= 40, "the loop did not finish after 40 polls"

    until_mod.run(
        repo, _factory(scripts, "works_then_exits"), planner, supervisor, api_key=KEY,
        server="http://gb.invalid", adapter="fake", state=state, workspace=tmp_path / "ws",
        poll=0, sleep=sleep, empty_ticks=3,
        limits=sup.Limits(max_workers=1, max_children=3), merge=True, line="L1",
        base_branch="main",
    )
    return repo, old, sha, items["SIB-1"]


def test_the_drain_loop_rebases_a_sibling_when_a_merge_lands(
        tmp_path, scripts, state, monkeypatch):
    """`until._loop` itself makes the call, with the base it holds: `wave_base.ref`, which
    is `origin/main`. Putting the remote in front of that ref again resolves nothing, and
    every sibling then comes back `failed` with nothing pushed."""
    repo, old, sha, sibling = _run_loop(tmp_path, scripts, state, monkeypatch)

    tip = _remote_tip(repo, "gb/sib")
    assert tip != old, "the loop left the sibling branch where it was"
    assert subprocess.run(["git", "merge-base", "--is-ancestor", sha, tip],
                          cwd=repo).returncode == 0
    notes = [e["detail"] for e in sibling["evidence"]]
    assert any(f"gbfleet: head is {tip}" in n and "onto origin/main" in n for n in notes)
    assert not any("origin/origin" in n for n in notes)
    assert sibling["status"] == "next"


def test_the_drain_loop_writes_a_refused_note_without_another_merge(
        tmp_path, scripts, state, monkeypatch):
    refused: list = []

    def refuse(args):
        if not refused and "gbfleet: rebased" in str(args.get("evidence")):
            refused.append(args)
            return True
        return False

    repo, old, _, sibling = _run_loop(tmp_path, scripts, state, monkeypatch, refuse)

    tip = _remote_tip(repo, "gb/sib")
    assert refused and tip != old
    notes = [e["detail"] for e in sibling["evidence"]]
    assert len([n for n in notes if f"gbfleet: head is {tip}" in n]) == 1


# ---- a rebase that could not be done, and a head this run moved ------------------------------

def _refuse_pushes(remote: Path, branch: str) -> Path:
    """The remote refuses every push to `branch`, the way a protected branch does."""
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nwhile read old new ref; do\n"
                    f"  [ \"$ref\" = \"refs/heads/{branch}\" ] && exit 1\ndone\nexit 0\n")
    hook.chmod(0o755)
    return hook


def test_a_failed_rebase_is_said_on_the_item_once_and_tried_again(tmp_path):
    remote, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    hook = _refuse_pushes(remote, "gb/sib")
    planner, state = _Planner(), ur.RebaseState()

    first = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()], state=state)
    again = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()], state=state)

    # A refusal is not somebody else's push: the branch is where the drain recorded it.
    assert [g.outcome for g in first] == [ur.REBASE_FAILED]
    assert [g.outcome for g in again] == [ur.REBASE_FAILED]
    assert _remote_tip(repo, "gb/sib") == old
    (update,) = planner.updates()
    assert "status" not in update
    note = update["evidence"][0]["detail"]
    assert ur.REBASE_FAILED_MARK in note and "MRG-1 merged" in note and old[:12] in note
    assert "push refused" in note

    hook.unlink()
    third = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()], state=state)

    assert [g.outcome for g in third] == [ur.REBASE_CLEAN]
    assert _remote_tip(repo, "gb/sib") == third[0].head != old
    fourth = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()], state=state)
    assert fourth == []


def test_a_failure_a_restarted_drain_already_noted_is_not_noted_again(tmp_path):
    remote, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    _refuse_pushes(remote, "gb/sib")
    said = f"{ur.REBASE_FAILED_MARK} after MRG-1 merged: gb/sib at {old[:12]} was not rebased"
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha),
                             rows=[_row(evidence=[{"kind": "note", "detail": said}])])

    assert [g.outcome for g in got] == [ur.REBASE_FAILED] and planner.updates() == []


def test_two_merges_in_one_tick_do_not_read_the_drains_own_push_as_moved(tmp_path):
    """Both merges share a file with the sibling and the row is read once, so its
    `gbfleet: head is` note is the head from before the first rebase."""
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    one = _merge_to_main(repo, "shared.txt", _edit({2: "first merge\n"}))
    two = _merge_to_main(repo, "shared.txt", _edit({2: "first merge\n", 9: "second merge\n"}))
    row = _row(evidence=[{"kind": "note", "detail": f"gbfleet: head is {old}"}])
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE,
                             {**_merged(one, "MRG-1"), **_merged(two, "MRG-2")}, rows=[row])

    assert [g.outcome for g in got] == [ur.REBASE_CLEAN]
    tip = _remote_tip(repo, "gb/sib")
    for sha in (one, two):
        assert subprocess.run(["git", "merge-base", "--is-ancestor", sha, tip],
                              cwd=repo).returncode == 0
    assert len(planner.updates()) == 1


def test_a_second_merge_rebases_the_head_this_run_pushed(tmp_path):
    """The row still carries the note from before the first rebase (a stale read, or a
    note the server refused). The head on the remote is the one this run pushed."""
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    row = _row(evidence=[{"kind": "note", "detail": f"gbfleet: head is {old}"}])
    planner, state = _Planner(), ur.RebaseState()
    one = _merge_to_main(repo, "shared.txt", _edit({2: "first merge\n"}))
    first = ur.rebase_siblings(planner, repo, BASE, _merged(one, "MRG-1"), rows=[row],
                               state=state)
    two = _merge_to_main(repo, "shared.txt", _edit({2: "first merge\n", 9: "second merge\n"}))

    second = ur.rebase_siblings(planner, repo, BASE,
                                {**_merged(one, "MRG-1"), **_merged(two, "MRG-2")},
                                rows=[row], state=state)

    assert [g.outcome for g in first] == [ur.REBASE_CLEAN]
    assert [g.outcome for g in second] == [ur.REBASE_CLEAN]
    assert second[0].old == first[0].head
    assert _remote_tip(repo, "gb/sib") == second[0].head


def test_a_base_that_does_not_resolve_is_said_and_asked_again(tmp_path, monkeypatch):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    events: list = []
    monkeypatch.setattr(ur.observe, "emit", lambda event, **kw: events.append((event, kw)))
    planner, state = _Planner(), ur.RebaseState()

    got = ur.rebase_siblings(planner, repo, "origin/origin/main", _merged(sha),
                             rows=[_row()], state=state)

    assert got == [] and _remote_tip(repo, "gb/sib") == old
    (said,) = [kw["detail"] for event, kw in events if event == "sibling_rebase_unresolved"]
    assert "origin/origin/main does not resolve" in said and "MRG-1" in said
    # Not marked as looked at: the same merge is acted on once the ref is right.
    later = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()], state=state)
    assert [g.outcome for g in later] == [ur.REBASE_CLEAN]


def test_a_status_that_could_not_be_read_is_read_again(tmp_path):
    """The `review` listing fails on the first pass. The merge is not marked as looked at,
    so the sibling in review is rebased on the next one."""
    from gbfleet.client import ServerUnreachable

    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))

    class _Flaky(_Planner):
        down = True

        def call(self, name, **kw):
            if name == "search_items":
                if kw.get("status") == "review":
                    if self.down:
                        raise ServerUnreachable("no reply", tool="search_items")
                    return {"results": [_row()]}
                return {"results": []}
            return super().call(name, **kw)

    planner, state = _Flaky(), ur.RebaseState()
    first = ur.rebase_siblings(planner, repo, BASE, _merged(sha), state=state)
    planner.down = False
    second = ur.rebase_siblings(planner, repo, BASE, _merged(sha), state=state)

    assert first == []
    assert [g.outcome for g in second] == [ur.REBASE_CLEAN]


def test_a_failure_whose_note_was_refused_is_noted_on_the_next_pass(tmp_path):
    from gbfleet.client import ServerUnreachable

    remote, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    _refuse_pushes(remote, "gb/sib")

    class _Down(_Planner):
        down = True

        def call(self, name, **kw):
            if name == "update_item" and self.down:
                raise ServerUnreachable("no reply", tool="update_item")
            return super().call(name, **kw)

    planner, state = _Down(), ur.RebaseState()
    ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()], state=state)
    assert planner.updates() == []
    planner.down = False
    ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()], state=state)

    (update,) = planner.updates()
    assert ur.REBASE_FAILED_MARK in update["evidence"][0]["detail"]


def test_a_failed_sibling_that_left_the_board_is_not_tried_for_ever(tmp_path):
    remote, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    _refuse_pushes(remote, "gb/sib")
    planner, state = _Planner(), ur.RebaseState()

    ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()], state=state)
    assert state.retry == {("MRG-1", "SIB-1")}
    gone = ur.rebase_siblings(planner, repo, BASE, _merged(sha),
                              rows=[_row(status="done")], state=state)

    assert gone == [] and state.retry == set()


# ---- an item write the server refused (GRPH-2899) -------------------------------------------

class _Board(_Planner):
    """A planner over stored rows. The next `refusals` item writes fail; with `lost`, they
    are stored and only the reply is lost."""

    def __init__(self, *rows, refusals=1, lost=False):
        super().__init__({r["id"]: r for r in rows})
        self.refusals, self.lost = refusals, lost

    def call(self, name, **kw):
        from gbfleet.client import ServerUnreachable

        if name == "update_item":
            refused = self.refusals > 0
            self.refusals -= refused
            if not refused or self.lost:
                row = self.details[kw["id"]]
                row["evidence"] = row["evidence"] + kw["evidence"]
                row["status"] = kw.get("status", row["status"])
            if refused:
                raise ServerUnreachable("no reply", tool="update_item")
        return super().call(name, **kw)


def _conflicted(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({5: "sibling side\n"}))
    return repo, old, _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n"}))


def _clean(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    return repo, old, _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))


def _passes(planner, repo, sha, state, n, **kw):
    """`n` passes, each over the rows the board holds then."""
    return [ur.rebase_siblings(planner, repo, BASE, _merged(sha),
                               rows=[dict(planner.details["SIB-1"])], state=state, **kw)
            for _ in range(n)]


def _details(planner):
    return [e["detail"] for e in planner.details["SIB-1"]["evidence"]]


def test_a_conflict_whose_handoff_was_refused_is_handed_off_once_on_the_next_pass(tmp_path):
    repo, old, sha = _conflicted(tmp_path)
    planner, state = _Board(_row()), ur.RebaseState()

    _passes(planner, repo, sha, state, 1)
    assert planner.details["SIB-1"]["status"] == "review" and _details(planner) == []
    assert ("MRG-1", "SIB-1") not in state.acted

    _passes(planner, repo, sha, state, 3)

    assert planner.details["SIB-1"]["status"] == "next"
    (note,) = _details(planner)
    assert ur.REBASE_CONFLICT_MARK in note and old[:12] in note and "sibling side" in note
    assert ("MRG-1", "SIB-1") in state.acted and state.owed == {}
    assert _remote_tip(repo, "gb/sib") == old


def test_a_clean_rebase_whose_note_was_refused_is_noted_on_the_next_pass(tmp_path):
    repo, old, sha = _clean(tmp_path)
    planner, state = _Board(_row()), ur.RebaseState()

    _passes(planner, repo, sha, state, 1)
    tip = _remote_tip(repo, "gb/sib")
    assert tip != old and _details(planner) == []

    _passes(planner, repo, sha, state, 3)

    (note,) = _details(planner)
    assert f"gbfleet: head is {tip}" in note
    # A restarted drain reads the branch as its own push.
    assert ur.recorded_head(planner.details["SIB-1"], "") == tip
    assert planner.details["SIB-1"]["status"] == "review" and state.owed == {}


def test_a_write_whose_reply_was_lost_is_not_made_twice(tmp_path):
    for n, setup in enumerate((_conflicted, _clean)):
        (tmp_path / str(n)).mkdir()
        repo, _, sha = setup(tmp_path / str(n))
        planner, state = _Board(_row(), lost=True), ur.RebaseState()

        _passes(planner, repo, sha, state, 3)

        assert len(_details(planner)) == 1 and state.owed == {}


def test_an_owed_head_is_not_noted_once_the_branch_has_moved_on(tmp_path):
    """Written late, it would become the latest recorded head and name the wrong commit."""
    repo, _, sha = _clean(tmp_path)
    planner, state = _Board(_row()), ur.RebaseState()
    _passes(planner, repo, sha, state, 1)
    git(repo, "checkout", "-q", "-b", "gb/sib", "origin/gb/sib")
    _write(repo, "other.txt", "child\n", "a child pushed")
    git(repo, "push", "-q", "origin", "gb/sib")

    _passes(planner, repo, sha, state, 1)

    assert _details(planner) == [] and state.owed == {}


def test_an_owed_handoff_leaves_a_live_child_and_a_blocked_item_alone(tmp_path):
    repo, _, sha = _conflicted(tmp_path)
    planner, state = _Board(_row()), ur.RebaseState()
    _passes(planner, repo, sha, state, 1)

    planner.details["SIB-1"]["status"] = "blocked"
    _passes(planner, repo, sha, state, 1)
    assert planner.details["SIB-1"]["status"] == "blocked" and state.owed

    planner.details["SIB-1"]["status"] = "in_progress"
    child = SimpleNamespace(branch="gb/sib", held_items=["SIB-1"],
                            process=SimpleNamespace(poll=lambda: None))
    _passes(planner, repo, sha, state, 1, live=[child])
    assert planner.details["SIB-1"]["status"] == "in_progress"
    assert _details(planner) == [] and state.owed == {}


def test_a_write_refused_the_same_way_every_pass_is_logged_once(tmp_path, monkeypatch):
    repo, _, sha = _conflicted(tmp_path)
    events: list = []
    monkeypatch.setattr(ur.observe, "emit", lambda event, **kw: events.append(event))
    planner, state = _Board(_row(), refusals=4), ur.RebaseState()

    _passes(planner, repo, sha, state, 4)
    assert events.count("sibling_rebase_unrecorded") == 1 and state.owed
    _passes(planner, repo, sha, state, 1)
    assert planner.details["SIB-1"]["status"] == "next" and state.owed == {}


# ---- a conflict the branch already resolved in a merge commit (GRPH-3216) -------------------

RESOLVED = {5: "both sides\n"}


def _resolved_by_merge(tmp_path, resolution=None) -> tuple[Path, Path, str]:
    """A sibling that conflicted with a first merge and whose child merged the trunk."""
    remote, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({5: "sibling side\n"}))
    _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n"}))
    git(repo, "checkout", "-q", "-b", "gb/sib", "origin/gb/sib")
    assert subprocess.run(["git", *_CFG, "merge", "-q", "origin/main"], cwd=repo,
                          capture_output=True).returncode != 0
    (repo / "shared.txt").write_text(_edit(resolution or RESOLVED))
    git(repo, "commit", "-q", "-am", "merge the trunk")
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "push", "-q", "origin", "gb/sib")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-q", "-D", "gb/sib")
    return remote, repo, head


def _is_ancestor(repo: Path, old: str, new: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", old, new],
                          cwd=repo).returncode == 0


def test_a_conflict_resolved_in_a_merge_commit_is_not_handed_to_a_child_again(tmp_path):
    from gbfleet import propose

    _, repo, old = _resolved_by_merge(tmp_path)
    sha = _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n", 15: "later\n"}))
    # The premise: a plain replay of that head conflicts on what the merge commit resolved.
    git(repo, "checkout", "-q", "--detach", old)
    assert subprocess.run(["git", *_CFG, "rebase", "origin/main"], cwd=repo,
                          capture_output=True).returncode != 0
    git(repo, "rebase", "--abort")
    git(repo, "checkout", "-q", "main")
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_listed()])

    assert [g.outcome for g in got] == [ur.REBASE_CLEAN]
    tip = _remote_tip(repo, "gb/sib")
    assert tip == got[0].head != old
    # A fast-forward of the branch that carries the merge and keeps the resolution.
    assert _is_ancestor(repo, old, tip) and _is_ancestor(repo, sha, tip)
    assert git(repo, "show", f"{tip}:shared.txt") + "\n" == _edit({**RESOLVED, 15: "later\n"})
    # As after a clean replay: a new head to run CI on, no status change, no conflict note.
    (update,) = planner.updates()
    note = update["evidence"][0]["detail"]
    assert "status" not in update and ur.REBASE_CONFLICT_MARK not in note
    assert f"gbfleet: head is {tip}" in note and "CI runs on the new head" in note
    assert "merged origin/main into gb/sib" in note and "every commit replayed" not in note
    # A sign-off of the head before it carries over by the rule for a clean replay, and one
    # of an earlier head (before the child's resolution) does not.
    assert propose.replays_clean(repo, old, tip, "origin/main")
    assert not propose.replays_clean(repo, f"{old}^1", tip, "origin/main")


def test_a_recorded_resolution_git_stages_itself_does_not_read_as_a_failed_rebase(
        tmp_path, monkeypatch):
    """GRPH-3217: with `rerere.autoupdate` on in the operator's git config, the replay stops
    with the recorded resolution staged and no unmerged file. A CI runner set that way failed
    three tests here. Sabotage: drop `_NO_RERERE` from the rebase and the outcome is failed."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    for n, key in enumerate(("rerere.enabled", "rerere.autoupdate")):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{n}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{n}", "true")
    _, repo, old = _resolved_by_merge(tmp_path)
    _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n", 15: "later\n"}))
    # The premise: git replays the recorded resolution, stops, and leaves nothing unmerged.
    git(repo, "checkout", "-q", "--detach", old)
    assert subprocess.run(["git", *_CFG, "rebase", "origin/main"], cwd=repo,
                          capture_output=True).returncode != 0
    assert git(repo, "diff", "--name-only", "--diff-filter=U") == ""
    git(repo, "rebase", "--abort")
    git(repo, "checkout", "-q", "main")

    outcome, head, _, _, why = ur.rebase_branch(repo, "gb/sib", "origin/main", old)

    assert outcome == ur.REBASE_CLEAN, why
    assert "conflicts in shared.txt" in why and _remote_tip(repo, "gb/sib") == head
    assert git(repo, "show", f"{head}:shared.txt") + "\n" == _edit({**RESOLVED, 15: "later\n"})


def test_a_branch_that_conflicts_under_a_replay_and_a_merge_goes_to_a_child(tmp_path):
    """The branch resolved line 5; the new merge changes line 12 against it."""
    _, repo, old = _resolved_by_merge(tmp_path, {**RESOLVED, 12: "sibling twelve\n"})
    sha = _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n", 12: "merged twelve\n"}))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_listed()])

    assert [g.outcome for g in got] == [ur.REBASE_CONFLICT]
    assert got[0].files == ("shared.txt",) and _remote_tip(repo, "gb/sib") == old
    # The hunk still open is quoted, and the one the branch resolved is not a conflict.
    assert "sibling twelve" in got[0].hunks and "merged twelve" in got[0].hunks
    assert "sibling side" not in got[0].hunks
    (update,) = planner.updates()
    assert update["status"] == "next"
    note = update["evidence"][0]["detail"]
    assert got[0].hunks in note and "Conflicting files: shared.txt" in note
    assert ur.conflicted_from({"evidence": update["evidence"]}) == (old, 0)


def test_an_edit_made_only_in_a_merge_commit_is_not_dropped_by_a_clean_replay(tmp_path):
    """The replay reports no conflict and loses the edit, so the merge is what is pushed."""
    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    _merge_to_main(repo, "shared.txt", _edit({2: "first merge\n"}))
    git(repo, "checkout", "-q", "-b", "gb/sib", "origin/gb/sib")
    git(repo, "merge", "-q", "--no-commit", "origin/main")
    (repo / "other.txt").write_text("fixed in the merge\n")
    git(repo, "commit", "-q", "-am", "merge the trunk and fix what it broke")
    git(repo, "push", "-q", "origin", "gb/sib")
    git(repo, "checkout", "-q", "main")
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "first merge\n", 9: "second\n"}))

    got = ur.rebase_siblings(_Planner(), repo, BASE, _merged(sha), rows=[_listed()])

    assert [g.outcome for g in got] == [ur.REBASE_CLEAN]
    assert "drops changes" in got[0].reason
    assert git(repo, "show", f"{_remote_tip(repo, 'gb/sib')}:other.txt") == "fixed in the merge"


def test_a_merged_head_is_not_pushed_over_a_branch_someone_else_moved(tmp_path):
    """The remote moves between the read and the push. The merge is refused by the lease,
    also when the branch was moved back, where a plain push would be a fast-forward."""
    for n, back in enumerate((False, True)):
        (tmp_path / str(n)).mkdir()
        _, repo, old = _resolved_by_merge(tmp_path / str(n))
        _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n", 15: "later\n"}))
        if back:
            moved = git(repo, "rev-parse", f"{old}^1")
        else:
            git(repo, "checkout", "-q", "--detach", old)
            moved = _write(repo, "other.txt", "elsewhere\n", "else")
            git(repo, "checkout", "-q", "main")
        git(repo, "push", "-q", "-f", "origin", f"{moved}:refs/heads/gb/sib")

        outcome, _, _, _, why = ur.rebase_branch(repo, "gb/sib", "origin/main", old)

        assert outcome == ur.REBASE_MOVED and "moved by someone else" in why
        assert _remote_tip(repo, "gb/sib") == moved


# ---- the acceptance the handoff prints (GRPH-3216) ------------------------------------------

def _handoff_note(tmp_path, planner) -> str:
    repo, _, sha = _conflicted(tmp_path)
    ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_listed()])
    (update,) = planner.updates()
    return update["evidence"][0]["detail"]


def test_the_handoff_says_none_written_only_for_an_item_read_in_full(tmp_path):
    note = _handoff_note(tmp_path, _Planner({
        "SIB-1": _row(desc="Do the thing."), "MRG-1": _row("MRG-1", desc="")}))

    assert f"SIB-1's acceptance:\n{ur.ACCEPTANCE_NONE}" in note
    assert f"MRG-1's acceptance:\n{ur.ACCEPTANCE_NONE}" in note
    assert ur.ACCEPTANCE_UNREAD not in note


def test_an_item_that_could_not_be_read_is_not_said_to_have_no_acceptance(tmp_path):
    from gbfleet.client import ServerUnreachable

    class _Unread(_Planner):
        def call(self, name, **kw):
            if name == "get_item_details":
                raise ServerUnreachable("no reply", tool=name)
            return super().call(name, **kw)

    note = _handoff_note(tmp_path, _Unread())

    assert f"SIB-1's acceptance:\n{ur.ACCEPTANCE_UNREAD}" in note
    assert f"MRG-1's acceptance:\n{ur.ACCEPTANCE_UNREAD}" in note
    assert ur.ACCEPTANCE_NONE not in note


def test_an_owed_handoff_carries_the_acceptance_read_when_it_is_written(tmp_path):
    repo, _, sha = _conflicted(tmp_path)
    planner = _Board(_row(desc="## Acceptance\n- sibling keeps B\n"))
    state = ur.RebaseState()

    for _ in range(2):
        ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_listed()], state=state)

    (note,) = _details(planner)
    assert "SIB-1's acceptance:\n- sibling keeps B" in note
    assert f"MRG-1's acceptance:\n{ur.ACCEPTANCE_UNREAD}" in note


def test_acceptance_is_found_in_each_shape_the_server_reads():
    for opening in ("## Acceptance", "### Acceptance criteria", "## Acceptance (D3)",
                    "**Acceptance:**", "**Acceptance**", "__Acceptance.__", "Acceptance:",
                    "**Acceptance (D3):**", "## Tests"):
        text = f"Intro on acceptance in general.\n\n{opening}\n- one\n- two\n\n## Notes\nx"
        assert ur.acceptance_of({"description": text}) == "- one\n- two", opening
    assert ur.acceptance_of({"description": "The acceptance is not written yet."}) == ""
    assert ur.acceptance_of({"description": "## Tests that broke\n- one"}) == ""
    both = "Acceptance: see below.\n\n## Tests\n- t\n\n## Acceptance\n- real\n"
    assert ur.acceptance_of({"description": both}) == "- real"

"""The supervisor finishes the merge after sign-off, opt-in (GRPH-846).

`done` is a ledger state, not a git state. After `sign_off` the PR sat as a draft until a
person merged it — and `until` HOLDS every item whose finished dependency is not on the base
(GRPH-798), so each such PR was idle fleet time waiting for a click. This is the click.

Two sabotage anchors the item names:
- compare branch NAMES instead of the head commit to the attested commit → the post-review
  push test in `test_propose.py` must fail;
- default the flag ON → `test_until_without_merge_never_calls_gh` must fail.

And the criterion that makes the feature worth having: after a merge, the GRPH-798 hold on
a dependant clears on the next tick, without a restart — walked here against a real remote.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from gbfleet import propose as propose_mod
from gbfleet import supervisor as sup
from gbfleet.client import ALLOWED_TOOLS, Graphban, NotPermitted, ServerUnreachable
from gbfleet.supervisor import MERGE_RECHECK_S, Merger, Wave
from gbfleet.until import PLANNER_TOOLS, run

from tests.test_propose import MERGE_OID, REVIEWED, _Forge, _Forges, _att, gh  # noqa: F401
from tests.test_supervisor import KEY, _factory
from tests.test_until import _error, _mcp

from conftest import telemetry_ack  # noqa: E402

REPO = Path("/tmp/does-not-matter")


def _done_item(item_id: str, *, reviewed: str = REVIEWED, green: str = REVIEWED,
               branch: str = "gb/w-1", status: str = "done") -> dict:
    return {
        "id": item_id, "status": status, "branch": branch, "pr": None,
        "evidence": [_att("github-actions", green, ("suite_green", True)),
                     _att("fleet.sign_off", reviewed, ("independent_review", True))],
    }


def _stored(rows) -> list[dict]:
    """What the SERVER keeps of a receipt: `{kind, detail, url}`, plus `commit` on a `url`
    or an attestation — the shape `items.normalize_evidence` stores, pinned on the server
    side in backend/tests/test_merge_receipt.py. The first version of these fakes extended
    the raw payload, so a `commit` the real server dropped stayed visible to the walk and
    the hold-lift criterion passed against a ledger that would never have shown it."""
    out = []
    for e in rows or []:
        row = {"kind": e.get("kind") or "note", "detail": e.get("detail") or "",
               "url": e.get("url") or ""}
        if row["kind"] in ("url", "attestation") and e.get("commit"):
            row["commit"] = e["commit"]
        if row["kind"] == "attestation":
            row["adapter"] = e.get("adapter"); row["predicates"] = e.get("predicates")
        out.append(row)
    return out


class _Ledger:
    """A fake Graphban `call`: hands out items and records every write."""

    def __init__(self, items: dict[str, dict], *, allowed=None, release=None,
                 merge_method=None):
        self.items = items
        # GRPH-1428: `get_context`'s `gitops.merge_method`. Unset by default.
        self.merge_method = merge_method
        self.allowed = allowed
        # GRPH-1109's shape on `fleet_status`. Unset by default, as on a new box.
        self.release = release if release is not None else {"ref": None, "source": "unmeasured"}
        self.calls: list[tuple[str, dict]] = []

    def call(self, tool, **kw):
        if self.allowed is not None and tool not in self.allowed:
            raise NotPermitted(f"this credential may not call {tool!r}")
        self.calls.append((tool, kw))
        if tool == "get_item_details":
            return dict(self.items[kw["id"]])
        if tool == "search_items":
            # GRPH-880: filter by the requested status, not just "review".
            status = kw.get("status")
            return {"results": [r for r in self.items.values()
                               if r["status"] == (status or r["status"])]}
        if tool == "update_item":
            self.items[kw["id"]].setdefault("evidence", []).extend(_stored(kw.get("evidence")))
            return {"id": kw["id"]}
        if tool == "bounce":
            return {"id": kw["id"]}
        if tool == "fleet_status":
            if isinstance(self.release, Exception):
                raise self.release
            return {"agents": [], "release_ref": self.release}
        if tool == "get_context":
            return {"gitops": {"merge_method": {
                "value": self.merge_method,
                "source": "project" if self.merge_method else "unmeasured"}}}
        raise AssertionError(f"unexpected call {tool}")

    def wrote(self, tool: str) -> list[dict]:
        return [kw for t, kw in self.calls if t == tool]


def _only_gh(fake):
    """Intercept `gh` and nothing else. `propose.subprocess` IS the `subprocess` module, so a
    patch there is global — and the loop under test runs real git through the same door."""
    real = subprocess.run

    def run(argv, **kw):
        return fake(argv, **kw) if argv and argv[0] == "gh" else real(argv, **kw)
    return run


@pytest.fixture()
def forge(monkeypatch):
    def _wire(fake):
        monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
        monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(fake))
        return fake
    return _wire


# ---- the merger on its own ---------------------------------------------------------------------

def test_an_item_already_done_with_attestation_is_merged_and_recorded(forge):
    """GRPH-880: an item already `done` with a fleet.sign_off attestation is a candidate on
    the first tick — no requirement that this process saw it leave review. The MERGE COMMIT
    is recorded on the item because a squash rewrites the SHA."""
    gh = forge(_Forge(draft=True))
    # Item is already done with the attestation when the wave starts.
    ledger = _Ledger({"SA-417": _done_item("SA-417", status="done")})
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()

    landed = merger.tick(wave)

    assert landed is True
    got = wave.merged["SA-417"]
    assert got.ok and got.commit == MERGE_OID
    assert "pr merge" in [" ".join(c[1:3]) for c in gh.calls]
    receipts = ledger.wrote("update_item")
    assert len(receipts) == 1 and receipts[0]["id"] == "SA-417"
    row = receipts[0]["evidence"][0]
    assert row["kind"] == "url" and row["commit"] == MERGE_OID and row["url"].endswith("/pull/9")
    assert "SA-417" not in merger.watching, "a merged item is still being re-asked"


def test_off_by_default_the_merger_asks_nothing(forge):
    gh = forge(_Forge())
    ledger = _Ledger({"SA-417": _done_item("SA-417")})
    merger = Merger(REPO, ledger)

    # note_hold adds the item as a candidate, but the merger is disabled.
    merger.note_hold([{"id": "SA-417", "commits": [REVIEWED]}])
    landed = merger.tick(Wave())

    assert merger.enabled is False and landed is False
    assert gh.calls == [] and ledger.calls == []


def test_a_bounced_item_is_not_a_candidate(forge):
    """GRPH-880: a bounce is a verdict, not a merge miss. An item with status != done is
    never a candidate, even if it has an attestation. Nothing asked of the forge."""
    gh = forge(_Forge())
    # Item has the attestation but status is "next" (bounced).
    ledger = _Ledger({"SA-417": _done_item("SA-417", status="next")})
    merger = Merger(REPO, ledger, enabled=True)

    merger.tick(Wave())

    assert gh.calls == []
    assert "SA-417" not in merger.watching


def test_a_held_dependency_is_a_candidate(forge):
    """The GRPH-798 hold names a finished item whose PR is the click the dependant waits on.
    That is the merge most worth finishing."""
    gh = forge(_Forge(draft=False))
    ledger = _Ledger({"SA-417": _done_item("SA-417")})
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()

    merger.note_hold([{"id": "SA-417", "title": "t", "commits": [REVIEWED]}])
    merger.tick(wave)

    assert wave.merged["SA-417"].ok
    assert "pr merge" in [" ".join(c[1:3]) for c in gh.calls]


def test_a_moved_head_is_bounced_with_the_planner_agent_id(forge):
    """Head moved after sign-off: the item goes back to its author, carrying the planner
    agent_id (the server refuses an unidentified bounce), and leaves watching."""
    gh = forge(_Forge(draft=True, head="b" * 40))
    ledger = _Ledger({"SA-417": _done_item("SA-417")})
    merger = Merger(REPO, ledger, enabled=True, agent_id="GRPH-PLANNER")
    wave = Wave()

    merger.note_hold([{"id": "SA-417", "commits": [REVIEWED]}])
    merger.tick(wave, now=lambda: 1000.0)
    got = wave.merged["SA-417"]
    assert not got.ok and not got.skipped and "reviewed commit" in got.reason
    assert [" ".join(c[1:3]) for c in gh.calls] == ["pr view"]
    bounces = ledger.wrote("bounce")
    assert len(bounces) == 1
    assert bounces[0]["id"] == "SA-417" and bounces[0]["agent_id"] == "GRPH-PLANNER"
    notes = ledger.wrote("update_item")
    assert len(notes) == 1 and notes[0]["evidence"][0]["kind"] == "note"
    assert "reopened to next" in notes[0]["evidence"][0]["detail"]
    assert "reviewed commit" in notes[0]["evidence"][0]["detail"]
    assert "SA-417" not in merger.watching


def test_a_ci_hold_leaves_the_item_watched_and_is_re_asked_later(forge):
    """CI that has not attested is a hold: nothing is bounced, the item stays watched, and
    it is not re-asked inside the recheck interval.

    A missing PR is terminal (GRPH-1348) — that case leaves `done` and is not this hold.
    Sabotage: treat "CI has not attested" as a leave-done marker and this bounces."""
    gh = forge(_Forge(draft=False))
    ledger = _Ledger({"SA-417": _done_item("SA-417", green="c" * 40)})
    merger = Merger(REPO, ledger, enabled=True, agent_id="GRPH-PLANNER")
    wave = Wave()
    clock = {"t": 1000.0}

    merger.note_hold([{"id": "SA-417", "commits": [REVIEWED]}])
    merger.tick(wave, now=lambda: clock["t"])
    got = wave.merged["SA-417"]
    assert not got.ok and not got.skipped
    assert ledger.wrote("bounce") == [] and ledger.wrote("update_item") == []
    assert "SA-417" in merger.watching
    n = len(gh.calls)

    clock["t"] += MERGE_RECHECK_S / 2
    merger.tick(wave, now=lambda: clock["t"])
    assert len(gh.calls) == n, "re-asked the forge inside the recheck interval"

    clock["t"] += MERGE_RECHECK_S
    merger.tick(wave, now=lambda: clock["t"])
    assert len(gh.calls) > n, "never re-asked after the interval"


def test_skipped_is_final_and_pending_is_not(forge):
    """Skipped (BLOCKED) is final — item removed from watching. Pending (auto-merge armed)
    is not — item stays in watching for re-ask."""
    # Test skipped (BLOCKED) scenario.
    gh = forge(_Forge(draft=False, status="BLOCKED"))
    ledger = _Ledger({"SA-417": _done_item("SA-417")})
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()

    merger.note_hold([{"id": "SA-417", "commits": [REVIEWED]}])
    merger.tick(wave)
    assert wave.merged["SA-417"].skipped and "SA-417" not in merger.watching


def test_pending_stays_in_watching(forge):
    """Pending (auto-merge armed, lands=False) is not final — item stays in watching."""
    gh = forge(_Forge(draft=False, lands=False))
    ledger = _Ledger({"SA-418": _done_item("SA-418")})
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()

    merger.note_hold([{"id": "SA-418", "commits": [REVIEWED]}])
    merger.tick(wave)
    assert wave.merged["SA-418"].pending and "SA-418" in merger.watching


def test_a_merge_refetches_the_base(forge, monkeypatch):
    """The trunk moved; a remote-tracking ref is only as fresh as the last fetch. Without
    this the dependency check goes on measuring the merge as absent."""
    forge(_Forge(draft=False))
    fetched: list[tuple] = []
    monkeypatch.setattr(sup.wt_mod, "refresh_ref", lambda repo, remote, ref: fetched.append((remote, ref)) or True)
    ledger = _Ledger({"SA-417": _done_item("SA-417")})
    merger = Merger(REPO, ledger, enabled=True, remote="origin", base="origin/main")

    merger.note_hold([{"id": "SA-417", "commits": [REVIEWED]}])
    merger.tick(Wave())

    # Once before the ancestor check, so a squash that just landed is in this clone, and
    # once after the merge so the dependency read sees the new tip (GRPH-1348).
    assert fetched == [("origin", "origin/main"), ("origin", "origin/main")]


def test_a_client_without_the_tools_disables_the_merger_once(forge):
    """A supervisor client holds two reads. Under the flag the CLI widens it; if some caller
    does not, the merger says so once and stops asking, rather than a refusal per tick."""
    gh = forge(_Forge())
    ledger = _Ledger({"SA-417": _done_item("SA-417")}, allowed=ALLOWED_TOOLS)
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()

    merger.note_hold([{"id": "SA-417", "commits": [REVIEWED]}])
    merger.tick(wave)
    merger.tick(wave)

    assert "get_item_details" in merger.disabled_because
    assert gh.calls == [] and wave.merged == {}


def test_a_merge_that_cannot_be_recorded_is_a_failure_not_a_silence(forge):
    """Merged on the forge and unrecorded in the ledger is the state GRPH-798 cannot see
    past. It is reported on the wave rather than left for someone to notice."""
    forge(_Forge(draft=False))

    class _NoWrite(_Ledger):
        def call(self, tool, **kw):
            if tool == "update_item":
                raise NotPermitted("may not")
            return super().call(tool, **kw)

    ledger = _NoWrite({"SA-417": _done_item("SA-417")})
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()

    merger.note_hold([{"id": "SA-417", "commits": [REVIEWED]}])
    merger.tick(wave)

    assert wave.merged["SA-417"].ok
    assert any("merged as" in f and "not recorded" in f for f in wave.failures)


# ---- GRPH-880: attestation-based candidacy -----------------------------------------------------

def test_two_phase_item_already_done_before_merge_wave_starts(forge):
    """THE CALL for GRPH-880. An item is already `done` with a fleet.sign_off attestation
    BEFORE the `--merge` wave starts. Under the old set-difference, this item was invisible
    because it was never in this process's `in_review`. Now it is a candidate on the first
    tick because candidacy is a READ of the attestation, not an observation of departure."""
    gh = forge(_Forge(draft=True))
    # Item is already done with the attestation when the wave starts — no review observation.
    ledger = _Ledger({"SA-417": _done_item("SA-417", status="done")})
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()

    # First tick: should discover and merge the item.
    landed = merger.tick(wave)

    assert landed is True, "two-phase miss: item already done was not merged"
    assert wave.merged["SA-417"].ok
    assert "pr merge" in [" ".join(c[1:3]) for c in gh.calls]


def test_prd_scope_excludes_items_from_other_prds(forge):
    """GRPH-880: `--prd X --merge` does not merge a done item whose prd_id is not X, unless
    a GRPH-798 hold names it. The scope filter prevents cross-PRD merges."""
    gh = forge(_Forge(draft=True))
    # Item belongs to PRD-OTHER, not PRD-X.
    item = _done_item("SA-417", status="done")
    item["prd_id"] = "PRD-OTHER"
    ledger = _Ledger({"SA-417": item})
    # Merger is scoped to PRD-X.
    merger = Merger(REPO, ledger, enabled=True, prd_id="PRD-X")
    wave = Wave()

    merger.tick(wave)

    # Item should NOT be merged because it's outside the scope.
    assert gh.calls == [], "merged an item outside the PRD scope"
    assert wave.merged == {}


def test_prd_scope_hold_dep_bypasses_filter(forge):
    """GRPH-880: a GRPH-798 hold dep bypasses the PRD scope filter. The hold names a
    finished item whose PR is the click the dependant waits on."""
    gh = forge(_Forge(draft=False))
    # Item belongs to PRD-OTHER, not PRD-X.
    item = _done_item("SA-417", status="done")
    item["prd_id"] = "PRD-OTHER"
    ledger = _Ledger({"SA-417": item})
    # Merger is scoped to PRD-X, but the item is added as a hold dep.
    merger = Merger(REPO, ledger, enabled=True, prd_id="PRD-X")
    wave = Wave()

    merger.note_hold([{"id": "SA-417", "title": "t", "commits": [REVIEWED]}])
    merger.tick(wave)

    # Item SHOULD be merged because it's a hold dep.
    assert wave.merged["SA-417"].ok
    assert "pr merge" in [" ".join(c[1:3]) for c in gh.calls]


def test_no_attestation_means_not_a_candidate(forge):
    """GRPH-880: an item without a fleet.sign_off attestation is not a candidate, even if
    it is done and has a PR."""
    gh = forge(_Forge(draft=True))
    # Item is done with a PR but no attestation.
    item = {"id": "SA-417", "status": "done", "branch": "gb/w-1", "pr": "https://github.com/x/y/pull/9",
            "evidence": []}
    ledger = _Ledger({"SA-417": item})
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()

    merger.tick(wave)

    assert gh.calls == [], "merged an item without a sign_off attestation"
    assert wave.merged == {}


def test_no_pr_means_not_a_candidate(forge):
    """GRPH-880: an item without a PR (or propose url receipt) is not a candidate, even if
    it is done with an attestation."""
    gh = forge(_Forge(draft=True))
    # Item is done with attestation but no PR.
    item = _done_item("SA-417", status="done")
    item["pr"] = None
    item["branch"] = ""  # No branch either.
    ledger = _Ledger({"SA-417": item})
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()

    merger.tick(wave)

    assert gh.calls == [], "merged an item without a PR"
    assert wave.merged == {}


# ---- through the loop ----------------------------------------------------------------------------

def _server(workspace: Path, *, items: dict[str, dict], review_first: bool = True,
            calls: list | None = None, delegations: list | None = None,
            related: dict[str, list] | None = None, clusters: list | None = None):
    """Planner + supervisor clients over one stateful mock Graphban.

    `items` is the ledger; `update_item` appends evidence to it, so a merge receipt written
    on one tick is what `related_work` reports on the next — the stateful half that lets the
    hold-lifting walk below be real rather than arranged.
    """
    seen = {"review_served": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        tool = body["params"]["name"]
        args = body["params"].get("arguments") or {}
        rid = body["id"]
        if calls is not None:
            calls.append((tool, args))
        if tool == "register_agent":
            return _mcp({"agent_id": "GRPH-P1", "active_role": "planner",
                         "eligible_roles": ["planner"], "tools_off_limits": []}, rid)
        if tool == "get_item_details":
            row = items.get(args.get("id"))
            if row is None:
                return _error("not_found", "no such item", rid)
            return _mcp({**row, "brief": {"lane": {"value": "backend"},
                                          "tier": {"value": "cheap"}, "text": "seed"}}, rid)
        if tool == "update_item":
            items[args["id"]].setdefault("evidence", []).extend(_stored(args.get("evidence")))
            return _mcp({"id": args["id"]}, rid)
        if tool == "related_work":
            return _mcp({"results": [dict(items[i]) | {"link_types": ["dependency"]}
                                     for i in (related or {}).get(args.get("id"), [])]}, rid)
        if tool == "search_items":
            if args.get("status") == "review":
                seen["review_served"] += 1
                # Held by a reviewer on the first read, gone on the next: signed off.
                rows = ([{"id": i, "branch": r.get("branch", ""), "review_claimed_by": "GRPH-R1"}
                         for i, r in items.items() if r["status"] == "review"]
                        if review_first and seen["review_served"] == 1 else [])
                for i, r in items.items():
                    if r["status"] == "review":
                        r["status"] = "done"
                return _mcp({"results": rows}, rid)
            if args.get("status") == "done":
                # GRPH-880: return done items for _discover_candidates.
                return _mcp({"results": [r for r in items.values() if r["status"] == "done"]}, rid)
            return _mcp({"results": []}, rid)
        if tool == "collision_clusters":
            # A cluster stays offered until its seed has been delegated.
            taken = {d.get("id") for d in (delegations or [])}
            rows = [{"items": list(c)} for c in (clusters or []) if c[0] not in taken]
            return _mcp({"clusters": rows, "total": len(rows)}, rid)
        if tool == "propose_allocation":
            return _mcp({"workers": 1, "reviewers": 0, "mapping": [], "rationale": "fixture"}, rid)
        if tool == "delegate":
            if delegations is not None:
                delegations.append(dict(args))
            return _mcp({"delegation_id": "d1", "state": "open", "brief": {},
                         "enrolment_code": "WORKER-BOUND1" if args.get("seat") else None}, rid)
        if tool == "mint_enrolment":
            return _mcp({"enrolment_code": "WORKER-MINTED", "role": "worker", "seat_id": "s1"}, rid)
        if tool == "retire_wave":
            return _mcp({"seats_revoked": 0, "agents": 0}, rid)
        trees = sorted(p for p in workspace.glob("*") if p.is_dir() and p.name != "logs")
        return _mcp({"agents": [{"id": f"GRPH-A{i + 1}", "worktree": str(p), "state": "idle",
                                 "enrolled": True, "enrolment_id": f"seat-{i + 1}",
                                 "holdings": []} for i, p in enumerate(trees)]}, rid)

    transport = httpx.MockTransport(handler)
    planner = Graphban("http://gb.invalid", KEY, allowed=PLANNER_TOOLS, transport=transport)
    supervisor = Graphban("http://gb.invalid", KEY, allowed=ALLOWED_TOOLS, transport=transport)
    return planner, supervisor


def _run(git_repo, scripts, state, workspace, planner, supervisor, **kw):
    return run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        **kw,
    )


def test_until_merge_finishes_the_merge_of_a_signed_off_item(
    git_repo: Path, tmp_path: Path, scripts, state: Path, forge,
):
    """THE CALL. The merger is only worth anything if the loop ticks it: an item in review
    on one tick and gone on the next is merged, and the receipt lands on the item."""
    gh = forge(_Forge(draft=True))
    items = {"SA-417": _done_item("SA-417", status="review")}
    calls: list = []
    workspace = tmp_path / "ws"
    planner, supervisor = _server(workspace, items=items, calls=calls)

    result = _run(git_repo, scripts, state, workspace, planner, supervisor, merge=True)

    assert result.reason == "idle", result.detail
    assert "pr merge" in [" ".join(c[1:3]) for c in gh.calls]
    assert result.wave.merged["SA-417"].ok
    receipts = [a for t, a in calls if t == "update_item" and a.get("id") == "SA-417"]
    assert receipts and receipts[0]["evidence"][0]["commit"] == MERGE_OID


def test_until_without_merge_never_calls_gh(
    git_repo: Path, tmp_path: Path, scripts, state: Path, forge,
):
    """DEFAULT OFF. Same wave, same signed-off item, no flag: the forge is never asked and
    nothing is written. Sabotage: default `merge=True` in `run` — this fails."""
    gh = forge(_Forge(draft=True))
    items = {"SA-417": _done_item("SA-417", status="review")}
    calls: list = []
    workspace = tmp_path / "ws"
    planner, supervisor = _server(workspace, items=items, calls=calls)

    result = _run(git_repo, scripts, state, workspace, planner, supervisor)

    assert result.reason == "idle", result.detail
    assert gh.calls == [], "asked gh without --merge"
    assert result.wave.merged == {}
    assert not [a for t, a in calls if t == "update_item"]


# ---- the criterion: a merge lifts the GRPH-798 hold on the next tick ---------------------------

def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


def _clone_with_remote(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A bare `origin`, a clone the wave runs in, and a second clone that plays the forge."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    _git(seed, "config", "user.email", "t@t.t")
    _git(seed, "config", "user.name", "t")
    (seed / "README.md").write_text("x\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "first")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-q", "origin", "main")
    repo = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    return origin, repo, seed


def test_a_merge_lifts_the_dependency_hold_on_the_next_tick(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """SA-420 depends on SA-417, which is done with its commit only on `gb/dep`. The wave
    HOLDS SA-420 (GRPH-798). Under `--merge` the hold names SA-417 as the merge to finish;
    the forge squashes it onto `main`; the loop re-fetches the base and offers SA-420 on the
    next tick — without a restart, and without anybody clicking anything.

    The squash is real: the forge stand-in commits to `origin/main` from a second clone at
    the moment `gh pr merge` is called, so the merge commit only reaches this clone through
    the re-fetch. Sabotage: drop `refresh_ref` from `Merger.tick` and SA-420 stays held."""
    origin, repo, forge_clone = _clone_with_remote(tmp_path)
    # The dependency's work, on a branch the base does not have.
    _git(repo, "checkout", "-q", "-b", "gb/dep")
    (repo / "dep.txt").write_text("work\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "SA-417: the dependency")
    dep_commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "gb/dep")
    _git(repo, "checkout", "-q", "main")

    landed: dict[str, str] = {}

    class _RealForge(_Forge):
        def __call__(self, argv, **kw):
            if " ".join(argv[1:3]) == "pr merge" and not landed:
                # The squash, on the remote, from somewhere this clone is not.
                _git(forge_clone, "checkout", "-q", "main")
                (forge_clone / "dep.txt").write_text("work\n")
                _git(forge_clone, "add", "-A")
                _git(forge_clone, "commit", "-qm", "SA-417: the dependency (#9)")
                landed["oid"] = _git(forge_clone, "rev-parse", "HEAD")
                _git(forge_clone, "push", "-q", "origin", "main")
                self.pr["state"] = "MERGED"
                self.pr["mergeCommit"] = {"oid": landed["oid"]}
                self.calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, "", "")
            return super().__call__(argv, **kw)

    gh = _RealForge(draft=True, head=dep_commit)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(gh))
    # The reap ALSO fetches the base (GRPH-786's staleness check), and with a child exiting
    # between ticks that fetch was bringing the merge commit in — so the first version of
    # this walk passed with the merger's own re-fetch deleted. Neutralised here, so the only
    # fetch left is the one this criterion is about. The reap passes `client` (GRPH-2610);
    # a two-argument stub raises TypeError before it can neutralise the fetch.
    monkeypatch.setattr(sup, "_note_staleness", lambda wave, tree, client=None: None)

    items = {
        "SA-417": _done_item("SA-417", reviewed=dep_commit, green=dep_commit, branch="gb/dep"),
        "SA-420": {"id": "SA-420", "status": "next", "branch": "", "pr": None, "evidence": []},
    }
    delegations: list = []
    calls: list = []
    workspace = tmp_path / "ws"
    planner, supervisor = _server(
        workspace, items=items, review_first=False, calls=calls, delegations=delegations,
        related={"SA-420": ["SA-417"]}, clusters=[["SA-420"]],
    )
    result = run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=sup.Limits(max_workers=1, max_children=3), merge=True,
    )

    assert landed, "the forge was never asked to merge SA-417"
    assert result.wave.merged["SA-417"].ok
    assert result.wave.merged["SA-417"].commit == landed["oid"]
    assert [d["id"] for d in delegations] == ["SA-420"], (
        f"SA-420 was never offered after the merge; reason={result.reason} {result.detail}")
    # And the receipt is what made it visible: the merge commit is on SA-417 now.
    assert any(e.get("commit") == landed["oid"] for e in items["SA-417"]["evidence"])
    assert _git(repo, "merge-base", "--is-ancestor", landed["oid"], "origin/main") == ""


def test_up_merge_finishes_the_merge_after_the_reap(
    git_repo: Path, tmp_path: Path, scripts, state: Path, forge, monkeypatch,
):
    """`up` runs one wave and ends when its children do. The item this wave's child built
    is signed off by somebody else while — or just after — the child exits, and the merge
    still has to happen inside this run rather than be left to the next one.

    The in-loop tick is SUPPRESSED here — `_wait_out` runs as itself minus the merger — so
    the post-reap tick is the only one that can do this, and a fast child living through
    one loop tick cannot make the test pass for the wrong reason. The in-loop tick is
    pinned separately by `test_up_ticks_the_merger_while_waiting`. Sabotage: guard the
    post-reap tick with `if False` — this fails."""
    from tests.test_supervisor import _seats

    real_wait = sup._wait_out
    monkeypatch.setattr(sup, "_wait_out", lambda *a, merger=None, **k: real_wait(*a, **k))
    gh = forge(_Forge(draft=True))
    items = {"SA-417": _done_item("SA-417")}
    calls: list = []
    workspace = tmp_path / "ws"
    _planner, _supervisor = _server(workspace, items=items, review_first=False, calls=calls)
    client = Graphban("http://gb.invalid", KEY, transport=_planner.transport,
                      allowed=ALLOWED_TOOLS | {"search_items", "get_item_details",
                                               "related_work", "update_item"})
    merger = Merger(git_repo, client, enabled=True)
    # GRPH-880: candidacy is discovered from the attestation, not from note_review.
    # The item is already done with the attestation, so _discover_candidates will find it.

    wave = sup.up(git_repo, _seats(1), _factory(scripts, "works_then_exits"), client,
                  state=state, workspace=workspace, merger=merger)

    assert wave.ok, wave.failures
    assert wave.merged["SA-417"].ok
    assert "pr merge" in [" ".join(c[1:3]) for c in gh.calls]
    assert [a for t, a in calls if t == "update_item" and a.get("id") == "SA-417"]


def test_up_ticks_the_merger_while_waiting():
    """THE CALL, pinned at source the way this repo pins `allowed=SPAWN_READS`: a merger
    handed to `up` and ticked only after the reap would merge nothing for the whole life of
    a long wave, and a timing-dependent test cannot tell that from a fast child."""
    import inspect

    src = inspect.getsource(sup._wait_out)
    assert "merger.tick(wave)" in src
    body = src.split("while any(child.running for child in children):", 1)[1]
    assert "merger.tick(wave)" in body.split("sleep(poll)", 1)[0], "ticked outside the loop"


# ---- the flags -------------------------------------------------------------------------------------

def test_the_flag_is_off_by_default_on_both_commands():
    """Sabotage: `default=True` on either parser — this fails."""
    from gbfleet.cli import build_parser

    parser = build_parser()
    until = parser.parse_args(["until", "--server", "http://gb.invalid", "--adapter", "claude"])
    up = parser.parse_args(["up", "--server", "http://gb.invalid", "--seats-file", "s",
                            "--adapter", "claude"])
    assert until.merge is False and up.merge is False
    assert parser.parse_args(["until", "--server", "x", "--adapter", "claude", "--merge"]).merge
    assert parser.parse_args(["up", "--server", "x", "--seats-file", "s", "--adapter", "claude",
                              "--merge"]).merge


def test_main_until_passes_the_flag_through(monkeypatch, git_repo: Path):
    """THE CALL: parse_args is not the call. A flag that parsed and was never passed to
    `run` would be the feature's own sabotage case."""
    from gbfleet import cli
    from gbfleet.until import Report

    seen: dict = {}

    class FakeGB:
        def __init__(self, base_url, api_key, allowed=None, **_kw):
            self.allowed = allowed if allowed is not None else ALLOWED_TOOLS

        def close(self):
            pass

    def fake_run(repo, factory, planner, supervisor, **kw):
        seen["merge"] = kw.get("merge")
        seen["planner"] = planner.allowed
        return Report(ok=True, reason="idle", exit=0)

    monkeypatch.setenv("GBFLEET_API_KEY", KEY)
    monkeypatch.setattr(cli, "Graphban", FakeGB)
    monkeypatch.setattr(cli, "run_until", fake_run)
    monkeypatch.setattr(cli, "make_adapter_factory", lambda *a, **k: object())

    base = ["until", "--repo", str(git_repo), "--server", "http://gb.invalid",
            "--adapter", "gbagent"]
    cli.main(base)
    assert seen["merge"] is False
    cli.main(base + ["--merge"])
    assert seen["merge"] is True
    # The planner holds what the merger needs; the supervisor set is untouched.
    assert {"related_work", "update_item", "get_item_details"} <= seen["planner"]
    assert ALLOWED_TOOLS == frozenset({"fleet_status", "propose_allocation"})


def test_main_up_builds_a_merger_only_under_the_flag(monkeypatch, git_repo: Path, tmp_path):
    from gbfleet import cli
    from gbfleet.cli import MERGE_TOOLS, SPAWN_READS

    seen: dict = {}

    class FakeGB:
        def __init__(self, base_url, api_key, allowed=None, **_kw):
            self.allowed = allowed

        def close(self):
            pass

    def fake_up(repo, seats, factory, client, **kw):
        seen["merger"] = kw.get("merger")
        seen["allowed"] = client.allowed
        return Wave(reason="idle")

    seats = tmp_path / "seats.txt"
    seats.write_text("WORKER-AAAAAA\n")
    monkeypatch.setenv("GBFLEET_API_KEY", KEY)
    monkeypatch.setattr(cli, "Graphban", FakeGB)
    monkeypatch.setattr(cli, "up", fake_up)
    monkeypatch.setattr(cli, "make_adapter_factory", lambda *a, **k: object())

    base = ["up", "--repo", str(git_repo), "--server", "http://gb.invalid",
            "--seats-file", str(seats), "--adapter", "gbagent"]
    cli.main(base)
    assert seen["merger"] is None and seen["allowed"] == SPAWN_READS
    cli.main(base + ["--merge"])
    assert isinstance(seen["merger"], Merger) and seen["merger"].enabled
    assert seen["allowed"] == SPAWN_READS | MERGE_TOOLS
    assert "update_item" not in ALLOWED_TOOLS


def test_the_report_names_each_outcome(capsys):
    from gbfleet.cli import report
    from gbfleet.propose import Merged

    wave = Wave()
    wave.merged = {
        "SA-1": Merged(item="SA-1", ok=True, commit=MERGE_OID, url="https://x/pull/1"),
        "SA-2": Merged(item="SA-2", pending=True, reason="auto-merge enabled"),
        "SA-3": Merged(item="SA-3", skipped=True, reason="branch protection blocks it"),
        "SA-4": Merged(item="SA-4", reason="PR head moved", checked=("open", "same-repo")),
    }
    report(wave)
    out = capsys.readouterr().out
    assert f"MERGED SA-1: {MERGE_OID[:12]} https://x/pull/1" in out
    assert "MERGE PENDING SA-2: auto-merge enabled" in out
    assert "MERGE SKIPPED SA-3: branch protection" in out
    assert "MERGE HELD SA-4: PR head moved (checked: open, same-repo)" in out


# ---- the release ref, read from the ledger each tick (GRPH-P57 D1, D6) ------------------------

_MAIN = {"ref": "main", "source": "project"}


def _scanned(item: dict, commit: str, passed: bool, detail: str = "") -> dict:
    item["evidence"].append({"kind": "attestation", "adapter": "github-actions", "commit": commit,
                             "detail": "", "predicates": [{"name": "scans_clean", "passed": passed,
                                                           "detail": detail}]})
    return item


def test_the_merger_passes_the_release_ref_and_the_scans_from_the_ledger(forge):
    """`merge` derives nothing: the ref comes from `fleet_status`, the verdicts from the
    item. A set ref and a passing scan on the head merges; the line names the ref."""
    forge(_Forge(draft=False))
    ledger = _Ledger({"SA-417": _scanned(_done_item("SA-417"), REVIEWED, True)}, release=_MAIN)
    wave = Wave()

    assert Merger(REPO, ledger, enabled=True).tick(wave) is True
    got = wave.merged["SA-417"]
    assert got.ok and got.release == "release ref main (project setting)"
    assert "fleet_status" in [t for t, _ in ledger.calls]


def test_the_merger_holds_a_release_merge_without_a_scan_and_asks_again(forge):
    """No PR comment, no wave failure: the next tick asks again, and a rerun's pass lands."""
    gh = forge(_Forge(draft=False))
    item = _done_item("SA-417")
    ledger = _Ledger({"SA-417": item}, release=_MAIN)
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()
    clock = iter([0.0, MERGE_RECHECK_S + 1])

    assert merger.tick(wave, now=lambda: next(clock)) is False
    held = wave.merged["SA-417"]
    assert not held.final and "CI has not attested scans_clean" in held.reason
    assert wave.failures == [] and "pr merge" not in gh.verbs()
    assert "SA-417" in merger.watching

    _scanned(item, REVIEWED, False, "never-run pip-audit backend/")
    _scanned(item, REVIEWED, True)
    assert merger.tick(wave, now=lambda: next(clock)) is True
    assert wave.merged["SA-417"].ok


def test_an_unset_ref_on_the_ledger_merges_without_scans(forge):
    """AC 12 through the merger: a box with no setting does not start refusing."""
    forge(_Forge(draft=False))
    ledger = _Ledger({"SA-417": _done_item("SA-417")})
    wave = Wave()

    assert Merger(REPO, ledger, enabled=True).tick(wave) is True
    assert wave.merged["SA-417"].release == "release ref unset, scans_clean not required"


def test_an_unreadable_release_ref_is_not_an_unset_one(forge):
    """Could not read the rule is not "the rule is off": nothing is merged and the item is
    asked again once the ledger answers."""
    gh = forge(_Forge(draft=False))
    ledger = _Ledger({"SA-417": _done_item("SA-417")},
                     release=ServerUnreachable("connection refused"))
    merger = Merger(REPO, ledger, enabled=True)
    wave = Wave()

    assert merger.tick(wave) is False
    assert gh.calls == [] and wave.merged == {}
    assert "SA-417" in merger.watching and not merger.disabled_because

    ledger.release = _MAIN
    _scanned(ledger.items["SA-417"], REVIEWED, True)
    assert merger.tick(wave) is True and wave.merged["SA-417"].ok


def test_every_merge_line_names_the_release_ref(capsys):
    from gbfleet.cli import report
    from gbfleet.propose import Merged

    on, off = "release ref main (project setting)", "release ref unset, scans_clean not required"
    wave = Wave()
    wave.merged = {
        "SA-1": Merged(item="SA-1", ok=True, commit=MERGE_OID, url="https://x/pull/1", release=on),
        "SA-2": Merged(item="SA-2", pending=True, reason="auto-merge enabled", release=off),
        "SA-3": Merged(item="SA-3", skipped=True, reason="branch protection blocks it", release=on),
        "SA-4": Merged(item="SA-4", reason="CI has not attested scans_clean on abc",
                       checked=("open",), release=on),
    }
    report(wave)
    out = capsys.readouterr().out
    assert f"MERGED SA-1: {MERGE_OID[:12]} https://x/pull/1 [{on}]" in out
    assert f"MERGE PENDING SA-2: auto-merge enabled [{off}]" in out
    assert f"MERGE SKIPPED SA-3: branch protection blocks it [{on}]" in out
    assert f"MERGE HELD SA-4: CI has not attested scans_clean on abc (checked: open) [{on}]" in out


# ---- GRPH-1408: the PR's files must sit inside what the sign-off vouches for ----------------

A_FILES = ["backend/app/services/collision.py", "backend/tests/test_collision.py"]
B_FILES = ["scripts/graphban_release.py", "web/src/features/settings/UpdatesPanel.tsx"]


def _merge_files(gh, files, *, covering=()):
    gh(_Forge(draft=False, files=files))
    return propose_mod.merge(REPO, "GRPH-A", "gb/w-1", reviewed=REVIEWED, green={REVIEWED},
                             paths=A_FILES, covering=covering)


def test_a_pr_carrying_another_items_files_is_refused_naming_them(gh):
    """Item A signed off; B's commit rides the same branch, unsigned.

    Sabotage: drop `_outside_files` from `_merge` and this merges."""
    got = _merge_files(gh, A_FILES + B_FILES)

    assert not got.ok and not got.commit
    assert "scripts/graphban_release.py" in got.reason
    assert "UpdatesPanel.tsx" in got.reason


def test_the_same_pr_merges_when_the_other_item_is_signed_off_at_that_head(gh):
    got = _merge_files(gh, A_FILES + B_FILES, covering=B_FILES)

    assert got.ok and got.commit == MERGE_OID, got.reason


def test_a_pr_inside_the_items_touchpoints_merges(gh):
    assert _merge_files(gh, A_FILES).ok


# ---- GRPH-1412: a signed-off commit that was never pushed ------------------------------------

def _remote_branch(tmp_path: Path, *, child: bool) -> tuple[Path, str, str]:
    """`(repo, head, reviewed)`. Remote `gb/w-1` is at `head`. `reviewed` is only local:
    a child of `head` when `child`, otherwise a side commit that does not descend from it."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    (repo / "README.md").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "first")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "-u", "origin", "main")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    (repo / "item.py").write_text("head\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "PR head")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "-u", "origin", "gb/w-1")
    if child:
        (repo / "item.py").write_text("reviewed\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "reviewed, local only")
        reviewed = _git(repo, "rev-parse", "HEAD")
    else:
        _git(repo, "checkout", "-q", "main")
        (repo / "item.py").write_text("side\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "reviewed, not a descendant")
        reviewed = _git(repo, "rev-parse", "HEAD")
    return repo, head, reviewed


def test_an_unpushed_descendant_is_pushed_and_merged_once_ci_attests(forge, tmp_path):
    """GRPH-1412. PR head H is on the remote; reviewed R is a child of H and only in this
    clone. The merge pass pushes R, and because CI has attested R it merges.

    Sabotage: skip the push in `_push_unpushed_descendant` (return ``"skip", None`` before
    it runs). This fails — the head is still H, so the pass refuses instead of merging,
    and the remote stays at H.
    """
    repo, head, reviewed = _remote_branch(tmp_path, child=True)
    fake = forge(_Forge(draft=False, head=head, files=["item.py"]))

    got = propose_mod.merge(repo, "GRPH-1412", "gb/w-1", reviewed=reviewed,
                            green={reviewed}, paths=["item.py"])

    assert got.ok and got.commit == MERGE_OID, got.reason
    assert "pushed-reviewed" in got.checked
    assert "ci=suite_green" in got.checked
    assert _git(repo, "rev-parse", "origin/gb/w-1") == reviewed
    assert "pr merge" in fake.verbs()


def test_an_unpushed_descendant_is_pushed_when_no_sibling_is_at_it(forge, tmp_path):
    """The reported hold named every other PR and stopped. None of them was at the
    reviewed commit; the commit was in this clone, one ahead of the PR head."""
    repo, head, reviewed = _remote_branch(tmp_path, child=True)
    selected = "https://github.com/o/r/pull/9"
    other = "https://github.com/o/r/pull/8"
    forge(_Forges({selected: head, other: "c" * 40}))

    got = propose_mod.merge(repo, "GRPH-1412", selected, reviewed=reviewed,
                            green={reviewed}, paths=["item.py"], siblings=(selected, other))

    assert got.ok and got.commit == MERGE_OID, got.reason
    assert "pushed-reviewed" in got.checked
    assert _git(repo, "rev-parse", "origin/gb/w-1") == reviewed


def test_a_reviewed_commit_that_is_not_a_descendant_is_refused_naming_both(forge, tmp_path):
    """R is in this clone and missing from the PR head, and H is not its ancestor.
    Refused, naming both commits. Nothing is pushed."""
    repo, head, reviewed = _remote_branch(tmp_path, child=False)
    fake = forge(_Forge(draft=False, head=head, files=["item.py"]))

    got = propose_mod.merge(repo, "GRPH-1412", "gb/w-1", reviewed=reviewed,
                            green={reviewed}, paths=["item.py"])

    assert not got.ok and not got.skipped and got.rereview, got.reason
    assert head[:12] in got.reason and reviewed[:12] in got.reason
    assert "not a descendant" in got.reason
    assert _git(repo, "rev-parse", "origin/gb/w-1") == head
    assert "pr merge" not in fake.verbs()


def test_an_unpushed_descendant_waits_for_ci_after_the_push(forge, tmp_path):
    """The push is not the merge. Until CI attests R the pass stops, and it does not
    bounce a commit it just published."""
    repo, head, reviewed = _remote_branch(tmp_path, child=True)
    fake = forge(_Forge(draft=False, head=head, files=["item.py"]))

    got = propose_mod.merge(repo, "GRPH-1412", "gb/w-1", reviewed=reviewed,
                            green=set(), paths=["item.py"])

    assert not got.ok and not got.rereview and not got.skipped, got.reason
    assert "suite_green" in got.reason and reviewed[:12] in got.reason
    assert "pushed-reviewed" in got.checked
    assert _git(repo, "rev-parse", "origin/gb/w-1") == reviewed
    assert "pr merge" not in fake.verbs()


# ---- a PR merged at an unreviewed head is asked once (GRPH-2511) ------------------------------

UNREVIEWED_HEAD = "b" * 40


def _merged_uncovered(forge, monkeypatch):
    """A done item signed off at REVIEWED whose PR is MERGED at another head. The item has no
    touchpoints, so `paths_unchanged` cannot prove the head is covered: it is not."""
    gh = forge(_Forge(state="MERGED", draft=False, head=UNREVIEWED_HEAD))
    ledger = _Ledger({"SA-417": _done_item("SA-417")})
    ledger.items["SA-417"]["pr"] = "https://github.com/o/r/pull/9"
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(sup.observe, "emit", lambda name, **kw: events.append((name, kw)))
    return gh, ledger, events


def test_a_pr_merged_at_an_unreviewed_head_is_asked_once(forge, monkeypatch):
    """GRPH-2511. The first tick asks GitHub, records ONE note naming the PR, the merged head
    and the reviewed commit. A second tick and a fresh Merger over the same rows make no `gh`
    call and emit no `merge` event.

    Sabotage: skip `_record_uncovered` and the fresh Merger asks `gh pr view` again."""
    gh, ledger, events = _merged_uncovered(forge, monkeypatch)
    merger = Merger(REPO, ledger, enabled=True, agent_id="GRPH-PLANNER")
    wave = Wave()

    merger.tick(wave, now=lambda: 1000.0)
    got = wave.merged["SA-417"]
    assert got.skipped and not got.ok and got.uncovered
    assert gh.verbs() == ["pr view"]
    notes = ledger.wrote("update_item")
    assert len(notes) == 1
    row = notes[0]["evidence"][0]
    assert row["kind"] == "note"
    assert row["detail"].startswith(propose_mod.UNCOVERED_MERGE_PREFIX)
    assert "/pull/9" in row["detail"]
    assert UNREVIEWED_HEAD[:12] in row["detail"] and REVIEWED[:12] in row["detail"]
    assert ledger.wrote("bounce") == [], "the item's status is not changed"
    assert [n for n, _ in events].count("merge") == 1

    # Same process, a later tick past the recheck interval.
    n_gh, n_events = len(gh.calls), len(events)
    merger.tick(wave, now=lambda: 1000.0 + 10 * MERGE_RECHECK_S)
    assert len(gh.calls) == n_gh
    assert [n for n, _ in events[n_events:]].count("merge") == 0

    # A restarted process: a fresh Merger over the same rows.
    fresh = Merger(REPO, ledger, enabled=True, agent_id="GRPH-PLANNER")
    later = Wave()
    fresh.tick(later, now=lambda: 5000.0)
    fresh.tick(later, now=lambda: 5000.0 + 10 * MERGE_RECHECK_S)
    assert len(gh.calls) == n_gh, "a restarted Merger asked GitHub again"
    assert [n for n, _ in events[n_events:]].count("merge") == 0
    assert len(ledger.wrote("update_item")) == 1, "the skip was recorded twice"
    assert ledger.wrote("get_item_details") and all(
        kw["id"] == "SA-417" for kw in ledger.wrote("get_item_details"))
    assert len(ledger.wrote("get_item_details")) == 1, "the recorded skip was re-read per tick"


def test_the_recorded_uncovered_skip_is_not_a_merge_receipt(forge, monkeypatch):
    """GRPH-2511. The note says the merge is NOT covered: `merge_receipt` stays empty, so
    neither the dependency check nor GRPH-1719's recorded-merge path reads it as a merge."""
    _gh, ledger, _events = _merged_uncovered(forge, monkeypatch)
    Merger(REPO, ledger, enabled=True).tick(Wave(), now=lambda: 1000.0)

    row = ledger.items["SA-417"]
    assert propose_mod.uncovered_merge(row)
    assert propose_mod.merge_receipt(row) == ""
    assert not sup._merge_recorded(row)
    assert all(e["kind"] != "url" for e in row["evidence"])
    assert row["status"] == "done"


def test_the_wave_report_still_names_the_recorded_uncovered_skip(forge, monkeypatch, capsys):
    """GRPH-2511. A restarted Merger reads the skip from the row and the wave report lists
    it as skipped with the reason — the way GRPH-1755 reports a recorded merge."""
    from gbfleet.cli import report

    gh, ledger, _events = _merged_uncovered(forge, monkeypatch)
    Merger(REPO, ledger, enabled=True).tick(Wave(), now=lambda: 1000.0)
    n_gh = len(gh.calls)

    wave = Wave()
    Merger(REPO, ledger, enabled=True).tick(wave, now=lambda: 5000.0)
    assert len(gh.calls) == n_gh
    got = wave.merged["SA-417"]
    assert got.skipped and not got.ok and not got.commit
    report(wave)
    out = capsys.readouterr().out
    assert "MERGE SKIPPED SA-417:" in out
    assert f"PR merged at head {UNREVIEWED_HEAD[:12]}" in out
    assert f"reviewed commit {REVIEWED[:12]}" in out

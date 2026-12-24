"""GRPH-2254. `until` does not delegate an item whose touchpoints belong to another repo.

The GBC-L1 drain ran in graphban-control and delegated GBC-402, a graphban-site item whose
four touchpoints sat under `src/` and `tests/` — neither exists in graphban-control. The
child found nothing to edit and burned a branch. A line is project-wide, and a project can
span repos, so scope says nothing about which repo an item belongs to.

Sabotage: in `_delegate_next`, drop the `_outside_repo` check (or make `_outside_repo`
return []). `test_the_gbc_402_shape_is_not_delegated` fails: the item is delegated.
"""
from __future__ import annotations

import copy
import io
import subprocess
from pathlib import Path

import pytest

from gbfleet import until
from gbfleet import until_delegate
from gbfleet.service import _stall_phrase
from gbfleet.supervisor import Limits
from gbfleet.until import _delegate_next, plan
from tests.test_until import KEY, _capture_emit, _clients, _factory, _repo_with_remote


GBC_402 = [
    "src/pages/docs/index.astro",
    "src/pages/docs/[slug].astro",
    "tests/docs-build.test.ts",
    "tests/fixtures/content/docs/example/index.md",
]


def _repo(tmp_path: Path) -> Path:
    """A graphban-control-shaped repo: no `src/`, no `tests/`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    g = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@example.com")
    g("config", "user.name", "t")
    (repo / "backend" / "app" / "routers").mkdir(parents=True)
    (repo / "backend" / "app" / "routers" / "items.py").write_text("x = 1\n")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    (repo / "README.md").write_text("hi\n")
    g("add", "-A")
    g("commit", "-q", "-m", "init")
    return repo


class _Planner:
    def __init__(self, clusters, details):
        self.clusters = clusters
        self.details = details
        self.delegated: list[str] = []
        self.writes: list[tuple[str, dict]] = []

    def call(self, tool, **kw):
        if tool == "collision_clusters":
            return {"clusters": self.clusters}
        if tool == "get_item_details":
            return copy.deepcopy(self.details[kw["id"]])
        if tool == "search_items":
            return {"items": [], "total": 0}
        if tool == "related_work":
            return {"results": []}
        if tool == "delegate":
            self.delegated.append(kw["id"])
            return {"enrolment_code": "WORKER-X", "bound_only": True}
        if tool in ("update_item", "release_item", "claim_next", "bounce"):
            self.writes.append((tool, kw))
            return {}
        raise AssertionError(tool)


def _item(item_id: str, touchpoints: list[str], status: str = "next") -> dict:
    return {"id": item_id, "status": status, "blocker": "", "touchpoints": list(touchpoints),
            "brief": {"lane": {"value": "backend"}, "tier": {"value": "cheap"},
                      "blocked_by": []}}


@pytest.fixture
def events(monkeypatch):
    got: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: got.append((ev, kw)))
    monkeypatch.setattr(until_delegate, "_outside", {})
    monkeypatch.setattr(until_delegate, "_no_file", {})
    return got


def _next(planner, repo, delegated=None):
    return _delegate_next(planner, "GRPH-A1", "w", delegated if delegated is not None else set(),
                          None, repo=repo, base="main")


def _outside_events(events):
    return [kw for ev, kw in events if ev == "outside_repo"]


def test_the_gbc_402_shape_is_not_delegated(tmp_path, events):
    repo = _repo(tmp_path)
    details = {"GBC-402": _item("GBC-402", GBC_402)}
    before = copy.deepcopy(details)
    planner = _Planner([{"items": ["GBC-402"]}], details)
    delegated: set[str] = set()

    seed, code, _ = _next(planner, repo, delegated)

    assert seed is None and code is None
    assert planner.delegated == []
    outside = _outside_events(events)
    assert len(outside) == 1
    assert outside[0]["item"] == "GBC-402"
    for path in GBC_402:
        assert path in outside[0]["detail"]
    # Left as it is: no write of any kind, not marked delegated, row unchanged.
    assert planner.writes == []
    assert "GBC-402" not in delegated
    assert details == before


def test_the_skip_is_reported_once_per_change(tmp_path, events):
    repo = _repo(tmp_path)
    planner = _Planner([{"items": ["GBC-402"]}], {"GBC-402": _item("GBC-402", GBC_402)})
    _next(planner, repo)
    _next(planner, repo)
    _next(planner, repo)
    assert len(_outside_events(events)) == 1
    # The missing paths change: that is new information, said at once.
    planner.details["GBC-402"]["touchpoints"] = GBC_402[:2]
    _next(planner, repo)
    assert len(_outside_events(events)) == 2


def test_the_next_ready_member_is_delegated_instead(tmp_path, events):
    repo = _repo(tmp_path)
    planner = _Planner(
        [{"items": ["GBC-402", "GBC-403"]}],
        {"GBC-402": _item("GBC-402", GBC_402),
         "GBC-403": _item("GBC-403", ["backend/app/routers/items.py"])},
    )
    seed, code, _ = _next(planner, repo)
    assert seed == "GBC-403" and code == "WORKER-X"
    assert planner.delegated == ["GBC-403"]
    assert [kw["item"] for kw in _outside_events(events)] == ["GBC-402"]


def test_an_item_with_no_touchpoints_is_delegated_as_before(tmp_path, events):
    repo = _repo(tmp_path)
    planner = _Planner([{"items": ["A"]}], {"A": _item("A", [])})
    seed, _code, _ = _next(planner, repo)
    assert seed == "A"
    assert _outside_events(events) == []


@pytest.mark.parametrize("touchpoints", [
    # One present path among missing ones.
    ["src/pages/docs/index.astro", "backend/app/routers/items.py"],
    # A new file in a directory that exists.
    ["backend/app/routers/new_router.py"],
    # A glob that matches.
    ["backend/app/routers/*"],
    # A glob over an existing directory with no match yet.
    ["backend/app/routers/*.ts"],
    # A dot-directory, which a naive "./" strip would mangle.
    [".github/workflows/ci.yml"],
    # A new top-level file: its parent is the root.
    ["CHANGELOG.md"],
])
def test_an_item_with_something_present_is_delegated_as_before(tmp_path, events, touchpoints):
    repo = _repo(tmp_path)
    planner = _Planner([{"items": ["A"]}], {"A": _item("A", touchpoints)})
    seed, _code, _ = _next(planner, repo)
    assert seed == "A"
    assert _outside_events(events) == []


def test_without_a_base_nothing_is_skipped(tmp_path, events):
    """No base: the tree cannot be read, and "cannot tell" does not stop a drain."""
    repo = _repo(tmp_path)
    planner = _Planner([{"items": ["GBC-402"]}], {"GBC-402": _item("GBC-402", GBC_402)})
    seed, _code, _ = _delegate_next(planner, "GRPH-A1", "w", set(), None, repo=repo, base="")
    assert seed == "GBC-402"
    assert _outside_events(events) == []


def _with_web(repo: Path) -> Path:
    """Commit a `web/` directory into `repo`. The file is not the missing touchpoint."""
    g = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
    (repo / "web").mkdir()
    (repo / "web" / "index.html").write_text("<p>hi</p>\n")
    g("add", "-A")
    g("commit", "-qm", "web")
    return repo


_MISSING = "web/src/features/project/ProjectView.tsx"


def test_a_missing_path_under_a_directory_this_repo_has_is_not_another_repo(tmp_path, events):
    """GRPH-2701. `web/` is in the tree. `web/src/features/project/ProjectView.tsx` is not.

    The drain does not call that another repo, does not delegate it, and says the path
    names no file here. Sabotage: treat every absent path as outside_repo again — drop
    the top-level split in `_classify_touchpoints`, so `'no_file'` is never returned.
    This test fails: the item is `outside_repo` and nothing says the path names no file.
    """
    repo = _with_web(_repo(tmp_path))
    planner = _Planner(
        [{"items": ["GRPH-2692"]}],
        {"GRPH-2692": _item("GRPH-2692", [_MISSING], status="backlog")},
    )
    flags: dict = {}
    seed, code, _ = _delegate_next(
        planner, "GRPH-A1", "w", set(), None, repo=repo, base="main", bound_out=flags)

    assert seed is None and code is None
    assert planner.delegated == []
    assert _outside_events(events) == []
    said = [kw for ev, kw in events if ev == "touchpoints_missing"]
    assert len(said) == 1
    assert said[0]["item"] == "GRPH-2692"
    assert "touchpoints name no file in this repo" in said[0]["detail"]
    assert _MISSING in said[0]["detail"]
    assert "another repo" not in said[0]["detail"]
    assert flags.get("outside_repo", []) == []
    assert flags["touchpoints_missing"] == [{"item": "GRPH-2692", "paths": [_MISSING]}]
    got = plan(planner, None, 4, repo=repo, base="main")
    assert got["outside_repo"] == []
    assert got["touchpoints_missing"] == [{"item": "GRPH-2692", "paths": [_MISSING]}]


def test_a_foreign_top_level_stays_another_repo_when_this_repo_has_directories(tmp_path, events):
    """`web/` exists. Every touchpoint still sits under `src/` or `tests/`, which do not.

    Left for the other repo's drain, as before. Sabotage: treat any directory of this
    repo as owning every absent path. This item stops being outside_repo.
    """
    repo = _with_web(_repo(tmp_path))
    planner = _Planner([{"items": ["GBC-402"]}], {"GBC-402": _item("GBC-402", GBC_402)})
    seed, code, _ = _next(planner, repo)
    assert seed is None and code is None
    assert planner.delegated == []
    outside = _outside_events(events)
    assert len(outside) == 1
    assert "another repo" in outside[0]["detail"]
    for path in GBC_402:
        assert path in outside[0]["detail"]
    assert [ev for ev, _ in events if ev == "touchpoints_missing"] == []


def test_one_path_under_a_directory_here_is_not_saved_by_a_foreign_path(tmp_path, events):
    """Not every touchpoint sits under a top-level directory this repo lacks, so the item
    is not another repo. Both absent paths are named."""
    repo = _with_web(_repo(tmp_path))
    paths = [_MISSING, "src/pages/index.astro"]
    planner = _Planner([{"items": ["GRPH-2692"]}],
                       {"GRPH-2692": _item("GRPH-2692", paths)})
    seed, _, _ = _next(planner, repo)
    assert seed is None
    assert _outside_events(events) == []
    said = [kw for ev, kw in events if ev == "touchpoints_missing"]
    assert len(said) == 1
    for path in paths:
        assert path in said[0]["detail"]


def test_a_prd_drain_names_the_missing_path_on_the_notice_and_the_summary(
    tmp_path, scripts, state, monkeypatch,
):
    """GRPH-2701. `web/` is in origin/main. The touchpoint under it names no file.

    The pass exits stuck. The drain notice and the pass summary both say the path
    names no file in this repo. Nothing is delegated, and nothing calls it another repo.

    Sabotage: stop copying `flags["touchpoints_missing"]` onto the wave, or stop passing
    `wave.touchpoints_missing` into `unfinished` and `classify`. The observe event can
    still fire. This test fails: the notice and the summary go back to
    `not ready: status backlog`.
    """
    repo = _with_web(_repo_with_remote(tmp_path))
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=repo, check=True)
    workspace = tmp_path / "ws"
    monkeypatch.setattr(until_delegate, "_outside", {})
    monkeypatch.setattr(until_delegate, "_no_file", {})
    events = _capture_emit(monkeypatch)
    phrase = "touchpoints name no file in this repo"
    row = {
        "id": "GRPH-2692", "status": "backlog", "blocker": "", "tags": [],
        "prd_id": "GRPH-P127", "touchpoints": [_MISSING],
        "description": "The project view.\n\n## Acceptance\n- it renders\n",
    }
    details = {
        **row,
        "brief": {"lane": {"value": "frontend"}, "tier": {"value": "cheap"},
                  "blocked_by": [], "text": "project view"},
    }
    delegations: list[dict] = []
    notices: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-2692"]], sticky_clusters=True,
        item_details={"GRPH-2692": details}, item_rows=[dict(row)],
        delegations=delegations,
    )
    real_call = planner.call

    def call(tool, /, **kw):
        # The scope probe asks for a PRD that cannot exist. The shared mock answers
        # with this fixture's cluster either way, which the probe reads as "the server
        # ignores prd_id".
        if tool == "collision_clusters" and kw.get("prd_id") == until.PROBE_PRD:
            return {"clusters": [], "total": 0}
        return real_call(tool, **kw)

    planner.call = call
    planner.post_drain_notice = lambda **payload: notices.append(payload) or {"changed": True}

    result = until.run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1),
        prd="GRPH-P127", base_branch="main",
    )

    assert delegations == []
    assert result.spawned == 0
    assert [ev for ev, _ in events if ev == "outside_repo"] == []
    said = [kw for ev, kw in events if ev == "touchpoints_missing"]
    assert len(said) == 1
    assert phrase in said[0]["detail"] and _MISSING in said[0]["detail"]
    assert "another repo" not in said[0]["detail"]

    assert result.reason == "stuck", result.as_json()
    by_item = {r["item"]: r["reason"] for r in result.stuck}
    assert by_item["GRPH-2692"].startswith(phrase)
    assert _MISSING in by_item["GRPH-2692"]
    assert "not ready: status backlog" not in by_item["GRPH-2692"]
    assert "another repo" not in by_item["GRPH-2692"]

    stalled = [n for n in notices if n.get("outcome") == "stalled"]
    assert len(stalled) == 1, notices
    notice_why = {r["item"]: r["reason"] for r in stalled[0]["open_items"]}
    assert notice_why["GRPH-2692"] == by_item["GRPH-2692"]
    assert stalled[0]["prd"] == "GRPH-P127"

    body = result.as_json()
    assert body["touchpoints_missing"] == [{"item": "GRPH-2692", "paths": [_MISSING]}]
    assert phrase in _stall_phrase(body["stuck"])
    assert _MISSING in _stall_phrase(body["stuck"])

    out = io.StringIO()
    until.emit(result, out=out)
    summary = out.getvalue()
    assert f"GRPH-2692: {phrase} ({_MISSING})" in summary
    assert "another repo" not in summary.split("GRPH-2692:", 1)[1].splitlines()[0]


def test_the_dry_run_lists_the_same_skip(tmp_path, events):
    repo = _repo(tmp_path)
    planner = _Planner(
        [{"items": ["GBC-402", "GBC-403"]}],
        {"GBC-402": _item("GBC-402", GBC_402),
         "GBC-403": _item("GBC-403", ["backend/app/routers/items.py"])},
    )
    got = plan(planner, None, 4, repo=repo, base="main")
    assert got["outside_repo"] == [{"item": "GBC-402", "missing": GBC_402}]
    assert planner.delegated == [] and planner.writes == []


# GRPH-2912. An item that only creates files under a new directory: `web/` exists, the
# package directory under it does not.
_NEW_MODULE = "web/src/features/ledger/LedgerView.tsx"
_NEW_TEST = "web/src/features/ledger/LedgerView.test.tsx"


def test_a_touchpoint_the_item_declares_it_creates_is_delegated(tmp_path, events):
    """GRPH-2912. Every touchpoint is a new file under a new directory, and the item tags
    each `creates:<path>`. The drain delegates it and says nothing about a missing file.

    Sabotage: drop the `_created_paths` check in `_classify_touchpoints`. The item is
    `no_file` again: not delegated, and `touchpoints_missing` names it.
    """
    repo = _with_web(_repo(tmp_path))
    item = _item("GBC-633", [_NEW_MODULE, _NEW_TEST])
    item["tags"] = [f"creates:{_NEW_MODULE}", f"creates:./{_NEW_TEST}"]
    planner = _Planner([{"items": ["GBC-633"]}], {"GBC-633": item})
    flags: dict = {}
    seed, code, _ = _delegate_next(
        planner, "GRPH-A1", "w", set(), None, repo=repo, base="main", bound_out=flags)
    assert seed == "GBC-633" and code == "WORKER-X"
    assert planner.delegated == ["GBC-633"]
    assert [ev for ev, _ in events if ev in ("touchpoints_missing", "outside_repo")] == []
    assert flags.get("touchpoints_missing", []) == []
    assert plan(planner, None, 4, repo=repo, base="main")["touchpoints_missing"] == []


def test_a_mistyped_path_is_still_caught_beside_a_created_tag_for_another(tmp_path, events):
    """GRPH-2912. The tag excuses only the path it names. A touchpoint that should name an
    existing file and does not is still `touchpoints_missing`, and so is a created path
    whose top-level directory is not in this repo (that is another repo's item)."""
    repo = _with_web(_repo(tmp_path))
    item = _item("GRPH-2692", [_MISSING])
    item["tags"] = [f"creates:{_NEW_MODULE}", "creates:"]
    planner = _Planner([{"items": ["GRPH-2692"]}], {"GRPH-2692": item})
    seed, _, _ = _next(planner, repo)
    assert seed is None and planner.delegated == []
    said = [kw for ev, kw in events if ev == "touchpoints_missing"]
    assert len(said) == 1 and _MISSING in said[0]["detail"]
    assert "creates:<path>" in said[0]["detail"]

    foreign = _item("GBC-402", ["src/pages/new.astro"])
    foreign["tags"] = ["creates:src/pages/new.astro"]
    planner = _Planner([{"items": ["GBC-402"]}], {"GBC-402": foreign})
    seed, _, _ = _next(planner, repo)
    assert seed is None and planner.delegated == []
    assert [kw["item"] for kw in _outside_events(events)] == ["GBC-402"]


def test_a_whole_board_drain_that_skipped_a_missing_path_is_not_a_healthy_idle(
    tmp_path, scripts, state, monkeypatch,
):
    """GRPH-2912. No `--prd`: nothing reads the PRD's items at the exit, so the pass that
    skipped GRPH-2692 for `touchpoints_missing` ended `idle`, exit 0, and the item sat
    `next` forever. It exits `stuck`, naming the item and the reason.

    Sabotage: drop the `wave.touchpoints_missing` branch in `_finish`. The pass exits
    `idle` with exit 0 and `stuck` is null.
    """
    repo = _with_web(_repo_with_remote(tmp_path))
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=repo, check=True)
    workspace = tmp_path / "ws"
    monkeypatch.setattr(until_delegate, "_outside", {})
    monkeypatch.setattr(until_delegate, "_no_file", {})
    _capture_emit(monkeypatch)
    row = {"id": "GRPH-2692", "status": "next", "blocker": "", "tags": [],
           "touchpoints": [_MISSING],
           "description": "The project view.\n\n## Acceptance\n- it renders\n"}
    details = {**row, "brief": {"lane": {"value": "frontend"}, "tier": {"value": "cheap"},
                                "blocked_by": [], "text": "project view"}}
    delegations: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-2692"]], sticky_clusters=True,
        item_details={"GRPH-2692": details}, item_rows=[dict(row)],
        delegations=delegations,
    )
    result = until.run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1), base_branch="main",
    )
    assert delegations == [] and result.spawned == 0
    body = result.as_json()
    assert body["reason"] == "stuck", body
    assert body["exit"] == 1 and body["ok"] is False
    by_item = {r["item"]: r["reason"] for r in body["stuck"]}
    assert by_item["GRPH-2692"].startswith("touchpoints name no file in this repo")
    assert _MISSING in by_item["GRPH-2692"]
    phrase = _stall_phrase(body["stuck"])
    assert "GRPH-2692" in phrase and _MISSING in phrase

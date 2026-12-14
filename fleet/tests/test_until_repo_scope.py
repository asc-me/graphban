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
import subprocess
from pathlib import Path

import pytest

from gbfleet import until
from gbfleet import until_delegate
from gbfleet.until import _delegate_next, plan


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

"""Labels on a pull request gbfleet opens (GRPH-3487)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import pr_labels
from gbfleet import propose as propose_mod

URL = "https://github.com/o/r/pull/77"
RATE = "GraphQL: API rate limit already exceeded for user ID 1"
REPO = Path("/tmp/does-not-matter")


class Gh:
    def __init__(self, *, route="gh", existing=(), refuse_create="", refuse_add=""):
        self.route, self.existing = route, list(existing)
        self.refuse_create, self.refuse_add = refuse_create, refuse_add
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        line = " ".join(argv)
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")  # noqa: E731
        bad = lambda msg: subprocess.CompletedProcess(argv, 1, "", msg)  # noqa: E731
        if "labels?per_page" in line:
            return ok(json.dumps([[{"name": n} for n in self.existing]]))
        if "-X POST repos/{owner}/{repo}/labels" in line:
            return bad(self.refuse_create) if self.refuse_create else ok("{}")
        if "/issues/77/labels" in line:
            return bad(self.refuse_add) if self.refuse_add else ok("[]")
        if "-X POST repos/{owner}/{repo}/pulls" in line:
            return ok(json.dumps({"html_url": URL}))
        if argv[1:3] == ["pr", "create"]:
            return bad(RATE) if self.route == "rest" else ok(URL + "\n")
        if argv[1:3] == ["pr", "view"]:
            return bad("no pull requests found")
        if argv[1:3] == ["pr", "list"]:
            return ok("[]")
        if argv[1] == "api":
            return ok("[]")
        raise AssertionError(argv)

    def label_creates(self):
        return [c for c in self.calls if "repos/{owner}/{repo}/labels" in c and "-X" in c]

    def adds(self):
        return [c for c in self.calls if "/issues/77/labels" in " ".join(c)]


@pytest.fixture()
def wire(monkeypatch):
    def _w(fake):
        monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
        monkeypatch.setattr(propose_mod.subprocess, "run", fake)
        return fake
    return _w


TASK = {"id": "T-1", "kind": "fix", "prd_id": "GRPH-P156", "prd_title": "The PRD", "area": "web"}


def _open(tasks, **kw):
    return propose_mod.propose(REPO, "gb/x", "origin/main", title="t", body="b",
                               tasks=tasks, **kw)


def _added(fake):
    return sorted(a.split("=", 1)[1] for c in fake.adds() for a in c if a.startswith("labels[]="))


@pytest.mark.parametrize("route", ["gh", "rest"])
def test_type_prd_and_area_labels_on_both_routes(wire, route):
    fake = wire(Gh(route=route))
    got = _open([TASK])
    assert got.ok and got.url == URL and got.labels_note == ""
    assert _added(fake) == ["GRPH-P156", "area: web", "type: fix"]
    prd = next(c for c in fake.label_creates() if "name=GRPH-P156" in c)
    assert "description=The PRD" in prd


def test_distinct_values_only_and_missing_facts_add_nothing():
    labels = pr_labels.labels_for([
        TASK, {**TASK, "id": "T-2"}, {"kind": "chore"}, {"id": "T-3"}])
    assert [lb.name for lb in labels] == ["type: fix", "GRPH-P156", "area: web", "type: chore"]
    assert pr_labels.labels_for([{"id": "T"}]) == []


def test_existing_label_is_reused_without_create(wire):
    fake = wire(Gh(existing=["type: fix", "grph-p156", "area: web"]))
    _open([TASK])
    assert fake.label_creates() == []
    assert _added(fake) == ["GRPH-P156", "area: web", "type: fix"]


def test_refused_label_never_stops_the_pr(wire):
    fake = wire(Gh(refuse_create="Resource not accessible"))
    got = _open([TASK])
    assert got.ok and got.url == URL
    assert "type: fix" in got.labels_note and "Resource not accessible" in got.labels_note
    assert fake.adds() == []


def test_spent_allowance_names_labels_and_reason(wire):
    wire(Gh(refuse_add=RATE))
    got = _open([TASK])
    assert got.ok
    assert got.labels_note.startswith("labels missing: type: fix")
    assert "rate limit" in got.labels_note


def test_long_prd_title_is_shortened():
    [_, prd] = pr_labels.labels_for([{**TASK, "prd_title": "x" * 300, "kind": "fix"}])[:2]
    assert len(prd.description) <= pr_labels.DESCRIPTION_LIMIT


def test_no_tasks_makes_no_label_calls(wire):
    fake = wire(Gh())
    _open([])
    assert not any("labels" in " ".join(c) for c in fake.calls)


def test_security_task_is_not_marked_anywhere_gbfleet_writes(wire):
    secret = {**TASK, "severity": "security", "prd_title": "Security fixes stay unmarked",
              "area": "security"}
    fake = wire(Gh())
    branch = "gb/watch-prd-approved-9"
    title, body = propose_mod.describe(branch, ["T-1"], "T-1: tighten the check", attest=True)
    got = propose_mod.propose(REPO, branch, "origin/main", title=title, body=body,
                              items=["T-1"], tasks=[secret])
    assert got.ok
    assert _added(fake) == ["GRPH-P156", "type: fix"]
    written = " ".join(" ".join(c) for c in fake.calls if "-X" in c or "create" in c)
    assert "secur" not in written.lower()
    for text in (title, body, branch):
        assert "secur" not in text.lower()

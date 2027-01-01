"""Labels on a pull request gbfleet opens (GRPH-3487)."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from gbfleet import github_budget, pr_labels
from gbfleet import propose as propose_mod
from gbfleet import supervisor
from gbfleet.client import ALLOWED_TOOLS, ToolFailed
from gbfleet.until import PLANNER_TOOLS

URL = "https://github.com/o/r/pull/77"
RATE = "GraphQL: API rate limit already exceeded for user ID 1"
REPO = Path("/tmp/does-not-matter")
_REAL_RUN = subprocess.run
BRANCH = "gb/grph-3487-labels"


class Gh:
    def __init__(self, *, route="gh", existing=(), refuse_create="", refuse_add="",
                 pages=None):
        self.route, self.existing = route, list(existing)
        self.refuse_create, self.refuse_add = refuse_create, refuse_add
        self.pages = pages
        self.calls: list[list[str]] = []

    def __call__(self, argv, cwd=None, capture_output=True, text=True, timeout=None, **kw):
        if argv and argv[0] == "git":
            return _REAL_RUN(
                argv, cwd=cwd, capture_output=capture_output, text=text, timeout=timeout, **kw)
        self.calls.append(list(argv))
        line = " ".join(argv)
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")  # noqa: E731
        bad = lambda msg: subprocess.CompletedProcess(argv, 1, "", msg)  # noqa: E731
        if "labels?per_page" in line:
            names = self.existing
            if self.pages is not None:
                names = [n for page in self.pages for n in page]
            return ok("".join(f"{n}\n" for n in names))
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


def test_label_list_uses_no_slurp_and_reads_every_page(wire):
    fake = wire(Gh(pages=[["bug", "enhancement"], ["type: fix", "GRPH-P156", "area: web"]]))
    _open([TASK])
    listed = [c for c in fake.calls if "labels?per_page" in " ".join(c)]
    assert listed, fake.calls
    for call in listed:
        assert "--slurp" not in call
        assert "--paginate" in call
        assert "--jq" in call and ".[].name" in call
    assert fake.label_creates() == []
    assert _added(fake) == ["GRPH-P156", "area: web", "type: fix"]


def test_label_already_exists_is_success_and_still_added(wire):
    fake = wire(Gh(refuse_create="Validation Failed: already_exists"))
    got = _open([TASK])
    assert got.ok and got.url == URL and got.labels_note == ""
    assert _added(fake) == ["GRPH-P156", "area: web", "type: fix"]


def _git(cwd: Path, *args: str) -> str:
    return _REAL_RUN(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    _git(repo, "checkout", "-q", "-b", BRANCH)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "GRPH-3487: labels")
    return repo


class DrainClient:
    """The planner client `until` holds when it opens a pull request."""

    def __init__(self, *, allowed=PLANNER_TOOLS, fail=()):
        self.allowed = frozenset(allowed)
        self.fail = set(fail)
        self.posted: list[dict] = []
        self.reads: list[str] = []

    def call(self, tool, **kw):
        if tool not in self.allowed:
            raise RuntimeError(f"this credential may not call {tool!r}")
        if tool == "get_item_details":
            item = kw["id"]
            self.reads.append(item)
            if item in self.fail:
                raise ToolFailed("get_item_details", "unreadable", "unreadable")
            return {"id": item, "status": "review", "kind": "fix",
                    "prd_id": "GRPH-P156", "area": "web"}
        if tool == "get_prd":
            return {"prd_id": kw.get("prd_id"), "title": "The PRD"}
        raise AssertionError(tool)

    def post_observation(self, **payload):
        self.posted.append(payload)
        return {"ok": True}


def test_open_pr_labels_with_the_drain_client(wire, tmp_path, capsys):
    fake = wire(Gh())
    repo = _repo(tmp_path)
    client = DrainClient()
    wave = supervisor.Wave()
    supervisor._open_pr(wave, repo, BRANCH, ["T-1"], "main", "GRPH-3487: labels",
                        client=client)
    got = wave.proposed[BRANCH]
    assert got.ok and got.url == URL and got.labels_note == ""
    assert "T-1" in client.reads
    assert _added(fake) == ["GRPH-P156", "area: web", "type: fix"]
    assert "labels missing" not in capsys.readouterr().out


def test_open_pr_logs_when_the_drain_client_may_not_read_tasks(wire, tmp_path, capsys):
    fake = wire(Gh())
    repo = _repo(tmp_path)
    client = DrainClient(allowed=ALLOWED_TOOLS)
    wave = supervisor.Wave()
    supervisor._open_pr(wave, repo, BRANCH, ["T-1"], "main", "GRPH-3487: labels",
                        client=client)
    got = wave.proposed[BRANCH]
    assert got.ok and got.url == URL
    assert "T-1" in got.labels_note and "get_item_details" in got.labels_note
    assert fake.label_creates() == [] and fake.adds() == []
    assert "labels missing" in capsys.readouterr().out


def test_open_pr_logs_when_a_task_cannot_be_read(wire, tmp_path, capsys):
    fake = wire(Gh())
    repo = _repo(tmp_path)
    client = DrainClient(fail=["T-1"])
    wave = supervisor.Wave()
    supervisor._open_pr(wave, repo, BRANCH, ["T-1"], "main", "GRPH-3487: labels",
                        client=client)
    got = wave.proposed[BRANCH]
    assert got.ok and got.url == URL
    assert "T-1" in got.labels_note and "could not be read" in got.labels_note
    assert fake.adds() == []
    assert "T-1" in capsys.readouterr().out


# --- GRPH-3488: labels follow the task on open pull requests ---------------------------


class _Client:
    allowed = frozenset({"get_item_details", "get_prd"})

    def __init__(self, tasks):
        self.tasks = tasks

    def call(self, tool, **kw):
        if tool == "get_prd":
            return {"title": "T"}
        if kw["id"] not in self.tasks:
            raise RuntimeError("not found")
        return dict(self.tasks[kw["id"]])


def _runner(existing=(), fail_add=""):
    calls: list[list[str]] = []

    def run(*a):
        calls.append(list(a))
        line = " ".join(a)
        if "labels?per_page" in line:
            return subprocess.CompletedProcess(a, 0, "".join(f"{n}\n" for n in existing), "")
        if fail_add and "/issues/5/labels" in line and "POST" in line and "labels[]" in line:
            return subprocess.CompletedProcess(a, 1, "", fail_add)
        return subprocess.CompletedProcess(a, 0, "{}", "")
    return run, calls


def _row(labels, title="GRPH-1: x", body=""):
    return {"number": 5, "url": "u5", "title": title, "body": body,
            "labels": [{"name": n} for n in labels]}


T1 = {"id": "GRPH-1", "kind": "fix", "prd_id": "GRPH-P9", "area": "web"}


def test_unchanged_labels_make_no_github_call():
    run, calls = _runner()
    notes = pr_labels.reconcile(run, _Client({"GRPH-1": T1}),
                                [_row(["type: fix", "GRPH-P9", "area: web", "bug"])])
    assert notes == [] and calls == []


def test_changed_task_swaps_labels_and_leaves_others():
    run, calls = _runner(existing=["type: fix", "GRPH-P9", "area: web", "type: feature"])
    task = {**T1, "kind": "feature"}
    pr_labels.reconcile(run, _Client({"GRPH-1": task}),
                        [_row(["type: fix", "GRPH-P9", "area: web", "bug", "OTHER-P1"])])
    deletes = [c for c in calls if "DELETE" in c]
    assert [c[-1].rsplit("/", 1)[1] for c in deletes] == ["type%3A%20fix"]
    adds = [a for c in calls if "POST" in c for a in c if a.startswith("labels[]=")]
    assert adds == ["labels[]=type: feature"]
    assert not any("bug" in " ".join(c) or "OTHER-P1" in " ".join(c) for c in calls)


@pytest.mark.parametrize("name", [
    "type: fix", "area: web/ui", "area: a b", "GRPH-P9", "area: 100%", "area: caf\u00e9",
    "area: a+b&c=d?e#f", "area: ~._-", "area: \U0001f600"])
def test_a_label_name_is_one_path_segment(name):
    """The DELETE path is written without the standard library's encoder (this module is not
    a network door), so it is compared with that encoder here, where importing it is allowed."""
    from urllib.parse import quote, unquote

    assert pr_labels._segment(name) == quote(name, safe="")
    assert "/" not in pr_labels._segment(name) and unquote(pr_labels._segment(name)) == name


def test_person_pr_labelled_when_it_names_a_task_else_untouched():
    run, calls = _runner()
    c = _Client({"GRPH-1": T1})
    pr_labels.reconcile(run, c, [_row([], title="mine", body="closes GRPH-1")])
    assert any("labels[]=type: fix" in " ".join(x) for x in calls)
    run2, calls2 = _runner()
    assert pr_labels.reconcile(run2, c, [_row([], title="nothing", body="")]) == []
    assert pr_labels.reconcile(run2, c, [_row([], title="OTHER-7 thing")]) == []
    assert calls2 == []


def test_refused_label_is_retried_and_named_each_pass():
    c = _Client({"GRPH-1": T1})
    for _ in range(2):
        run, calls = _runner(fail_add="HTTP 403")
        notes = pr_labels.reconcile(run, c, [_row([])])
        assert notes and "type: fix" in notes[0] and "HTTP 403" in notes[0]
        assert any("POST" in x and "labels[]=type: fix" in " ".join(x) for x in calls)


def test_row_without_label_list_is_left_alone():
    run, calls = _runner()
    row = {"number": 5, "url": "u", "title": "GRPH-1", "body": ""}
    assert pr_labels.reconcile(run, _Client({"GRPH-1": T1}), [row]) == [] and calls == []


def test_label_pass_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("nope")
    monkeypatch.setattr(supervisor.propose_mod, "open_prs_stored", boom)
    monkeypatch.setattr(supervisor, "_label_pass_at", None)
    supervisor._label_state.clear()
    supervisor._keep_pr_labels([], _Client({}))


class _Counting(_Client):
    def __init__(self, tasks):
        super().__init__(tasks)
        self.calls: list[tuple[str, str]] = []
        self.project_id = "agentledger"

    def call(self, tool, **kw):
        self.calls.append((tool, str(kw.get("id") or kw.get("prd_id") or "")))
        return super().call(tool, **kw)


def test_unread_second_task_does_not_drop_its_labels():
    run, calls = _runner()
    t2 = {"id": "GRPH-2", "kind": "feature", "prd_id": "GRPH-P8", "area": "fleet"}
    row = _row(["type: fix", "type: feature", "GRPH-P9", "GRPH-P8", "area: web", "area: fleet"],
               title="GRPH-1 and GRPH-2")
    notes = pr_labels.reconcile(run, _Client({"GRPH-1": T1}), [row])
    assert notes and "GRPH-2" in notes[0]
    assert not any("DELETE" in c for c in calls)


def test_keep_pr_labels_leaves_a_readable_other_project_task(monkeypatch):
    seen: list[Path] = []
    gh_calls: list = []

    def listing(repo):
        seen.append(Path(repo))
        return [_row([], title="SA-1: other project")], "v1"

    client = _Counting({"SA-1": {"id": "SA-1", "kind": "fix", "prd_id": "SA-P1",
                                 "area": "web", "project_id": "super-arc"}})
    monkeypatch.setattr(supervisor.propose_mod, "on_gitlab", lambda repo: False)
    monkeypatch.setattr(supervisor.propose_mod, "open_prs_stored", listing)
    monkeypatch.setattr(supervisor.propose_mod, "_gh",
                        lambda *a, **k: gh_calls.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(supervisor, "_label_pass_at", None)
    supervisor._label_state.clear()
    supervisor._keep_pr_labels([], client, repo=Path("/drain/repo"))
    assert seen == [Path("/drain/repo")]
    assert gh_calls == []
    assert ("get_item_details", "SA-1") in client.calls


def test_unchanged_pass_reads_each_task_once_and_no_prd(monkeypatch):
    rows = [{"number": n, "url": f"u{n}", "title": "GRPH-1: x", "body": "",
             "labels": [{"name": x} for x in ["type: fix", "GRPH-P9", "area: web"]]}
            for n in range(1, 36)]
    client = _Counting({"GRPH-1": {**T1, "project_id": "agentledger"}})
    run, gh = _runner()
    notes = pr_labels.reconcile(run, client, rows, "agentledger")
    assert notes == [] and gh == []
    assert client.calls == [("get_item_details", "GRPH-1")]


def test_label_pass_stops_at_the_time_limit_and_resumes():
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    class Slow(_Counting):
        def call(self, tool, **kw):
            clock["t"] += 10
            return super().call(tool, **kw)

    t2 = {"id": "GRPH-2", "kind": "feature", "prd_id": "GRPH-P8", "area": "fleet",
          "project_id": "agentledger"}
    client = Slow({"GRPH-1": {**T1, "project_id": "agentledger"}, "GRPH-2": t2})
    rows = [
        _row(["type: fix", "GRPH-P9", "area: web"], title="GRPH-1: a"),
        {"number": 6, "url": "u6", "title": "GRPH-2: b", "body": "",
         "labels": [{"name": n} for n in ["type: feature", "GRPH-P8", "area: fleet"]]},
    ]
    run, _ = _runner()
    state: dict = {}
    pr_labels.reconcile(run, client, rows, "agentledger", state=state, deadline=5.0, now=now)
    assert state["done"] is False and state["cursor"] == 1
    assert [c for c in client.calls if c[0] == "get_item_details"] == [("get_item_details", "GRPH-1")]
    clock["t"] = 0.0
    pr_labels.reconcile(run, client, rows, "agentledger", state=state, deadline=50.0, now=now)
    assert state["done"] is True
    assert ("get_item_details", "GRPH-2") in client.calls


def test_idle_pass_with_no_children_uses_the_drain_repo(monkeypatch):
    seen: list[Path] = []

    def listing(repo):
        seen.append(Path(repo))
        return [], ""

    monkeypatch.setattr(supervisor.propose_mod, "on_gitlab", lambda repo: False)
    monkeypatch.setattr(supervisor.propose_mod, "open_prs_stored", listing)
    monkeypatch.setattr(supervisor, "_label_pass_at", None)
    supervisor._label_state.clear()
    supervisor._keep_pr_labels([], _Counting({}), repo=Path("/drain/repo"))
    assert seen == [Path("/drain/repo")]
    import inspect
    idle = inspect.getsource(supervisor._wait_out).rsplit("sleep(poll)", 1)[1]
    assert "_keep_pr_labels(" in idle
    assert "watch_tick(" not in idle
    from gbfleet.until import hold_cycles
    assert "on_idle" in inspect.getsource(hold_cycles)


# --- GRPH-3488, third bounce: what a pass costs GitHub, counted at `subprocess.run` --------


def _pull(number, labels, title="GRPH-1: x"):
    """An open pull as `GET /pulls` prints it."""
    return {"number": number, "html_url": f"https://github.com/o/r/pull/{number}",
            "state": "open", "title": title, "body": "", "draft": False,
            "updated_at": "2026-12-31T00:00:00Z",
            "head": {"ref": f"gb/w-{number}", "sha": f"{number:040d}"},
            "labels": [{"name": n, "color": "ededed"} for n in labels]}


class _GitHub:
    """GitHub behind `gh`, faked at `subprocess.run` and nowhere above it.

    Every `gh` call lands in `calls`, a 304 included. The open listing is served in pages
    of 100 with an ETag each, and answers 304 to the ETag it gave. A label write changes
    `pulls` only when `live` is set, and then moves the ETags as GitHub would.
    """

    def __init__(self, pulls, existing=("type: fix", "GRPH-P9", "area: web")):
        self.pulls = pulls
        self.existing = list(existing)
        self.calls: list[list[str]] = []
        self.generation = 1

    def run(self, argv, **_kw):
        argv = list(argv)
        if argv[0] != "gh":
            return subprocess.CompletedProcess(argv, 0, "https://github.com/o/r.git\n", "")
        self.calls.append(argv)
        line = " ".join(argv)
        if "/pulls?" in line:
            page = int(re.search(r"[?&]page=(\d+)", line).group(1))
            etag = f'"g{self.generation}-p{page}"'
            if f"If-None-Match: {etag}" in line:
                return subprocess.CompletedProcess(
                    argv, 1, f"HTTP/2.0 304 Not Modified\r\nETag: {etag}\r\n\r\n", "gh: HTTP 304")
            rows = self.pulls[(page - 1) * 100: page * 100]
            head = f"HTTP/2.0 200 OK\r\nETag: {etag}\r\n"
            if len(self.pulls) > page * 100:
                head += f'Link: <https://api.github.com/repositories/1/pulls?page={page + 1}>; rel="next"\r\n'
            return subprocess.CompletedProcess(argv, 0, head + "\r\n" + json.dumps(rows), "")
        if "labels?per_page" in line:
            return subprocess.CompletedProcess(argv, 0, "".join(f"{n}\n" for n in self.existing), "")
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    def writes(self):
        return [c for c in self.calls if "DELETE" in c or "POST" in c]


def _pass(client, repo):
    """One label pass the way the drain makes it, with the minute between passes gone."""
    supervisor._label_pass_at = None
    supervisor._keep_pr_labels([], client, repo=repo)


@pytest.fixture
def _fresh_label_state(monkeypatch):
    monkeypatch.setattr(supervisor, "_label_pass_at", None)
    monkeypatch.setattr(supervisor, "_label_state", {})


@pytest.mark.parametrize("count", [1, 120], ids=["one page", "two pages"])
def test_an_unchanged_pass_makes_no_github_call_counted_at_subprocess(
        monkeypatch, tmp_path, _fresh_label_state, count):
    """The clause, measured where the reviewer measured it: real `open_prs`, real
    `_keep_pr_labels`, only `subprocess.run` faked, every `gh` call counted.

    The drain reads the open listing for its own work (here `propose.open_prs`, as a
    propose or a merge does). The label pass after it reads nothing from GitHub."""
    hub = _GitHub([_pull(n, ["type: fix", "GRPH-P9", "area: web", "bug"])
                   for n in range(1, count + 1)])
    monkeypatch.setattr(subprocess, "run", hub.run)
    assert len(propose_mod.open_prs(tmp_path)) == count
    assert len(hub.calls) == (2 if count > 100 else 1)  # the drain's own read, not the pass's
    hub.calls.clear()
    client = _Counting({"GRPH-1": {**T1, "project_id": "agentledger"}})
    for _ in range(3):
        _pass(client, tmp_path)
    assert hub.calls == [], "an unchanged pass called GitHub"
    assert client.calls == [("get_item_details", "GRPH-1")] * 3


def test_a_pass_with_no_stored_listing_calls_nothing(monkeypatch, tmp_path, _fresh_label_state):
    """A drain that has not read the open listing yet: the pass does not read it either."""
    hub = _GitHub([_pull(1, [])])
    monkeypatch.setattr(subprocess, "run", hub.run)
    client = _Counting({"GRPH-1": {**T1, "project_id": "agentledger"}})
    _pass(client, tmp_path)
    assert hub.calls == [] and client.calls == []


def test_the_pass_reads_the_listing_another_drain_stored(monkeypatch, tmp_path, _fresh_label_state):
    """The store on disk is shared by the drains of one identity on a host."""
    monkeypatch.setenv("GH_TOKEN", "a-token-for-the-store-path")
    hub = _GitHub([_pull(1, ["type: fix", "GRPH-P9"])])
    monkeypatch.setattr(subprocess, "run", hub.run)
    propose_mod.open_prs(tmp_path)
    github_budget.reset()  # this process never read it; the file is what is left
    hub.calls.clear()
    client = _Counting({"GRPH-1": {**T1, "project_id": "agentledger"}})
    _pass(client, tmp_path)
    assert [c for c in hub.calls if "/pulls?" in " ".join(c)] == []
    assert any("labels[]=area: web" in c for c in hub.writes()[-1])


def test_a_changed_task_is_sent_once_not_on_every_pass(monkeypatch, tmp_path, _fresh_label_state):
    """The pass does not read the listing back after it changed a label, so the stored
    rows still show the old labels. It must not send the same change again each minute."""
    hub = _GitHub([_pull(5, ["type: fix", "GRPH-P9", "area: web", "bug"])])
    hub.existing.append("type: feature")
    monkeypatch.setattr(subprocess, "run", hub.run)
    propose_mod.open_prs(tmp_path)
    hub.calls.clear()
    client = _Counting({"GRPH-1": {**T1, "kind": "feature", "project_id": "agentledger"}})
    _pass(client, tmp_path)
    assert [c[-1].rsplit("/", 1)[1] for c in hub.writes() if "DELETE" in c] == ["type%3A%20fix"]
    assert [a for c in hub.writes() if "POST" in c for a in c if a.startswith("labels[]=")] == [
        "labels[]=type: feature"]
    assert not any("/pulls?" in " ".join(c) for c in hub.calls)
    hub.calls.clear()
    _pass(client, tmp_path)
    _pass(client, tmp_path)
    assert hub.calls == [], "the change was sent again"
    # The drain reads the listing again for its own work and GitHub shows the new labels.
    hub.pulls[0] = _pull(5, ["type: feature", "GRPH-P9", "area: web", "bug"])
    hub.generation = 2
    propose_mod.open_prs(tmp_path)
    hub.calls.clear()
    _pass(client, tmp_path)
    assert hub.calls == []
    assert supervisor._label_state["applied"] == {}


def test_a_newer_listing_wins_over_what_the_pass_remembers(monkeypatch, tmp_path, _fresh_label_state):
    """A newer listing that still lacks the label (someone took it off by hand, or the write
    never landed) is what is true: the pass puts the label on again."""
    hub = _GitHub([_pull(5, ["GRPH-P9", "area: web"])])
    monkeypatch.setattr(subprocess, "run", hub.run)
    propose_mod.open_prs(tmp_path)
    client = _Counting({"GRPH-1": {**T1, "project_id": "agentledger"}})
    _pass(client, tmp_path)
    assert len(hub.writes()) == 1
    hub.generation = 2  # read again, and the pull request shows the same labels as before
    propose_mod.open_prs(tmp_path)
    hub.calls.clear()
    _pass(client, tmp_path)
    assert [a for c in hub.writes() for a in c if a.startswith("labels[]=")] == ["labels[]=type: fix"]


def test_a_refused_label_is_the_only_one_sent_again(
        monkeypatch, tmp_path, _fresh_label_state, clock):
    """What went on stays remembered; only the refused label is tried again, and named."""
    hub = _GitHub([_pull(5, [])], existing=("type: fix", "GRPH-P9"))
    real = hub.run

    def refusing(argv, **kw):
        if "name=area: web" in argv:
            hub.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 403: Resource not accessible")
        return real(argv, **kw)

    monkeypatch.setattr(subprocess, "run", refusing)
    propose_mod.open_prs(tmp_path)
    client = _Counting({"GRPH-1": {**T1, "project_id": "agentledger"}})
    out: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a))))
    for _ in range(2):
        hub.calls.clear()
        del out[:]
        _pass(client, tmp_path)
        assert any("area: web" in line and "HTTP 403" in line for line in out)
        clock.now += pr_labels.FIRST_WAIT_S
    added = [a for c in hub.writes() for a in c if a.startswith("labels[]=")]
    assert added == [], "the second pass put type: fix and GRPH-P9 on again"
    assert any("name=area: web" in c for c in hub.writes())


def test_stored_listing_is_none_until_a_read_stored_one(tmp_path):
    assert github_budget.stored(tmp_path, "open", "number,labels") == (None, "")


# --- GRPH-3488, third bounce: other projects' tasks, and words that only look like ids ---


SA1 = {"id": "SA-1", "kind": "feature", "prd_id": "SA-P1", "area": "api", "project_id": "super-arc"}
MINE = {**T1, "project_id": "agentledger"}


def test_another_projects_labels_stay_on_a_shared_pull_request():
    """`GRPH-1, SA-1: both`, both readable. `SA-P1` is not a PRD of this project, and the
    other project's drain may keep `type: feature` and `area: api` here."""
    run, calls = _runner()
    row = _row(["type: fix", "GRPH-P9", "area: web", "SA-P1", "type: feature", "area: api"],
               title="GRPH-1, SA-1: both")
    client = _Client({"GRPH-1": MINE, "SA-1": SA1})
    assert pr_labels.reconcile(run, client, [row], "agentledger") == []
    assert calls == []


def test_this_projects_prd_label_still_follows_on_a_shared_pull_request():
    run, calls = _runner(existing=["GRPH-P8"])
    row = _row(["type: fix", "GRPH-P9", "area: web", "SA-P1", "type: feature", "area: api"],
               title="GRPH-1, SA-1: both")
    client = _Client({"GRPH-1": {**MINE, "prd_id": "GRPH-P8", "kind": "chore"}, "SA-1": SA1})
    pr_labels.reconcile(run, client, [row], "agentledger")
    assert [c[-1].rsplit("/", 1)[1] for c in calls if "DELETE" in c] == ["GRPH-P9"]
    added = [a for c in calls if "POST" in c for a in c if a.startswith("labels[]=")]
    assert added == ["labels[]=type: chore", "labels[]=GRPH-P8"]


@pytest.mark.parametrize("title", ["GRPH-1: decode UTF-8 names", "GRPH-1: as GBC-755 does",
                                   "GRPH-1: see PRD-2"])
def test_a_word_that_is_not_this_projects_task_is_not_an_unread_task(title):
    """The task went from feature to fix. `UTF-8` cannot be read and is no task of this
    project: the old label goes and the log stays quiet."""
    run, calls = _runner(existing=["type: fix"])
    row = _row(["type: feature", "GRPH-P9", "area: web"], title=title)
    state: dict = {}
    notes = pr_labels.reconcile(run, _Client({"GRPH-1": MINE}), [row], "agentledger", state=state)
    assert notes == []
    assert [c[-1].rsplit("/", 1)[1] for c in calls if "DELETE" in c] == ["type%3A%20feature"]
    assert [a for c in calls for a in c if a.startswith("labels[]=")] == ["labels[]=type: fix"]
    assert state["prefixes"] == {"GRPH"}


def test_an_unread_task_of_this_project_still_holds_the_drop_next_to_such_a_word():
    run, calls = _runner()
    row = _row(["type: fix", "type: feature", "GRPH-P9", "area: web"],
               title="GRPH-1, GRPH-2: decode UTF-8")
    notes = pr_labels.reconcile(run, _Client({"GRPH-1": MINE}), [row], "agentledger")
    assert notes and "GRPH-2" in notes[0] and "UTF-8" not in notes[0]
    assert calls == []


# --- a failed label waits, drains share a pass, labels can be off (GRPH-3692) --------

class _Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    held = _Clock()
    monkeypatch.setattr(pr_labels, "_wall", held)
    return held


def _refusing(monkeypatch, hub, needle="name=area: web"):
    def run(argv, **kw):
        if needle in argv:
            hub.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 403: Resource not accessible")
        return hub.run(argv, **kw)

    monkeypatch.setattr(subprocess, "run", run)


def _tasks(**over):
    return _Counting({"GRPH-1": {**T1, "project_id": "agentledger", **over}})


def test_a_refused_label_costs_at_most_ten_calls_in_an_hour(
        monkeypatch, tmp_path, _fresh_label_state, clock):
    hub = _GitHub([_pull(5, [])], existing=("type: fix", "GRPH-P9"))
    _refusing(monkeypatch, hub)
    propose_mod.open_prs(tmp_path)
    hub.calls.clear()
    client = _tasks()
    for _ in range(60):
        _pass(client, tmp_path)
        clock.now += 60
    tries = [c for c in hub.calls if "name=area: web" in c]
    assert len(hub.calls) <= 10 and len(tries) >= 2, hub.calls


def test_the_wait_grows_up_to_an_hour(monkeypatch, tmp_path, _fresh_label_state, clock):
    hub = _GitHub([_pull(5, [])], existing=("type: fix", "GRPH-P9"))
    _refusing(monkeypatch, hub)
    propose_mod.open_prs(tmp_path)
    client = _tasks()
    delays = []
    for _ in range(7):
        _pass(client, tmp_path)
        wait = supervisor._label_state["waits"][5]
        delays.append(wait["delay"])
        clock.now = wait["until"]
    assert delays == [300, 600, 1200, 2400, 3600, 3600, 3600]


@pytest.mark.parametrize("changed", ["task", "push"])
def test_a_changed_task_or_a_new_push_is_tried_at_once(
        monkeypatch, tmp_path, _fresh_label_state, clock, changed):
    hub = _GitHub([_pull(5, [])], existing=("type: fix", "type: feature", "GRPH-P9"))
    _refusing(monkeypatch, hub)
    propose_mod.open_prs(tmp_path)
    _pass(_tasks(), tmp_path)
    hub.calls.clear()
    clock.now += 60
    _pass(_tasks(), tmp_path)
    assert hub.calls == []
    if changed == "push":
        hub.pulls[0] = _pull(5, [])
        hub.pulls[0]["head"]["sha"] = "f" * 40
        hub.generation += 1
        propose_mod.open_prs(tmp_path)
        hub.calls.clear()
        _pass(_tasks(), tmp_path)
    else:
        _pass(_tasks(kind="feature"), tmp_path)
        assert any("labels[]=type: feature" in c for c in hub.writes())
    assert any("name=area: web" in c for c in hub.calls)


def test_a_rate_limit_sets_no_wait():
    held: dict = {}
    run, _calls = _runner(fail_add=RATE)
    assert pr_labels.reconcile(run, _Client({"GRPH-1": T1}), [_row([])], state=held)
    assert held["waits"] == {}


def _twenty(monkeypatch, tmp_path, drains):
    """Passes by `drains` drains over 20 unlabelled pull requests; the calls and reads."""
    monkeypatch.setattr(pr_labels, "root", lambda: tmp_path / f"share-{drains}")
    github_budget.reset()
    hub = _GitHub([_pull(n, []) for n in range(1, 21)])
    monkeypatch.setattr(subprocess, "run", hub.run)
    repo = tmp_path / f"repo-{drains}"
    repo.mkdir()
    propose_mod.open_prs(repo)
    hub.calls.clear()
    states = [{} for _ in range(drains)]
    client = _tasks()
    for _ in range(3):
        for state in states:
            monkeypatch.setattr(supervisor, "_label_state", state)
            _pass(client, repo)
    return len(hub.calls), len(client.calls)


def test_two_drains_on_one_repository_cost_what_one_does(
        monkeypatch, tmp_path, _fresh_label_state, clock):
    one_calls, one_reads = _twenty(monkeypatch, tmp_path, 1)
    two_calls, two_reads = _twenty(monkeypatch, tmp_path, 2)
    assert one_calls >= 20
    assert two_calls <= 1.2 * one_calls and two_reads <= 1.2 * one_reads


def test_another_drain_takes_over_when_the_first_stops(clock):
    first, second = {}, {}
    with pr_labels.shared("r", first, 120) as mine:
        assert mine
        with pr_labels.shared("r", second, 120) as also:
            assert not also, "two passes at once"
        first["applied"] = {5: {"version": "v", "seen": [], "now": ["type: fix"]}}
    with pr_labels.shared("r", second, 120) as mine:
        assert not mine
    clock.now += 121
    with pr_labels.shared("r", second, 120) as mine:
        assert mine and second["applied"][5]["now"] == ["type: fix"]


def test_labels_off_makes_no_github_call_and_no_task_read(
        monkeypatch, tmp_path, _fresh_label_state):
    hub = _GitHub([_pull(5, [])])
    monkeypatch.setattr(subprocess, "run", hub.run)
    propose_mod.open_prs(tmp_path)
    hub.calls.clear()
    monkeypatch.setenv("GBFLEET_PR_LABELS", "off")
    client = _tasks()
    _pass(client, tmp_path)
    assert hub.calls == [] and client.calls == []


def test_labels_off_opens_a_pull_request_without_reading_a_task(wire, tmp_path, monkeypatch):
    monkeypatch.setenv("GBFLEET_PR_LABELS", "off")
    fake = wire(Gh())
    # Other steps of opening read the task too; the read for labels is this one.
    monkeypatch.setattr(pr_labels, "tasks_for", lambda *a, **k: pytest.fail("read for labels"))
    wave = supervisor.Wave()
    supervisor._open_pr(wave, _repo(tmp_path), BRANCH, ["T-1"], "main", "GRPH-3487: labels",
                        client=DrainClient())
    assert wave.proposed[BRANCH].url == URL
    assert fake.label_creates() == [] and fake.adds() == []

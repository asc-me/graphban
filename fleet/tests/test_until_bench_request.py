"""GRPH-2090 — an idle `--line` drain runs the box's bench request (GRPH-P108 D2 to D4)."""
from __future__ import annotations

import json

import httpx
import pytest

from gbfleet import until
from gbfleet import until_delegate
from gbfleet.bench import request as request_mod
from gbfleet.client import Graphban, ObservationRefused, _is_bench_request_act
from gbfleet.matrix import Matrix, Row  # noqa: F401
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

LINE = {"id": "GRPH-L1", "key": "GRPH-L1"}


class _Row:
    def __init__(self, harness, tier, model, vendor):
        self.harness, self.tier, self.model, self.vendor = harness, tier, model, vendor


class _Matrix:
    def __init__(self, *cells):
        self.rows = tuple(_Row(*c) for c in cells)
        self.path = None


MATRIX = _Matrix(("claude", "cheap", "sonnet", "anthropic"),
                 ("claude", "frontier", "opus", "anthropic"),
                 ("grok", "cheap", "grok-4", "xai"))


class FakeBox:
    """The task routes the drain calls, with the server's pool rule: one pending task at a time."""

    def __init__(self, request=None, claim_error=None):
        self.request = request
        self.claim_error = claim_error
        self.claims = 0
        self.beats = 0
        self.status = request["status"] if request else None
        self.pairs: list[dict] = [dict(p) for p in (request or {}).get("pairs") or []]
        self.failure = ""
        self.project_id = "P"
        self.posts: list[tuple] = []
        self.inventory: list[dict] = []

    def post_model_inventory(self, **payload):
        self.inventory.append(payload)
        return {"stored": True}

    def get_suite(self, project_id):
        return {"tasks": [{"id": "t1"}, {"id": "t2"}]}

    def _view(self):
        return {**self.request, "status": self.status, "pairs": [dict(p) for p in self.pairs]}

    def claim_bench_task(self, agent_id, *, line_id="", lease_seconds=300):
        self.claims += 1
        if self.claim_error:
            raise self.claim_error
        if self.request is None or self.status in (None, "done", "failed"):
            return {"claimed": False, "request": None}
        for p in self.pairs:
            for t in p.get("tasks") or []:
                if t["state"] == "pending":
                    t["state"] = "running"
                    self.status = "running"
                    return {"claimed": True, "request": self._view(),
                            "pair": {"vendor": p["vendor"], "model": p["model"]},
                            "task": {"task_id": t["task_id"]}}
        return {"claimed": False, "request": self._view()}

    def bench_task_heartbeat(self, *a, **k):
        self.beats += 1
        return {}

    def bench_task_outcome(self, rid, agent_id, vendor, model, task_id, outcome, *, detail="",
                           binary_version=""):
        self.posts.append((vendor, model, task_id, outcome, binary_version))
        for p in self.pairs:
            if (p["vendor"], p["model"]) == (vendor, model):
                for t in p["tasks"]:
                    if t["task_id"] == task_id:
                        t.update(state="done", outcome=outcome, drain=agent_id,
                                 binary_version=binary_version)
        self._settle()
        return {}

    def _settle(self):
        for p in self.pairs:
            ts = p["tasks"]
            if all(t["state"] == "skipped" for t in ts):
                p["state"] = "skipped"
            elif all(t["state"] in ("done", "skipped") for t in ts):
                p["state"] = "done"
        if self.pairs and all(p["state"] in ("done", "skipped") for p in self.pairs):
            self.status = "done"

    def bench_request_progress(self, request_id, agent_id, pairs, *, failure="", line_id=""):
        index = {(p["vendor"], p["model"]): i for i, p in enumerate(self.pairs)}
        for raw in pairs:
            p = dict(raw)
            ids = p.pop("tasks", None)
            if ids is not None:
                p["tasks"] = [{"task_id": i, "state": "pending", "outcome": ""} for i in ids]
            key = (p["vendor"], p["model"])
            if key in index:
                old = self.pairs[index[key]]
                p["tasks"] = old.get("tasks") or p.get("tasks") or []
                self.pairs[index[key]] = p
            else:
                index[key] = len(self.pairs)
                self.pairs.append(p)
            if p["state"] == "skipped":
                for t in p.get("tasks") or []:
                    if t["state"] != "done":
                        t["state"], t["detail"] = "skipped", p["skip_reason"]
        if failure:
            self.status, self.failure = "failed", failure
        else:
            self._settle()
        return {}

    def list_bench_results(self, project_id):
        return []


@pytest.fixture(autouse=True)
def _no_template(monkeypatch):
    from gbfleet.bench import run as run_mod

    monkeypatch.setattr(run_mod, "template_suite", lambda: None)


@pytest.fixture(autouse=True)
def _no_real_harness(monkeypatch):
    """The tick asks each harness for its models (GRPH-2279); here no real binary is run."""
    monkeypatch.setattr(request_mod, "default_listing", lambda harness: ("1.0", None))
    # Nor through the plan-time model refusal (GRPH-2278), which asks a binary found on PATH.
    import gbfleet.adapters as adapters_mod
    monkeypatch.setattr(adapters_mod, "model_refusal", lambda harness, model: None)


def _queued(**kw):
    return {"id": "R1", "status": "queued", "pairs": [], **kw}


def _drain_all(box, **kw):
    """Tick until a tick finds nothing: each tick is one task, never a whole pair."""
    ticks = 0
    while until._bench_request_tick(box, agent_id="A", matrix=kw.pop("matrix", MATRIX),
                                    server="s", api_key="k", repo=None, **kw):
        ticks += 1
        assert ticks < 50
    return ticks


def test_one_tick_runs_one_task_and_posts_its_outcome():
    box = FakeBox(_queued())
    ran: list[tuple] = []

    def run_task(harness, model, task_id, beat, quick=False):
        ran.append((harness, model, task_id))
        return "check_green", "", "9.9"

    assert until._bench_request_tick(
        box, agent_id="A", matrix=MATRIX, server="s", api_key="k", repo=None,
        available=lambda h: None, run_pair=run_task) is True
    assert ran == [("claude", "sonnet", "t1")]
    assert box.posts == [("anthropic", "sonnet", "t1", "check_green", "9.9")]
    assert box.status == "running"


def test_the_drain_tick_posts_each_harness_listing_before_it_plans(monkeypatch):
    """GRPH-2279: a bench request's first tick reports what the harness offers, then plans."""
    monkeypatch.setattr(request_mod, "default_listing",
                        lambda harness: ("2.1", frozenset({"sonnet"})))
    box = FakeBox(_queued())
    seen_pairs_at_post: list[int] = []
    post = box.post_model_inventory
    box.post_model_inventory = lambda **p: (seen_pairs_at_post.append(len(box.pairs)), post(**p))[1]
    until._bench_request_tick(
        box, agent_id="A", matrix=MATRIX, server="s", api_key="k", repo=None,
        available=lambda h: None, run_pair=lambda *a, **k: ("check_green", "", ""))
    assert [r["harness"] for r in box.inventory] == ["claude", "grok"]
    assert box.inventory[0]["models"] == ["sonnet"] and box.inventory[0]["binary_version"] == "2.1"
    assert seen_pairs_at_post == [0, 0]


def test_a_request_is_worked_task_by_task_and_the_unavailable_pair_is_skipped():
    box = FakeBox(_queued())
    ran: list[tuple] = []

    def run_task(harness, model, task_id, beat, quick=False):
        ran.append((model, task_id))
        return "check_green", "", ""

    ticks = _drain_all(box, available=lambda h: None if h == "claude" else "grok is not installed",
                       run_pair=run_task)
    assert ran == [("sonnet", "t1"), ("sonnet", "t2"), ("opus", "t1"), ("opus", "t2")]
    assert ticks == 4
    by = {(p["vendor"], p["model"]): p for p in box.pairs}
    grok = by[("xai", "grok-4")]
    assert grok["state"] == "skipped" and grok["skip_reason"] == "grok is not installed"
    assert {t["state"] for t in grok["tasks"]} == {"skipped"}
    assert box.status == "done"


def test_a_red_task_is_an_outcome_and_does_not_skip_the_others():
    box = FakeBox(_queued())
    outcomes = {"t1": "check_red", "t2": "check_green"}
    _drain_all(box, available=lambda h: None,
               run_pair=lambda h, m, t, beat, quick=False: (outcomes[t], "", ""))
    sonnet = next(p for p in box.pairs if p["model"] == "sonnet")
    assert [t["outcome"] for t in sonnet["tasks"]] == ["check_red", "check_green"]


def test_a_crashing_task_posts_harness_error_and_is_not_retried():
    box = FakeBox(_queued())
    calls = []

    def run_task(h, m, t, beat, quick=False):
        calls.append((m, t))
        raise RuntimeError("boom")

    _drain_all(box, available=lambda h: None, run_pair=run_task)
    assert len(calls) == len(set(calls)) == 6
    assert {p[3] for p in box.posts} == {"harness_error"}


def test_a_task_of_a_pair_the_tier_map_no_longer_names_is_skipped_with_the_reason():
    stale = {"vendor": "openai", "model": "gpt-old", "state": "pending",
             "tasks": [{"task_id": "t1", "state": "pending", "outcome": ""}]}
    box = FakeBox(_queued(pairs=[stale]))
    ran = []
    _drain_all(box, available=lambda h: None,
               run_pair=lambda h, m, t, beat, quick=False: (ran.append(m) or "check_green", "", ""))
    old = next(p for p in box.pairs if p["model"] == "gpt-old")
    assert old["state"] == "skipped" and old["skip_reason"] == request_mod.STALE_REASON
    assert "gpt-old" not in ran


def test_a_bench_tick_still_sleeps_so_a_same_agent_reclaim_cannot_hot_loop(
        git_repo, tmp_path, scripts, state, monkeypatch):
    # The box hands the same request back to the same agent on every claim (claimed=True).
    ticks: list[int] = []
    sleeps: list[float] = []

    def tick(planner, **k):
        ticks.append(1)
        if len(ticks) > 20:  # a drain that never sleeps would spin here forever
            raise AssertionError("bench ticks ran back to back without a sleep")
        return True

    monkeypatch.setattr(until, "_bench_request_tick", tick)

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise KeyboardInterrupt

    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, maintenance_line=LINE)
    with pytest.raises(KeyboardInterrupt):
        run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
            api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
            workspace=workspace, poll=7, sleep=sleep, empty_ticks=3, line="", prd=None)
    # Every bench tick is followed by a poll-length sleep, never a straight re-claim.
    assert len(ticks) <= len(sleeps) and 7 in sleeps


def test_no_open_request_or_a_409_is_not_a_claim():
    assert until._bench_request_tick(FakeBox(None), agent_id="A", matrix=MATRIX, server="s",
                                     api_key="k", repo=None) is False
    lost = FakeBox(_queued(), claim_error=ObservationRefused("409", status=409))
    assert until._bench_request_tick(lost, agent_id="A", matrix=MATRIX, server="s",
                                     api_key="k", repo=None) is False


def test_an_empty_tier_map_fails_the_request():
    box = FakeBox(_queued())
    until._bench_request_tick(box, agent_id="A", matrix=_Matrix(), server="s", api_key="k",
                              repo=None, available=lambda h: None,
                              run_pair=lambda h, m, t, b, quick=False: ("x", "", ""))
    assert box.status == "failed" and "tier map" in box.failure


def test_pairs_are_distinct_cheap_and_frontier_cells():
    m = _Matrix(("claude", "cheap", "sonnet", "a"), ("claude", "cheap", "sonnet", "a"),
                ("claude", "other", "x", "a"), ("claude", "frontier", "opus", "a"))
    assert request_mod.pairs_of(m) == [("claude", "sonnet"), ("claude", "opus")]


def test_request_paths_are_permitted_only_for_the_known_acts():
    assert _is_bench_request_act("/api/bench/requests/R1/heartbeat")
    assert _is_bench_request_act("/api/bench/requests/R1/progress")
    assert _is_bench_request_act("/api/bench/requests/R1/outcome")
    assert _is_bench_request_act("/api/bench/requests/R1/task-heartbeat")
    assert not _is_bench_request_act("/api/bench/requests/R1/cancel")
    assert not _is_bench_request_act("/api/bench/requests//progress")
    assert not _is_bench_request_act("/x/api/bench/requests/R1/progress")


def _drain(git_repo, tmp_path, scripts, state, monkeypatch, *, line, prd, **kw):
    ticks: list[dict] = []
    monkeypatch.setattr(until, "_bench_request_tick",
                        lambda planner, **k: ticks.append(k) or False)
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, **kw)
    result = run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                 api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                 workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
                 line=line, prd=prd)
    return result, ticks


def test_an_idle_line_drain_offers_the_request_and_a_prd_drain_never_does(
        git_repo, tmp_path, scripts, state, monkeypatch):
    _r, ticks = _drain(git_repo, tmp_path, scripts, state, monkeypatch, line="", prd=None,
                       maintenance_line=LINE)
    assert ticks, "an idle line drain takes the bench request"
    # GRPH-2227: the line the drain resolved at start-up is what it names on the claim.
    assert {t["line_id"] for t in ticks} == {"GRPH-L1"}
    _r, ticks = _drain(git_repo, tmp_path / "p", scripts, state, monkeypatch, line=None,
                       prd="GRPH-P1", prds={"GRPH-P1": "GRPH-P1"})
    assert ticks == []


def test_a_drain_with_no_line_never_takes_the_request(
        git_repo, tmp_path, scripts, state, monkeypatch):
    _r, ticks = _drain(git_repo, tmp_path, scripts, state, monkeypatch, line=None, prd=None)
    assert ticks == []


def _busy_line(git_repo, tmp_path, scripts, state, monkeypatch, **kw):
    """A line drain whose line holds a ready item GRPH-1, with a queued request on the box.

    Every bench-request offer is recorded with what the drain had in hand at that moment."""
    box = FakeBox(_queued())
    offers: list[dict] = []
    real_tick = until._bench_request_tick

    def tick(planner, **k):
        offers.append({"delegated": list(delegations)})
        return real_tick(box, **{**k, "matrix": MATRIX, "available": lambda h: None,
                                 "run_pair": lambda h, m, t, b, quick=False: ("check_green", "", "")})

    monkeypatch.setattr(until, "_bench_request_tick", tick)
    delegations: list[dict] = []
    backlog = [{"id": "GRPH-1", "status": "next", "line_id": "GRPH-L1",
                "description": "## Acceptance\n- ok\n", "touchpoints": ["a.py"]}]
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, maintenance_line=LINE, clusters=1,
                                   cluster_items=[["GRPH-1"]], backlog=backlog,
                                   delegations=delegations, **kw)
    result = run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                 api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                 workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
                 line="", limits=until.Limits(max_workers=1, max_children=2))
    return result, box, offers, delegations


def test_a_line_with_a_ready_item_builds_it_and_does_not_claim(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """D2/G3: maintenance work goes first. The line's item stays ready on every poll, so the
    drain builds it (and rebuilds it until its cap) and never claims the queued request."""
    result, box, offers, delegations = _busy_line(git_repo, tmp_path, scripts, state,
                                                  monkeypatch, sticky_clusters=True)
    assert [d["id"] for d in delegations][:1] == ["GRPH-1"], delegations
    assert result.spawned >= 1, result.as_json()
    assert box.claims == 0 and offers == [], offers
    assert box.status == "queued"


def test_the_request_waits_until_the_built_item_has_left_the_line(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """The same line once its item has been taken: the request is claimed only after the
    item was delegated and built, never on the poll that had it ready."""
    result, box, offers, delegations = _busy_line(git_repo, tmp_path, scripts, state,
                                                  monkeypatch)
    assert [d["id"] for d in delegations] == ["GRPH-1"], delegations
    assert result.spawned == 1, result.as_json()
    assert offers and all(o["delegated"] for o in offers), offers
    # Each idle poll runs one task; the request is worked across polls, not in one go.
    assert box.claims >= len(offers) and len(box.posts) >= 1
    assert {p["model"] for p in box.pairs} == {"sonnet", "opus", "grok-4"}


IDLE = dict(line="", prd=None, need=0, live=[], rows=[])


@pytest.mark.parametrize("busy", [
    {"need": 1},                       # a ready item on the line
    {"rows": [{"id": "GRPH-1"}]},      # an item waiting for review
    {"live": [object()]},              # a live child
    {"line": None},                    # not a line drain
    {"prd": "GRPH-P1"},                # a --prd drain
])
def test_any_maintenance_work_or_a_prd_drain_is_not_idle(busy):
    """Sabotage: drop any clause from `_line_idle_for_bench` and its case here fails."""
    assert until._line_idle_for_bench(**IDLE) is True
    assert until._line_idle_for_bench(**{**IDLE, **busy}) is False


# GRPH-2227. The claim through the real client and its real request body. The box below holds
# the server's rule (`services/bench._line_drain`) for a seatless `until --line` planner: it
# must name its project's line as `line_id`, else 403 with the server's detail.

def _box_with_the_servers_rule(line="GRPH-L1"):
    sent: list[dict] = []
    state = {"status": "queued"}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        sent.append({"path": request.url.path, **body})
        if request.url.path == "/api/bench/requests/claim-task":
            if not body.get("agent_id"):
                return httpx.Response(422, json={"detail": "agent_id is required"})
            if body.get("line_id") != line:
                return httpx.Response(403, json={
                    "detail": "only a line drain may claim a bench request"})
            if state["status"] == "queued":
                return httpx.Response(200, json={"claimed": False, "request": _queued()})
            if state["status"] == "planned":
                state["status"] = "running"
                return httpx.Response(200, json={
                    "claimed": True, "request": _queued(status="running", pairs=[{"x": 1}]),
                    "pair": {"vendor": "anthropic", "model": "sonnet"},
                    "task": {"task_id": "t1"}})
            return httpx.Response(200, json={"claimed": False, "request": None})
        if request.url.path.endswith("/progress"):
            # GRPH-2264: `record_progress` runs the same gate on a queued request.
            if state["status"] == "queued" and body.get("line_id") != line:
                return httpx.Response(403, json={
                    "detail": "only a line drain may claim a bench request: name the line "
                              "this drain drives as line_id"})
            state["status"] = "planned" if body.get("pairs") else state["status"]
        if request.url.path.endswith("/outcome"):
            state["status"] = "done"
        return httpx.Response(200, json={})

    client = Graphban("http://graphban.invalid", "gbk_test",
                      transport=httpx.MockTransport(handler), project_id="P")
    client.get_suite = lambda project_id: {"tasks": [{"id": "t1"}]}
    return client, sent, state


def test_the_claim_body_names_the_line_and_the_server_rule_accepts_it():
    """Sabotage: drop `line_id` from `claim_bench_task`'s body and this is the 403."""
    client, sent, state = _box_with_the_servers_rule()
    claimed = until._bench_request_tick(
        client, agent_id="GRPH-A9", line_id="GRPH-L1", matrix=MATRIX, server="s",
        api_key="k", repo=None, available=lambda h: None,
        run_pair=lambda h, m, t, b, quick=False: ("check_green", "", "1"))
    assert claimed is True
    claim = [s for s in sent if s["path"] == "/api/bench/requests/claim-task"]
    assert claim and claim[0]["agent_id"] == "GRPH-A9" and claim[0]["line_id"] == "GRPH-L1"
    progress = [s for s in sent if s["path"].endswith("/progress")]
    assert progress and all(s["line_id"] == "GRPH-L1" for s in progress)
    assert any(s["path"].endswith("/outcome") and s["task_id"] == "t1" for s in sent)
    assert state["status"] == "done"


def test_a_drain_with_no_line_sends_none_and_is_refused():
    client, sent, _state = _box_with_the_servers_rule()
    assert until._bench_request_tick(client, agent_id="GRPH-A9", matrix=MATRIX, server="s",
                                     api_key="k", repo=None) is False
    assert "line_id" not in sent[0]


def test_a_refusal_is_logged_once_per_distinct_detail(monkeypatch):
    """Not one line per idle cycle: the drain that wrote 2141 of these (GRPH-2227)."""
    events: list[dict] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: events.append({"ev": ev, **kw}))
    monkeypatch.setattr(until_delegate, "_BENCH_REFUSALS_LOGGED", set())
    client, _sent, _state = _box_with_the_servers_rule(line="GRPH-L2")
    for _ in range(5):
        until._bench_request_tick(client, agent_id="GRPH-A9", line_id="GRPH-L1",
                                  matrix=MATRIX, server="s", api_key="k", repo=None)
    other = FakeBox(_queued(), claim_error=ObservationRefused("HTTP 500: boom", status=500))
    for _ in range(3):
        until._bench_request_tick(other, agent_id="GRPH-A9", line_id="GRPH-L1",
                                  matrix=MATRIX, server="s", api_key="k", repo=None)
    refusals = [e["detail"] for e in events if e["ev"] == "bench-request"]
    assert len(refusals) == 2, refusals
    assert "only a line drain" in refusals[0] and "boom" in refusals[1]


def _real_template(monkeypatch):
    """Undo the autouse `_no_template`: plan from the suite.toml this install ships."""
    from gbfleet.bench import run as run_mod
    from gbfleet.bench import suite as suite_mod

    tpl = suite_mod.load(suite_mod.template_manifest())
    monkeypatch.setattr(run_mod, "template_suite", lambda: tpl)
    return tpl


def _planned(box, suite):
    box.request["suite"] = suite
    until._bench_request_tick(box, agent_id="A", matrix=MATRIX, server="s", api_key="k",
                              repo=None, available=lambda h: None,
                              run_pair=lambda h, m, t, b, quick=False: ("check_green", "", ""))
    return {(p["vendor"], p["model"]): [t["task_id"] for t in p["tasks"]] for p in box.pairs}


def test_a_quick_request_plans_exactly_the_templates_quick_tasks_and_every_leaf(monkeypatch):
    # GRPH-P113 Quick sample: the drain plans from the fixed quick list, never the full suite.
    tpl = _real_template(monkeypatch)
    quick = [t.id for t in tpl.tasks if t.quick]
    planned = _planned(FakeBox(_queued()), "quick")
    assert set(planned) == {("anthropic", "sonnet"), ("anthropic", "opus"), ("xai", "grok-4")}
    for ids in planned.values():
        assert ids == quick
        assert len(ids) <= 7
    by_id = {t.id: t for t in tpl.tasks}
    covered = {c for i in quick for c in by_id[i].capabilities}
    assert covered == {c for t in tpl.tasks for c in t.capabilities}


class QuickRepoBox(FakeBox):
    """A repo suite with one quick row: a quick request plans it, a full one plans both."""

    def get_suite(self, project_id):
        return {"tasks": [{"id": "r1", "quick": True}, {"id": "r2", "quick": False}]}


def test_a_quick_request_plans_the_templates_quick_tasks_then_the_repo_suites_quick_rows(
        monkeypatch):
    """GRPH-2256. Sabotage: drop the `quick` filter on repo rows and r2 is planned too; drop
    the repo rows from a quick request and r1 is missing."""
    tpl = _real_template(monkeypatch)
    quick = [t.id for t in tpl.tasks if t.quick]
    for ids in _planned(QuickRepoBox(_queued()), "quick").values():
        assert ids == quick + ["r1"]
    for ids in _planned(QuickRepoBox(_queued()), "all").values():
        assert ids == [t.id for t in tpl.tasks] + ["r1", "r2"]


def test_a_full_request_plans_every_template_task_then_the_repo_suite(monkeypatch):
    tpl = _real_template(monkeypatch)
    full = [t.id for t in tpl.tasks] + ["t1", "t2"]
    planned = _planned(FakeBox(_queued()), "all")
    assert len(full) > len([t for t in tpl.tasks if t.quick]) + 2
    for ids in planned.values():
        assert ids == full


def test_a_quick_requests_tasks_run_as_quick_and_a_full_requests_do_not(monkeypatch):
    """The request's mode reaches `bench run`, so its per-task posts make a quick baseline the
    grid labels quick, not a full-suite partial that never completes (GRPH-2251 bounce)."""
    _real_template(monkeypatch)
    for suite, want in (("quick", True), ("all", False)):
        box, modes = FakeBox(_queued()), []
        box.request["suite"] = suite
        until._bench_request_tick(
            box, agent_id="A", matrix=MATRIX, server="s", api_key="k", repo=None,
            available=lambda h: None,
            run_pair=lambda h, m, t, b, quick=False: (modes.append(quick) or "check_green", "", ""))
        assert modes == [want]

def test_a_line_item_that_appears_mid_request_is_built_before_the_next_task(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """GRPH-2249 acceptance. A request with several pending tasks is open and the line is idle.
    While the first task runs, GRPH-2 becomes ready on the line. The drain posts that task's
    outcome, rechecks the line, delegates GRPH-2, and only then runs the next bench task.

    Sabotage: run two tasks per tick (no recheck between them) and the second task runs
    before GRPH-2 is delegated."""
    pending = [{"task_id": t, "state": "pending", "outcome": ""} for t in ("t1", "t2", "t3")]
    box = FakeBox(_queued(status="planned", pairs=[
        {"vendor": "anthropic", "model": "sonnet", "state": "pending", "tasks": pending}]))
    delegations: list[dict] = []
    cluster_items: list[list[str]] = [[]]
    backlog: list[dict] = []
    events: list[tuple] = []

    def run_task(harness, model, task_id, beat, quick=False):
        events.append(("task", task_id, [d["id"] for d in delegations]))
        if task_id == "t1":
            # Line work appears while a task is running; the running task is not interrupted.
            cluster_items[0] = ["GRPH-2"]
            backlog.append({"id": "GRPH-2", "status": "next", "line_id": "GRPH-L1",
                            "description": "## Acceptance\n- ok\n", "touchpoints": ["b.py"]})
        return "check_green", "", ""

    real_tick = until._bench_request_tick

    def tick(planner, **k):
        return real_tick(box, **{**k, "matrix": MATRIX, "available": lambda h: None,
                                 "run_pair": run_task})

    monkeypatch.setattr(until, "_bench_request_tick", tick)
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, maintenance_line=LINE, clusters=1,
                                   cluster_items=cluster_items, backlog=backlog,
                                   delegations=delegations, sticky_clusters=True,
                                   drop_delegated=True)
    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        line="", limits=until.Limits(max_workers=1, max_children=2))

    tasks = [e for e in events if e[0] == "task"]
    assert [e[1] for e in tasks] == ["t1", "t2", "t3"], events
    # t1 ran on an idle line; the item that appeared during it was built before t2.
    assert tasks[0][2] == [], events
    assert tasks[1][2] == ["GRPH-2"], events
    # The running task finished and posted; nothing was put back to pending.
    assert [p[2] for p in box.posts] == ["t1", "t2", "t3"]
    assert all(t["state"] == "done" for t in box.pairs[0]["tasks"])


# GRPH-2263. A refusal the server repeats on every cycle (reach) held the bench closed for
# hours: `_line_idle_for_bench` read any refused delegation as line work still to do.

REACH = ("GRPH-7 is declared `reach=repo`, and reads like work on a deployed system "
         "(platform-command)")


def _refusing_line(git_repo, tmp_path, scripts, state, monkeypatch, *, items, refuse,
                   request=None):
    """A line drain over `items`, one cluster each, where `delegate` refuses `refuse` on reach.

    Returns the run's result, the bench ticks offered, the delegations made, and the
    `bench_waiting` events logged."""
    ticks: list[dict] = []
    monkeypatch.setattr(until, "_bench_request_tick",
                        lambda planner, **k: ticks.append(k) or False)
    waiting: list[str] = []
    real_emit = until.observe.emit

    def emit(event, *a, **k):
        if event == "bench_waiting":
            waiting.append(str(k.get("detail")))
        return real_emit(event, *a, **k)

    monkeypatch.setattr(until.observe, "emit", emit)
    delegations: list[dict] = []
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, maintenance_line=LINE, clusters=len(items),
                                   cluster_items=[[i] for i in items], delegations=delegations,
                                   sticky_clusters=True,
                                   backlog=[{"id": i, "status": "next", "line_id": "GRPH-L1",
                                             "description": "## Acceptance\n- ok\n",
                                             "touchpoints": [f"{i}.py"]} for i in items])
    real_call = planner.call

    def call(tool, **args):
        if tool == "delegate" and args.get("id") in refuse:
            raise until.ToolFailed("delegate", "conflict", REACH)
        return real_call(tool, **args)

    planner.call = call
    planner.read_bench_request = lambda project_id: request
    result = run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                 api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                 workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
                 line="", limits=until.Limits(max_workers=1, max_children=2))
    return result, ticks, delegations, waiting


def test_a_line_whose_only_ready_item_is_refused_takes_the_bench_request(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """Nothing to build but an item the server refuses, nothing in review, no child: idle.

    Sabotage: restore `not delegate_refused` in `_line_idle_for_bench` and no tick runs."""
    result, ticks, delegations, _w = _refusing_line(
        git_repo, tmp_path, scripts, state, monkeypatch, items=["GRPH-7"], refuse={"GRPH-7"})
    assert delegations == [] and result.spawned == 0, result.as_json()
    assert any(g.startswith("GRPH-7:") for g in result.as_json()["gated"]), result.as_json()
    assert ticks, "a line drain held only by a refused delegation takes the bench request"
    assert {t["line_id"] for t in ticks} == {"GRPH-L1"}


def test_a_refusal_does_not_open_the_bench_while_another_item_is_ready(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """One refused item and one buildable one: the line's work still goes first."""
    queued = {"id": "req-1", "status": "queued"}
    result, ticks, delegations, waiting = _refusing_line(
        git_repo, tmp_path, scripts, state, monkeypatch, items=["GRPH-7", "GRPH-8"],
        refuse={"GRPH-7"}, request=queued)
    # GRPH-8 stays ready on every poll (sticky), so it is rebuilt up to the child cap.
    assert delegations and {d["id"] for d in delegations} == {"GRPH-8"}, delegations
    assert result.spawned >= 1, result.as_json()
    assert ticks == []
    # Logged once per distinct reason, never once per cycle.
    assert waiting, "a skipped tick with a queued request says why"
    assert len(waiting) == len(set(waiting)), waiting
    assert all("req-1" in w for w in waiting), waiting
    assert any(w.endswith("ready work") for w in waiting), waiting


def test_a_ready_item_that_cannot_start_yet_still_keeps_the_bench_closed(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """GRPH-3207. GRPH-7 is ready and held while a live session finishes, so this pass starts
    nothing and hands its seat to a review. The bench does not take that seat: the item
    clears by itself, and the line's work goes first.

    Sabotage: read `need` instead of `wanted` for the bench. The bench request is taken."""
    monkeypatch.setattr(until_delegate, "_session_holder", lambda *_a: object())
    result, ticks, delegations, _w = _refusing_line(
        git_repo, tmp_path, scripts, state, monkeypatch, items=["GRPH-7"], refuse=set())
    assert delegations == [] and result.spawned == 0, result.as_json()
    assert ticks == []


def test_need_past_refusals_drops_only_clusters_wholly_refused():
    class P:
        def __init__(self, clusters):
            self.clusters = clusters

        def call(self, tool, **_):
            assert tool == "collision_clusters"
            return {"clusters": self.clusters}

    refused = [{"item": "GRPH-7", "reason": "bound_seat_refused (reach)"}]
    only = P([{"items": ["GRPH-7"]}])
    assert until._need_past_refusals(only, 1, prd=None, line="", refused=refused) == 0
    mixed = P([{"items": ["GRPH-7"]}, {"items": ["GRPH-8"]}])
    assert until._need_past_refusals(mixed, 2, prd=None, line="", refused=refused) == 1
    shared = P([{"items": ["GRPH-7", "GRPH-8"]}])
    assert until._need_past_refusals(shared, 1, prd=None, line="", refused=refused) == 1
    # No refusal: `need` stands, and the divvy is not read again.
    assert until._need_past_refusals(None, 1, prd=None, line="", refused=[]) == 1


@pytest.mark.parametrize("busy,reason", [
    ({"rows": [{"id": "GRPH-1"}], "need": 1}, "review row"),
    ({"need": 1, "live": [object()]}, "ready work"),
    ({"live": [object()]}, "live child"),
])
def test_bench_wait_names_why(busy, reason):
    assert until._bench_wait_reason(**{"need": 0, "live": [], "rows": [], **busy}) == reason


def test_bench_waiting_is_logged_once_per_reason_and_only_while_a_request_is_open(monkeypatch):
    events: list[str] = []
    monkeypatch.setattr(until.observe, "emit",
                        lambda event, **k: events.append(k["detail"]) if event == "bench_waiting"
                        else None)
    now = [0.0]
    reads: list[str] = []

    class P:
        project_id = "P"
        request: dict | None = None

        def read_bench_request(self, pid):
            reads.append(pid)
            return self.request

    planner = P()
    wait = until._BenchWait(clock=lambda: now[0])
    wait.note(planner, "ready work")
    assert events == [], "no open request, nothing to say"
    planner.request = {"id": "req-1", "status": "queued"}
    wait.note(planner, "ready work")
    assert events == [] and len(reads) == 1, "the read is throttled"
    now[0] += until.BENCH_READ_SECONDS
    for _ in range(5):
        wait.note(planner, "ready work")
    wait.note(planner, "live child")
    wait.note(planner, "live child")
    assert len(events) == 2 and "ready work" in events[0] and "live child" in events[1], events
    planner.request = {"id": "req-1", "status": "done"}
    now[0] += until.BENCH_READ_SECONDS
    wait.note(planner, "review row")
    assert len(events) == 2, "a finished request is not waiting"

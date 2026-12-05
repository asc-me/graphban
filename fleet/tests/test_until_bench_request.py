"""GRPH-2090 — an idle `--line` drain runs the box's bench request (GRPH-P108 D2 to D4)."""
from __future__ import annotations

import json

import httpx
import pytest

from gbfleet import until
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
    """The request routes the drain calls, with the server's settling rule."""

    def __init__(self, request=None, claim_error=None):
        self.request = request
        self.claim_error = claim_error
        self.claims = 0
        self.beats = 0
        self.status = request["status"] if request else None
        self.pairs: list[dict] = list((request or {}).get("pairs") or [])
        self.failure = ""
        self.project_id = "P"

    def claim_bench_request(self, agent_id, *, line_id="", lease_seconds=300):
        self.claims += 1
        if self.claim_error:
            raise self.claim_error
        if self.request is None or self.status != "queued":
            return None
        self.status = "running"
        return {**self.request, "pairs": list(self.pairs)}

    def bench_request_heartbeat(self, request_id, agent_id, *, lease_seconds=300):
        self.beats += 1
        return {}

    def bench_request_progress(self, request_id, agent_id, pairs, *, failure=""):
        index = {(p["vendor"], p["model"]): i for i, p in enumerate(self.pairs)}
        for p in pairs:
            key = (p["vendor"], p["model"])
            if key in index:
                self.pairs[index[key]] = p
            else:
                index[key] = len(self.pairs)
                self.pairs.append(p)
        if failure:
            self.status, self.failure = "failed", failure
        elif self.pairs and all(p["state"] in ("done", "failed", "skipped") for p in self.pairs):
            self.status = "done"
        return {}

    def list_bench_results(self, project_id):
        return []


def _queued(**kw):
    return {"id": "R1", "status": "queued", "pairs": [], **kw}


def test_idle_line_runs_one_bench_per_available_pair_and_skips_the_rest():
    box = FakeBox(_queued())
    ran: list[tuple[str, str]] = []

    def run_pair(harness, model):
        ran.append((harness, model))
        return f"bnb_{model}", ""

    claimed = until._bench_request_tick(
        box, agent_id="A", matrix=MATRIX, server="s", api_key="k", repo=None,
        available=lambda h: None if h == "claude" else "grok is not installed",
        run_pair=run_pair)
    assert claimed is True
    # Two tier-map cells on the available harness run, one pair each, one at a time.
    assert ran == [("claude", "sonnet"), ("claude", "opus")]
    by = {(p["vendor"], p["model"]): p for p in box.pairs}
    assert by[("anthropic", "sonnet")]["baseline_id"] == "bnb_sonnet"
    assert by[("anthropic", "opus")]["state"] == "done"
    skipped = by[("xai", "grok-4")]
    assert skipped["state"] == "skipped" and skipped["skip_reason"] == "grok is not installed"
    assert box.status == "done"


def test_a_failed_pair_is_named_and_does_not_stop_the_others():
    box = FakeBox(_queued())

    def run_pair(harness, model):
        if model == "sonnet":
            return None, "bench run exited 1: boom"
        return "bnb_ok", ""

    until._bench_request_tick(box, agent_id="A", matrix=MATRIX, server="s", api_key="k",
                              repo=None, available=lambda h: None, run_pair=run_pair)
    by = {p["model"]: p for p in box.pairs}
    assert by["sonnet"]["state"] == "failed" and "boom" in by["sonnet"]["failure"]
    assert by["opus"]["state"] == "done"
    assert box.status == "done"


def test_a_reclaimed_request_runs_only_the_unsettled_pairs():
    settled = {"vendor": "anthropic", "model": "sonnet", "state": "done", "baseline_id": "b0",
               "failure": "", "skip_reason": ""}
    box = FakeBox(_queued(pairs=[settled]))
    ran = []
    until._bench_request_tick(
        box, agent_id="A", matrix=MATRIX, server="s", api_key="k", repo=None,
        available=lambda h: None, run_pair=lambda h, m: (ran.append(m) or "b", ""))
    assert "sonnet" not in ran and set(ran) == {"opus", "grok-4"}


def test_a_pair_the_tier_map_no_longer_names_is_skipped_so_the_request_finishes():
    stale = {"vendor": "openai", "model": "gpt-old", "state": "pending", "baseline_id": "",
             "failure": "", "skip_reason": ""}
    box = FakeBox(_queued(pairs=[stale]))
    ran = []
    until._bench_request_tick(
        box, agent_id="A", matrix=MATRIX, server="s", api_key="k", repo=None,
        available=lambda h: None, run_pair=lambda h, m: (ran.append(m) or "b", ""))
    by = {(p["vendor"], p["model"]): p for p in box.pairs}
    old = by[("openai", "gpt-old")]
    assert old["state"] == "skipped" and old["skip_reason"] == request_mod.STALE_REASON
    assert "gpt-old" not in ran
    assert box.status == "done"


def test_a_running_stale_pair_left_by_a_lapsed_lease_is_settled_too():
    stale = {"vendor": "openai", "model": "gpt-old", "state": "running", "baseline_id": "",
             "failure": "", "skip_reason": ""}
    box = FakeBox(_queued(pairs=[stale]))
    until._bench_request_tick(box, agent_id="A", matrix=MATRIX, server="s", api_key="k",
                              repo=None, available=lambda h: None,
                              run_pair=lambda h, m: ("b", ""))
    assert box.status == "done"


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
                              repo=None, available=lambda h: None, run_pair=lambda h, m: ("b", ""))
    assert box.status == "failed" and "tier map" in box.failure


def test_pairs_are_distinct_cheap_and_frontier_cells():
    m = _Matrix(("claude", "cheap", "sonnet", "a"), ("claude", "cheap", "sonnet", "a"),
                ("claude", "other", "x", "a"), ("claude", "frontier", "opus", "a"))
    assert request_mod.pairs_of(m) == [("claude", "sonnet"), ("claude", "opus")]


def test_request_paths_are_permitted_only_for_the_known_acts():
    assert _is_bench_request_act("/api/bench/requests/R1/heartbeat")
    assert _is_bench_request_act("/api/bench/requests/R1/progress")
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
                                 "run_pair": lambda h, m: (f"bnb_{m}", "")})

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
    # Later idle polls offer again and the box answers that nothing is queued.
    assert box.claims == len(offers) and box.status == "done"
    assert {p["model"] for p in box.pairs} == {"sonnet", "opus", "grok-4"}


IDLE = dict(line="", prd=None, need=0, live=[], rows=[], delegate_refused=[])


@pytest.mark.parametrize("busy", [
    {"need": 1},                       # a ready item on the line
    {"rows": [{"id": "GRPH-1"}]},      # an item waiting for review
    {"live": [object()]},              # a live child
    {"delegate_refused": ["GRPH-1"]},  # a refused delegation still being retried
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
        if request.url.path == "/api/bench/requests/claim":
            if not body.get("agent_id"):
                return httpx.Response(422, json={"detail": "agent_id is required"})
            if body.get("line_id") != line:
                return httpx.Response(403, json={
                    "detail": "only a line drain may claim a bench request"})
            if state["status"] != "queued":
                return httpx.Response(200, json={"claimed": False, "request": None})
            state["status"] = "running"
            return httpx.Response(200, json={"claimed": True, "request": _queued(
                status="running")})
        if request.url.path.endswith("/progress"):
            if body.get("failure") or body.get("pairs"):
                state["status"] = "done"
            return httpx.Response(200, json={})
        return httpx.Response(200, json={})

    client = Graphban("http://graphban.invalid", "gbk_test",
                      transport=httpx.MockTransport(handler), project_id="P")
    return client, sent, state


def test_the_claim_body_names_the_line_and_the_server_rule_accepts_it():
    """Sabotage: drop `line_id` from `claim_bench_request`'s body and this is the 403."""
    client, sent, state = _box_with_the_servers_rule()
    claimed = until._bench_request_tick(
        client, agent_id="GRPH-A9", line_id="GRPH-L1", matrix=MATRIX, server="s",
        api_key="k", repo=None, available=lambda h: None, run_pair=lambda h, m: ("b", ""))
    assert claimed is True
    claim = [s for s in sent if s["path"] == "/api/bench/requests/claim"]
    assert claim and claim[0]["agent_id"] == "GRPH-A9" and claim[0]["line_id"] == "GRPH-L1"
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
    monkeypatch.setattr(until, "_BENCH_REFUSALS_LOGGED", set())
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

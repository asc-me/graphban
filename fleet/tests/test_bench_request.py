"""`make_task_runner` reads a task's outcome back from an accumulating baseline (GRPH-2250)."""

from __future__ import annotations

from gbfleet.bench import request as Q


class Store:
    """The box's accumulation, in miniature: posts with `planned` for one pair join its partial row."""

    def __init__(self):
        self.rows: list[dict] = []

    def post(self, body):
        row = next((r for r in self.rows if r["model"] == body["model"]
                    and r["planned"] is not None and len(r["outcomes"]) < r["planned"]), None)
        if row is None or body.get("planned") is None:
            row = {"id": f"bnb_{len(self.rows)}", "model": body["model"], "binary_version": "2.1",
                   "planned": body.get("planned"), "outcomes": []}
            self.rows.insert(0, row)
        fresh = {o["task_id"] for o in body["outcomes"]}
        row["outcomes"] = [o for o in row["outcomes"] if o["task_id"] not in fresh] + body["outcomes"]

    def list(self):
        return [{**r, "outcomes": [dict(o) for o in r["outcomes"]]} for r in self.rows]


def fake_popen(store, script, *, planned=31, argvs=None):
    """A `bench run --task` child: posts the scripted outcome for the task its argv names."""

    class Proc:
        def __init__(self, argv, **kw):
            if argvs is not None:
                argvs.append(list(argv))
            task_id = argv[argv.index("--task") + 1]
            store.post({"model": "sonnet", "planned": planned,
                        "outcomes": [{"task_id": task_id, "outcome": script[task_id],
                                      "wall_seconds": 1.0}]})
            self.returncode = 0

        def poll(self):
            return self.returncode

    return Proc


def runner(store, script, **kw):
    return Q.make_task_runner(server="http://x", project="p", api_key="k", repo=".",
                              list_results=store.list, popen=fake_popen(store, script, **kw),
                              sleep=lambda s: None)


def test_two_task_posts_make_one_partial_row_and_both_outcomes_read_back():
    store = Store()
    run = runner(store, {"t1": "check_green", "t2": "check_red"})
    assert run("claude", "sonnet", "t1", lambda: None) == ("check_green", "", "2.1", "bnb_0")
    assert run("claude", "sonnet", "t2", lambda: None) == ("check_red", "", "2.1", "bnb_0")
    assert len(store.rows) == 1
    assert [o["task_id"] for o in store.rows[0]["outcomes"]] == ["t1", "t2"]
    assert store.rows[0]["planned"] == 31


def test_a_rerun_task_whose_outcome_changed_reads_the_new_one():
    store = Store()
    script = {"t1": "timed_out"}
    run = runner(store, script)
    assert run("claude", "sonnet", "t1", lambda: None)[0] == "timed_out"
    script["t1"] = "check_green"
    assert run("claude", "sonnet", "t1", lambda: None)[0] == "check_green"


def test_a_rerun_that_posts_an_identical_entry_still_reads_it():
    store = Store()
    run = runner(store, {"t1": "check_green"})
    run("claude", "sonnet", "t1", lambda: None)
    assert run("claude", "sonnet", "t1", lambda: None)[0] == "check_green"


def test_a_run_that_posts_nothing_is_harness_error():
    store = Store()

    class Silent:
        def __init__(self, argv, stdout=None, **kw):
            stdout.write("boom\n")
            self.returncode = 1

        def poll(self):
            return self.returncode

    run = Q.make_task_runner(server="http://x", project="p", api_key="k", repo=".",
                             list_results=store.list, popen=Silent, sleep=lambda s: None)
    outcome, detail, _v, baseline_id = run("claude", "sonnet", "t1", lambda: None)
    assert outcome == "harness_error" and "exited 1: boom" in detail
    assert baseline_id == ""


def test_a_quick_task_runs_bench_run_with_quick_and_a_full_one_without():
    store, argvs = Store(), []
    run = runner(store, {"t1": "check_green", "t2": "check_green"}, argvs=argvs)
    run("claude", "sonnet", "t1", lambda: None, quick=True)
    run("claude", "sonnet", "t2", lambda: None)
    assert "--quick" in argvs[0] and "--quick" not in argvs[1]


def test_a_repo_row_adopted_quick_is_a_quick_task_and_any_other_row_is_not():
    """`bench run --quick` keeps only quick tasks, so a repo row must carry its marker through
    (GRPH-2256). Sabotage: drop `quick=` from `task_from_row` and the first assert fails."""
    from gbfleet.bench import run as run_mod

    row = {"id": "r1", "kind": "build", "base_sha": "abc", "check": {"command": "pytest"}}
    assert run_mod.task_from_row({**row, "quick": True}).quick is True
    assert run_mod.task_from_row({**row, "quick": False}).quick is False
    assert run_mod.task_from_row(row).quick is False


# GRPH-2264. A seatless `until --line` drain passes the server's line gate (`_line_drain`) on
# a progress post only by naming its line. The box below is the real client over a transport
# that holds that rule for claim-task AND progress, so the plan post is what is tested.

import json  # noqa: E402

import httpx  # noqa: E402

from gbfleet.client import Graphban, ObservationRefused  # noqa: E402


class _Matrix:
    def __init__(self):
        class _Row:
            harness, tier, model, vendor = "claude", "cheap", "sonnet", "anthropic"
        self.rows = (_Row(),)
        self.path = None


GATE = "only a line drain may claim a bench request: name the line this drain drives as line_id"


def _line_gated_box(line="GRPH-L1"):
    sent: list[dict] = []
    state = {"status": "queued", "pairs": []}

    def view():
        return {"id": "R1", "status": state["status"], "suite": "full", "pairs": state["pairs"]}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        path = request.url.path
        sent.append({"path": path, **body})
        gated = path.endswith("/claim-task") or (
            path.endswith("/progress") and state["status"] == "queued")
        if gated and body.get("line_id") != line:
            return httpx.Response(403, json={"detail": GATE})
        if path.endswith("/claim-task"):
            for p in state["pairs"]:
                for t in p["tasks"]:
                    if t["state"] == "pending":
                        t["state"], state["status"] = "running", "running"
                        return httpx.Response(200, json={
                            "claimed": True, "request": view(),
                            "pair": {"vendor": p["vendor"], "model": p["model"]},
                            "task": {"task_id": t["task_id"]}})
            return httpx.Response(200, json={"claimed": False, "request": view()})
        if path.endswith("/progress"):
            for p in body.get("pairs") or []:
                state["pairs"].append({**p, "tasks": [{"task_id": i, "state": "pending"}
                                                      for i in p.get("tasks") or []]})
            if state["pairs"]:
                state["status"] = "planned"
        return httpx.Response(200, json={})

    client = Graphban("http://graphban.invalid", "gbk_test",
                      transport=httpx.MockTransport(handler), project_id="P")
    return client, sent, state


def _run(client, line_id, ran):
    return Q.run_next_task(
        agent_id="GRPH-A9", client=client, matrix=_Matrix(), line_id=line_id,
        available=lambda h: None, task_ids=lambda quick: ["t1", "t2"],
        run_task=lambda h, m, t, beat, quick=False: ran.append(t) or ("check_green", "", "1"))


def test_a_line_drain_plans_the_queued_request_then_claims_and_runs_its_first_task():
    """Sabotage: drop `line_id` from `bench_request_progress`'s body and the plan is the 403."""
    client, sent, state = _line_gated_box()
    ran: list[str] = []
    assert _run(client, "GRPH-L1", ran) is True
    progress = [s for s in sent if s["path"].endswith("/progress")]
    assert progress and all(s["line_id"] == "GRPH-L1" for s in progress)
    assert [p["model"] for p in state["pairs"]] == ["sonnet"]
    assert ran == ["t1"]
    assert any(s["path"].endswith("/outcome") and s["task_id"] == "t1" for s in sent)


def test_a_drain_with_no_line_is_refused_and_posts_no_outcome_nor_a_plan():
    client, sent, state = _line_gated_box()
    ran: list[str] = []
    try:
        claimed = _run(client, "", ran)
    except ObservationRefused as exc:
        assert "403" in str(exc) or "line drain" in str(exc)
    else:
        assert claimed is False
    assert ran == [] and state["status"] == "queued" and state["pairs"] == []
    assert not any(s["path"].endswith("/outcome") for s in sent)


# GRPH-2265. gbagent refuses to run without --turns/--window; a bench task for a gbagent pair
# must carry them, a pair with none known is skipped at plan time, and a refused run records
# its stderr rather than the plan's last stdout line.

from gbfleet.adapters import Tuning  # noqa: E402


def test_a_gbagent_pair_with_tuning_runs_bench_run_with_turns_and_window():
    """Sabotage: drop `--turns`/`--window` from the runner's argv and this fails."""
    store, argvs = Store(), []
    run = Q.make_task_runner(server="http://x", project="p", api_key="k", repo=".",
                             list_results=store.list,
                             popen=fake_popen(store, {"t1": "check_green"}, argvs=argvs),
                             sleep=lambda s: None,
                             tuning_for=lambda h: Tuning(turns="40", window="65536"))
    run("gbagent", "sonnet", "t1", lambda: None)
    argv = argvs[0]
    assert argv[argv.index("--turns") + 1] == "40"
    assert argv[argv.index("--window") + 1] == "65536"


def test_a_pair_without_tuning_passes_no_tuning_flags():
    store, argvs = Store(), []
    run = runner(store, {"t1": "check_green"}, argvs=argvs)
    run("claude", "sonnet", "t1", lambda: None)
    assert "--turns" not in argvs[0] and "--window" not in argvs[0]


class _GbagentMatrix:
    def __init__(self):
        class _Row:
            harness, tier, model, vendor = "gbagent", "cheap", "qwen3-coder:30b", "gbagent"
        self.rows = (_Row(),)
        self.path = None


class _PlanClient:
    def __init__(self):
        self.posts: list[list[dict]] = []

    def bench_request_progress(self, rid, agent_id, pairs, failure=None, line_id=""):
        self.posts.append(pairs)


def test_a_gbagent_pair_with_no_tuning_is_planned_skipped_with_the_refusal():
    client = _PlanClient()
    Q.plan_request({"id": "R1", "pairs": []}, agent_id="A", client=client,
                   matrix=_GbagentMatrix(), task_ids=["t1"], available=lambda h: None)
    skipped = [p for post in client.posts for p in post if p["state"] == "skipped"]
    assert len(skipped) == 1
    assert "--turns" in skipped[0]["skip_reason"] and "--window" in skipped[0]["skip_reason"]


def test_a_gbagent_pair_with_tuning_is_planned_pending_not_skipped():
    client = _PlanClient()
    Q.plan_request({"id": "R1", "pairs": []}, agent_id="A", client=client,
                   matrix=_GbagentMatrix(), task_ids=["t1"], available=lambda h: None,
                   tuning_for=lambda h: Tuning(turns="40", window="65536"))
    states = [p["state"] for post in client.posts for p in post]
    assert states == ["pending"]


def test_a_refused_run_records_its_stderr_not_the_plan_line():
    """Sabotage: merge stderr into stdout and keep the last line, and this fails."""
    store = Store()

    class Refused:
        def __init__(self, argv, stdout=None, stderr=None, **kw):
            stderr.write("gbfleet bench run: gbagent needs --turns and --window\n")
            stdout.write("estimated spend ~60000 tokens over 1 task(s)\n")
            self.returncode = 2

        def poll(self):
            return self.returncode

    run = Q.make_task_runner(server="http://x", project="p", api_key="k", repo=".",
                             list_results=store.list, popen=Refused, sleep=lambda s: None)
    outcome, detail, _v, _b = run("gbagent", "sonnet", "t1", lambda: None)
    assert outcome == "harness_error"
    assert detail == "bench run exited 2: gbfleet bench run: gbagent needs --turns and --window"


# GRPH-2269. The record a task posted into reaches the outcome post, so the pair names it.

def test_the_record_a_task_posted_into_reaches_the_outcome_post():
    """Sabotage: drop `baseline_id=` from run_next_task's `bench_task_outcome` call and the
    outcome post names no record."""
    client, sent, _state = _line_gated_box()
    store = Store()
    run = runner(store, {"t1": "check_green", "t2": "check_green"})
    assert Q.run_next_task(agent_id="GRPH-A9", client=client, matrix=_Matrix(),
                           line_id="GRPH-L1", available=lambda h: None,
                           task_ids=lambda quick: ["t1", "t2"], run_task=run) is True
    posted = [s for s in sent if s["path"].endswith("/outcome")]
    assert [(s["task_id"], s["baseline_id"]) for s in posted] == [("t1", store.rows[0]["id"])]


def test_a_task_whose_run_posted_nothing_sends_no_record():
    client, sent, _state = _line_gated_box()
    assert Q.run_next_task(
        agent_id="GRPH-A9", client=client, matrix=_Matrix(), line_id="GRPH-L1",
        available=lambda h: None, task_ids=lambda quick: ["t1"],
        run_task=lambda h, m, t, beat, quick=False: ("harness_error", "boom", "", "")) is True
    posted = [s for s in sent if s["path"].endswith("/outcome")]
    assert posted and "baseline_id" not in posted[0]


# GRPH-2277. A plumbing outcome's reason reaches the request's task row as its detail.

WHY = "codex exec: not signed in (run `codex login`)"


def test_a_never_registered_task_posts_its_reason_as_the_task_detail():
    """Sabotage: post `detail=""` from run_next_task and the reason is gone."""
    client, sent, _state = _line_gated_box()
    assert Q.run_next_task(
        agent_id="GRPH-A9", client=client, matrix=_Matrix(), line_id="GRPH-L1",
        available=lambda h: None, task_ids=lambda quick: ["t1"],
        run_task=lambda h, m, t, beat, quick=False: ("never_registered", WHY, "", "bnb_1")) is True
    posted = [s for s in sent if s["path"].endswith("/outcome")]
    assert [(s["outcome"], s["detail"]) for s in posted] == [("never_registered", WHY)]


def test_the_runner_reads_a_never_registered_reason_off_the_run_it_posted():
    """`bench run` posts the outcome without its detail and prints `task: outcome (detail)`.

    Sabotage: return "" as the detail of a posted entry (the pre-GRPH-2277 runner) and this fails.
    """
    store = Store()

    class Unregistered:
        def __init__(self, argv, stdout=None, stderr=None, **kw):
            task_id = argv[argv.index("--task") + 1]
            store.post({"model": "sonnet", "planned": 3,
                        "outcomes": [{"task_id": task_id, "outcome": "never_registered"}]})
            stdout.write("estimated spend ~60000 tokens over 1 task(s)\n")
            stdout.write(f"{task_id}: never_registered ({WHY})\n")
            stdout.write("posted 1 outcome(s) for codex:sonnet\n")
            stderr.write("gbfleet bench run: every task came back as plumbing\n")
            self.returncode = 1

        def poll(self):
            return self.returncode

    run = Q.make_task_runner(server="http://x", project="p", api_key="k", repo=".",
                             list_results=store.list, popen=Unregistered, sleep=lambda s: None)
    assert run("codex", "sonnet", "t1", lambda: None) == ("never_registered", WHY, "2.1", "bnb_0")


def test_a_result_line_without_a_detail_is_no_detail():
    assert Q.result_detail("t1: check_green\nposted 1 outcome(s)\n", "t1", "check_green") == ""
    assert Q.result_detail("t10: never_registered (x)\n", "t1", "never_registered") == ""
    assert Q.result_detail("t1: never_registered (line one\nline two)\n", "t1",
                           "never_registered") == "line one"


# GRPH-2278. A pair whose adapter lists its models and not this one could never run here: it is
# skipped at plan time with `check_model`'s own refusal, the one `bench run` exits 2 on, rather
# than run task by task into harness_error. The fake adapter below is the real `check_model`
# over a scripted listing, so a `check_model` that accepts every model fails the skip test.

import sys  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

from gbfleet import adapters as adapters_mod  # noqa: E402

OFFERED = frozenset({"gemini-4-hydrogen-high", "gemini-4-hydrogen-low"})


class _ListingAdapter:
    """An agy whose binary is on PATH and whose model listing is scripted."""

    name = "agy"

    def __init__(self, known):
        self.binary = sys.executable
        self.known = known
        self.asked: list[Path] = []

    def known_models(self, binary):
        self.asked.append(binary)
        return self.known

    def check_tuning(self, tuning):
        pass


class _AgyMatrix:
    def __init__(self, model):
        class _Row:
            harness, tier, vendor = "agy", "frontier", "google"
        _Row.model = model
        self.rows = (_Row(),)
        self.path = None


class _Box:
    """A bench request box: a skipped pair has no task left to claim."""

    def __init__(self):
        self.pairs: list[dict] = []
        self.posts: list[list[dict]] = []

    def claim_bench_task(self, agent_id, line_id="", lease_seconds=0):
        req = {"id": "R1", "suite": "full", "pairs": list(self.pairs)}
        for p in self.pairs:
            if p["state"] == "pending" and p["tasks"]:
                return {"claimed": True, "request": req, "pair": p,
                        "task": {"task_id": p["tasks"].pop(0)}}
        return {"claimed": False, "request": req}

    def bench_request_progress(self, rid, agent_id, pairs, failure=None, line_id=""):
        self.posts.append(pairs)
        for p in pairs:
            have = next((q for q in self.pairs if (q["vendor"], q["model"])
                         == (p["vendor"], p["model"])), None)
            if have is None:
                self.pairs.append({**p, "tasks": list(p.get("tasks") or [])})
            else:
                have.update({k: v for k, v in p.items() if k != "tasks"})

    def bench_task_outcome(self, *a, **kw):
        pass


def _drain(monkeypatch, known, model):
    adapter = _ListingAdapter(known)
    monkeypatch.setitem(adapters_mod.ADAPTERS, "agy", adapter)
    box, ran = _Box(), []
    claimed = Q.run_next_task(
        agent_id="A", client=box, matrix=_AgyMatrix(model), line_id="L",
        available=lambda h: None, task_ids=lambda quick: ["t1", "t2", "t3"],
        run_task=lambda h, m, t, beat, quick=False: ran.append(t) or ("check_green", "", "1"))
    return box, ran, claimed, adapter


def test_a_model_the_adapter_does_not_list_is_skipped_at_plan_and_no_task_runs(monkeypatch):
    """Sabotage: make `check_model` accept every model and the pair is run, not skipped."""
    box, ran, claimed, adapter = _drain(monkeypatch, OFFERED, "gemini-3.8-flash-high")
    assert ran == [] and claimed is False
    (pair,) = box.pairs
    assert pair["state"] == "skipped"
    reason = pair["skip_reason"]
    assert "does not list a model named 'gemini-3.8-flash-high'" in reason
    assert "gemini-4-hydrogen-high" in reason and "gemini-4-hydrogen-low" in reason
    assert adapter.asked


def test_the_plan_skip_is_the_refusal_resolve_raises(monkeypatch):
    """One check, two callers: the skip reason is exactly what `resolve` refuses with."""
    adapter = _ListingAdapter(OFFERED)
    monkeypatch.setitem(adapters_mod.ADAPTERS, "agy", adapter)
    found = Path(sys.executable)
    with pytest.raises(adapters_mod.ModelUnsupported) as exc:
        adapters_mod.check_model("agy", adapter, found, "gemini-3.8-flash-high")
    assert Q.model_refusal("agy", "gemini-3.8-flash-high") == str(exc.value)


def test_a_model_the_adapter_lists_is_planned_and_run(monkeypatch):
    box, ran, claimed, _ = _drain(monkeypatch, OFFERED, "gemini-4-hydrogen-high")
    assert claimed is True and ran == ["t1"]
    assert [p["state"] for p in box.pairs] == ["pending"]


@pytest.mark.parametrize("known", [None, frozenset()])
def test_an_adapter_that_cannot_list_its_models_is_not_skipped_on_that_ground(monkeypatch, known):
    box, ran, claimed, adapter = _drain(monkeypatch, known, "gemini-3.8-flash-high")
    assert adapter.asked
    assert claimed is True and ran == ["t1"]
    assert [p["state"] for p in box.pairs] == ["pending"]


def test_a_listing_that_cannot_be_run_refuses_nothing(monkeypatch):
    adapter = _ListingAdapter(OFFERED)

    def broken(binary):
        raise adapters_mod.AdapterUnavailable("could not run models")

    adapter.known_models = broken
    monkeypatch.setitem(adapters_mod.ADAPTERS, "agy", adapter)
    assert Q.model_refusal("agy", "gemini-3.8-flash-high") is None


# GRPH-2279. No test here asks a real harness: the GRPH-2278 refusal is stubbed out.
def _no_refusal(harness, model):
    return None




class _InventoryClient(_PlanClient):
    project_id = "P"

    def __init__(self, refuse=False):
        super().__init__()
        self.inventory: list[dict] = []
        self.refuse = refuse

    def post_model_inventory(self, **payload):
        if self.refuse:
            raise Q.ObservationRefused("box down")
        self.inventory.append(payload)
        return {}


def _plan(client, listing_for):
    Q.plan_request({"id": "R1", "pairs": []}, agent_id="A", client=client, matrix=_Matrix(),
                   task_ids=["t1"], available=lambda h: None, models=_no_refusal,
                   listing_for=listing_for)


def test_a_bench_run_posts_the_harness_listing_before_planning():
    """GRPH-2279: the listing is posted, from the harness just asked, before the plan."""
    client = _InventoryClient()
    order: list[str] = []
    orig = client.bench_request_progress
    client.bench_request_progress = lambda *a, **k: (order.append("plan"), orig(*a, **k))
    post = client.post_model_inventory
    client.post_model_inventory = lambda **p: (order.append("inventory"), post(**p))[1]
    _plan(client, lambda h: ("1.2", frozenset({"gemini-4-hydrogen-high"})))
    assert order[0] == "inventory"
    (row,) = client.inventory
    assert row["harness"] == "claude" and row["models"] == ["gemini-4-hydrogen-high"]
    assert row["binary_version"] == "1.2" and row["asked_at"] and row["machine"]


def test_a_harness_that_cannot_be_asked_is_posted_unknown_not_empty():
    client = _InventoryClient()
    _plan(client, lambda h: ("1.2", None))
    assert client.inventory[0]["models"] is None
    client = _InventoryClient()
    _plan(client, lambda h: ("1.2", frozenset()))
    assert client.inventory[0]["models"] == []


def test_a_post_the_box_refuses_does_not_stop_the_plan():
    client = _InventoryClient(refuse=True)
    _plan(client, lambda h: ("1.2", frozenset({"m"})))
    assert [p["state"] for post in client.posts for p in post] == ["pending"]


class _HydrogenMatrix:
    def __init__(self):
        class _Row:
            harness, tier, model, vendor = "agy", "frontier", "gemini-4-hydrogen-high", "google"
        self.rows = (_Row(),)
        self.path = None


def test_a_bench_run_posts_agys_own_listing_through_its_adapter(monkeypatch):
    """GRPH-2279 acceptance: a fake agy adapter whose known_models returns the hydrogen set is
    asked through the real listing path, and its row reaches the box before the plan."""
    from pathlib import Path

    import gbfleet.adapters as adapters

    class _FakeAgy:
        def known_models(self, binary):
            return frozenset({"gemini-4-hydrogen-high"})

    monkeypatch.setattr(adapters, "resolve", lambda name, **k: adapters.Resolved(
        adapter=_FakeAgy(), binary=Path("/bin/agy"), version="1.4.0"))
    client = _InventoryClient()
    order: list[str] = []
    orig = client.bench_request_progress
    client.bench_request_progress = lambda *a, **k: (order.append("plan"), orig(*a, **k))
    post = client.post_model_inventory
    client.post_model_inventory = lambda **p: (order.append("inventory"), post(**p))[1]
    Q.plan_request({"id": "R1", "pairs": []}, agent_id="A", client=client, matrix=_HydrogenMatrix(),
                   task_ids=["t1"], available=lambda h: None, models=_no_refusal,
                   listing_for=Q.default_listing)
    assert order[0] == "inventory"
    (row,) = client.inventory
    assert row["harness"] == "agy" and row["models"] == ["gemini-4-hydrogen-high"]
    assert row["machine"] and row["binary_version"] == "1.4.0"


_GONE_CELL = {
    "harness": "agy", "tier": "frontier", "effective_model": "gemini-3.8-flash-high",
    "availability": {"status": "unavailable", "machine": "mac1", "asked_at": "2026-12-06T10:00Z",
                     "offered": ["gemini-4-hydrogen-low", "gemini-4-hydrogen-high"]},
}


class _TierMapBox(_Box):
    project_id = "P"

    def __init__(self, cells):
        super().__init__()
        self.cells = cells

    def get_tier_map(self, project_id):
        return {"cells": self.cells}


def test_a_pair_the_box_shows_unavailable_is_planned_skipped_with_what_is_offered():
    """Sabotage: drop the `gone` lookup in plan_request and the pair is planned pending."""
    box = _TierMapBox([_GONE_CELL])
    Q.plan_request({"id": "R1", "pairs": []}, agent_id="A", client=box,
                   matrix=_AgyMatrix("gemini-3.8-flash-high"), task_ids=["t1", "t2", "t3"],
                   available=lambda h: None)
    states = [p["state"] for post in box.posts for p in post]
    assert states == ["skipped"]
    (pair,) = box.pairs
    assert pair["state"] == "skipped"
    assert "gemini-3.8-flash-high" in pair["skip_reason"]
    assert "gemini-4-hydrogen-high" in pair["skip_reason"] and "mac1" in pair["skip_reason"]
    assert box.claim_bench_task("A")["claimed"] is False


def test_an_ok_cell_is_not_skipped_by_the_box_listing():
    cell = {**_GONE_CELL, "availability": {"status": "ok"}}
    box = _TierMapBox([cell])
    Q.plan_request({"id": "R1", "pairs": []}, agent_id="A", client=box,
                   matrix=_AgyMatrix("gemini-3.8-flash-high"), task_ids=["t1"],
                   available=lambda h: None, models=lambda h, m: None)
    assert [p["state"] for post in box.posts for p in post] == ["pending"]


def test_an_unreadable_tier_map_leaves_the_plan_to_the_local_checks():
    class Lost(_TierMapBox):
        def get_tier_map(self, project_id):
            raise Q.ObservationRefused("down")

    assert Q.box_unavailable(Lost([]), "P") == {}


def test_a_failed_tier_map_read_is_logged_not_silent(monkeypatch):
    """Sabotage: drop the emit in box_unavailable and nothing says the check was off."""
    class Lost(_TierMapBox):
        def get_tier_map(self, project_id):
            raise Q.ObservationRefused("HTTP 401")

    seen = []
    monkeypatch.setattr(Q.observe, "emit", lambda event, **kw: seen.append((event, kw)))
    assert Q.box_unavailable(Lost([]), "P") == {}
    assert seen and seen[0][0] == "tier_map_unread" and "401" in seen[0][1]["detail"]


def test_the_request_names_the_project_the_tier_map_is_read_for():
    asked = []

    class Box(_TierMapBox):
        project_id = ""

        def get_tier_map(self, project_id):
            asked.append(project_id)
            return {"cells": [_GONE_CELL]}

    box = Box([])
    Q.plan_request({"id": "R1", "project_id": "PX", "pairs": []}, agent_id="A", client=box,
                   matrix=_AgyMatrix("gemini-3.8-flash-high"), task_ids=["t1"],
                   available=lambda h: None)
    assert asked == ["PX"]
    assert [p["state"] for post in box.posts for p in post] == ["skipped"]

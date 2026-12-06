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
    assert run("claude", "sonnet", "t1", lambda: None) == ("check_green", "", "2.1")
    assert run("claude", "sonnet", "t2", lambda: None) == ("check_red", "", "2.1")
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
    outcome, detail, _v = run("claude", "sonnet", "t1", lambda: None)
    assert outcome == "harness_error" and "exited 1: boom" in detail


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

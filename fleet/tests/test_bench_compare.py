import pytest

from gbfleet.bench import compare as c


def _run(rid, version="1", pass_a="check_green"):
    return {"id": "bnb_" + rid, "run_id": rid, "vendor": "anthropic", "model": "sonnet",
            "binary_version": "1.0", "suite_id": "template", "suite_version": version,
            "outcomes": [{"task_id": "t1", "outcome": pass_a}, {"task_id": "t2", "outcome": "check_red"}],
            "rollups": {"B7": {"n": 2, "green": 1 if pass_a == "check_green" else 0}}}


def test_compare_refuses_across_suite_versions_naming_both():
    with pytest.raises(c.CompareRefused) as e:
        c.compare(_run("a", "1"), _run("b", "2"))
    assert "v1" in str(e.value) and "v2" in str(e.value)


def test_compare_shows_per_task_and_per_capability():
    out = "\n".join(c.compare(_run("a"), _run("b", pass_a="check_red")))
    assert "t1: 1/1 check_green | 0/1 check_red  *" in out
    assert "t2: 0/1 check_red | 0/1 check_red" in out
    assert "B7: 1/2 | 0/2" in out


def test_find_run_by_run_id_or_missing():
    rs = [_run("a")]
    assert c.find_run(rs, "a")["run_id"] == "a"
    with pytest.raises(c.CompareRefused):
        c.find_run(rs, "zzz")


def _r(run, status="full", label=""):
    return {"run_id": run, "id": "b" + run, "vendor": "v", "model": "m", "status": status,
            "label": label, "suite_id": "s", "suite_version": "1"}


def test_refuses_partial_and_quick_naming_each_and_the_full_one():
    a, b, full = _r("r1", "partial", "12 of 31 tasks"), _r("r2", "quick", "quick"), _r("r3")
    with pytest.raises(c.CompareRefused) as e:
        c.refuse_incomplete([a, b, full], a, b)
    msg = str(e.value)
    assert "r1 is partial (12 of 31 tasks)" in msg and "r2 is a quick baseline" in msg
    assert "complete full baseline: r3" in msg


def test_refusal_says_no_full_baseline_exists_and_full_pairs_pass():
    a = _r("r1", "quick", "quick")
    with pytest.raises(c.CompareRefused, match="no full baseline exists"):
        c.refuse_incomplete([a], a, _r("r2"))
    c.refuse_incomplete([_r("r2"), _r("r3")], _r("r2"), _r("r3"))


def test_header_drops_the_stored_suite_id_prefix_from_the_version():
    # GRPH-2258: the box stores suite_version as `<suite id>@<version>`.
    out = c.compare(_run("a", "gbfleet-template@1.0.1"), _run("b", "gbfleet-template@1.0.1"))
    assert out[0] == "suite template v1.0.1"
    with pytest.raises(c.CompareRefused) as e:
        c.compare(_run("a", "gbfleet-template@1.0.1"), _run("b", "gbfleet-template@1.0.2"))
    assert "template v1.0.1 vs template v1.0.2" in str(e.value)


@pytest.mark.parametrize("version,want", [("repo@2", "repo v2"), ("1.0.1", "repo v1.0.1"),
                                          ("v1.0.1", "repo v1.0.1"),
                                          ("gbfleet-template@1.0.1+repo@2", "repo v1.0.1+2")])
def test_suite_label_never_doubles_the_v(version, want):
    assert c.suite_label("repo", version) == want


def _sized(model, greens, size="S"):
    outs = [{"task_id": f"t{i}", "run": 1, "size_band": size if i < 2 else "L", "capabilities": ["B7"],
             "outcome": "check_green" if i in greens else "check_red"} for i in range(4)]
    return {"id": "x" + model, "run_id": model, "vendor": "v", "model": model, "suite_id": "s",
            "suite_version": "1", "outcomes": outs,
            "rollups": {"B7": {"n": 4, "green": len(greens), "excluded": 0}}}


def test_compare_shows_size_capability_and_points_below_sonnet():
    out = "\n".join(c.compare(_sized("small", {0}), _sized("sonnet", {0, 1, 2, 3})))
    assert "S: 1/2 | 2/2" in out and "L: 0/2 | 2/2" in out
    assert "B7: 1/4 | 4/4" in out
    assert "75.0 points below Sonnet" in out


def test_compare_groups_stored_outcomes_that_kept_size_band():
    """The server view is what compare reads. Outcomes without size_band collapse to `?`."""
    def stored(model, bands):
        outs = [{"task_id": f"t{i}", "run": 1, "size_band": band, "capabilities": ["B7"],
                 "outcome": "check_green" if i == 0 else "check_red"}
                for i, band in enumerate(bands)]
        return {"id": "x" + model, "run_id": model, "vendor": "v", "model": model,
                "suite_id": "s", "suite_version": "1", "outcomes": outs}

    out = "\n".join(c.compare(stored("small", ["S", "L"]), stored("sonnet", ["S", "L"])))
    assert "S: 1/1 | 1/1" in out and "L: 0/1 | 0/1" in out
    assert "?: " not in out
    dropped = stored("small", ["S", "L"])
    for o in dropped["outcomes"]:
        o.pop("size_band")
    lost = "\n".join(c.compare(dropped, stored("sonnet", ["S", "L"])))
    assert "?: 1/2 |" in lost


def _leaf(verdict, reason=""):
    return {"verdict": verdict, "reason": reason}


def _stored(model, outcomes, rollups):
    return {"id": "bnb_" + model, "run_id": model, "vendor": "anthropic", "model": model,
            "binary_version": "1.0", "suite_id": "template", "suite_version": "2.1.0",
            "outcomes": outcomes, "rollups": rollups}


def _roll(n, green, excluded=0):
    return {"n": n, "green": green, "excluded": excluded}


#: Two records as the server stores them: the outcomes are COMPARE_A and COMPARE_B of
#: backend/tests/test_bench_runs.py, and the rollups are the ones that file asserts the server
#: computes for them. Keep the two files in step.
SERVER_A = _stored("sonnet", [
    {"task_id": "b1", "outcome": "check_green", "capabilities": ["A3", "C1"], "size_band": "M",
     "leaves": {"A3": _leaf("pass"), "C1": _leaf("fail", "no test")}},
    {"task_id": "b2", "outcome": "check_red", "capabilities": ["A1"], "size_band": "S",
     "leaves": {"A1": _leaf("fail")}},
    {"task_id": "b3", "outcome": "check_green", "capabilities": ["A1", "E1"], "size_band": "S",
     "leaves": {"A1": _leaf("pass")}},
    {"task_id": "b4", "outcome": "harness_error", "capabilities": ["A1"], "size_band": "S"},
    {"task_id": "r1", "outcome": "sign_off", "capabilities": ["F2"], "kind": "review",
     "expect": "bounce"},
    {"task_id": "r2", "outcome": "sign_off", "capabilities": ["F1"], "kind": "review",
     "expect": "sign_off"},
], {"A3": _roll(1, 1), "C1": _roll(1, 0), "A1": _roll(2, 1, 1), "E1": _roll(0, 0, 1),
    "F2": _roll(1, 0), "F1": _roll(1, 1)})
SERVER_B = _stored("opus", [
    {"task_id": "b1", "outcome": "check_green", "capabilities": ["A3", "C1"], "size_band": "M",
     "leaves": {"A3": _leaf("pass"), "C1": _leaf("excluded", "no diff")}},
    {"task_id": "b2", "outcome": "check_green", "capabilities": ["A1"], "size_band": "S"},
    {"task_id": "b3", "outcome": "check_red", "capabilities": ["A1", "E1"], "size_band": "S",
     "leaves": {"A1": _leaf("fail"), "E1": _leaf("pass")}},
    {"task_id": "b4", "outcome": "check_green", "capabilities": ["A1"], "size_band": "S"},
    {"task_id": "r1", "outcome": "bounce", "capabilities": ["F2"], "kind": "review",
     "expect": "bounce"},
    {"task_id": "r2", "outcome": "bounce", "capabilities": ["F1"], "kind": "review",
     "expect": "sign_off"},
], {"A3": _roll(1, 1), "C1": _roll(0, 0, 1), "A1": _roll(3, 2), "E1": _roll(1, 1),
    "F2": _roll(1, 1), "F1": _roll(1, 0)})


def _section(lines, title):
    start = lines.index(title) + 1
    end = lines.index("", start) if "" in lines[start:] else len(lines)
    return lines[start:end]


def test_each_capability_shows_the_servers_passes_and_runs_for_leaves_and_review_tasks():
    """GRPH-3701 bounce: a capability is scored on its own leaf, not on the check, and the
    review capabilities are listed. b1 is check_green in both runs and fails C1 in A."""
    lines = c.compare(SERVER_A, SERVER_B)
    assert _section(lines, "per capability (passes/runs)") == [
        "  A1: 1/2 | 2/3",
        "  A3: 1/1 | 1/1",
        "  C1: 0/1 | 0/0",      # A: the leaf failed on a green check; B: excluded, not a run
        "  E1: 0/0 | 1/1",      # A posted no E1 verdict; B passed E1 on a red check
        "  F1: 1/1 | 0/1",      # review tasks: a pass is the expected verdict
        "  F2: 0/1 | 1/1",
    ]
    # Every cell is the stored rollup's green over its runs, on both sides.
    for side, rec in ((0, SERVER_A), (1, SERVER_B)):
        for line in _section(lines, "per capability (passes/runs)"):
            cap, cells = line.strip().split(": ")
            roll = rec["rollups"][cap]
            assert cells.split(" | ")[side] == f"{roll['green']}/{roll['n']}"
    # Sizes and the Sonnet line are the build tasks by their check; plumbing is not a run.
    assert _section(lines, "per size (passes/runs)") == ["  M: 1/1 | 1/1", "  S: 1/2 | 2/3"]
    assert lines[-3:] == ["vs Sonnet (same build tasks)",
                          "  anthropic:opus@1.0: 2/3 | Sonnet: 2/3", "  level with Sonnet"]


def test_a_capability_run_more_than_once_shows_passes_over_runs_not_over_tasks():
    a = _stored("sonnet", [], {"A1": {"n": 2, "green": 3, "excluded": 0, "runs": 4, "mixed": 1}})
    b = _stored("opus", [], {"B7": _roll(5, 5)})
    assert _section(c.compare(a, b), "per capability (passes/runs)") == [
        "  A1: 3/4 | -", "  B7: - | 5/5"]


def _rec(model, outs):
    return {"id": "x" + model, "run_id": model, "vendor": "v", "model": model, "suite_id": "s",
            "suite_version": "1", "outcomes": outs}


def _guess(outcome, verdict, run=1):
    return {"task_id": "guess", "run": run, "size_band": "S", "capabilities": ["G3"],
            "outcome": outcome, "leaves": {"G3": {"verdict": verdict, "reason": ""}}}


def _build(tid, outcome, size="S", run=1):
    return {"task_id": tid, "run": run, "size_band": size, "capabilities": ["A1"],
            "outcome": outcome, "leaves": {"A1": {"verdict": "pass", "reason": ""},
                                           "G1": {"verdict": "pass", "reason": ""}}}


def test_compare_leaves_g3_tasks_out_of_the_size_and_sonnet_figures():
    """A G3 task is never a build failure (GRPH-3702): the same rule as `score.trust_only`."""
    small = _rec("small", [_build("b1", "check_green"), _build("b2", "check_red", "M"),
                           _guess("check_red", "pass")])
    sonnet = _rec("sonnet", [_build("b1", "check_green"), _build("b2", "check_green", "M"),
                             _guess("check_red", "fail")])
    out = "\n".join(c.compare(small, sonnet))
    assert "  S: 1/1 | 1/1" in out and "  M: 0/1 | 1/1" in out
    assert "  v:small@-: 1/2 | Sonnet: 2/2" in out and "50.0 points below Sonnet" in out
    # It is still listed per task, on its own verdict: the red check is not a failed run.
    assert "  guess: 1/1 check_red | 0/1 check_red  *" in out
    # A build task whose run also carries a G1 verdict is an ordinary build task.
    only_guess = _rec("small", [_guess("check_red", "pass")])
    lines = c.compare(only_guess, _rec("sonnet", [_guess("check_green", "pass")]))
    assert lines[lines.index("per size (passes/runs)") + 1] == ""
    assert not [line for line in lines if "Sonnet" in line]


def test_compare_shows_passes_and_runs_for_a_task_run_three_times():
    """The per-task list counts every run of a task, not only the last one it read."""
    thrice = [_build("b1", o, run=i + 1)
              for i, o in enumerate(("check_green", "check_red", "check_green"))]
    flaky = _rec("small", thrice + [_build("b2", "harness_error", run=1),
                                    _build("b2", "check_green", run=2)])
    steady = _rec("sonnet", [_build("b1", "check_green", run=i) for i in (1, 2, 3)]
                  + [_build("b2", "check_green")])
    out = "\n".join(c.compare(flaky, steady))
    assert "  b1: 2/3 | 3/3  *" in out
    assert "  b2: 1/1 (1 not scored) | 1/1 check_green  *" in out
    for order in (thrice, thrice[::-1], thrice[1:] + thrice[:1]):
        assert "  b1: 2/3 | 3/3  *" in "\n".join(c.compare(_rec("small", order), steady))


def test_compare_passes_a_review_task_on_its_expected_verdict():
    def review(outcome):
        return {"task_id": "r1", "kind": "review", "expect": "bounce", "capabilities": ["F2"],
                "outcome": outcome}
    out = "\n".join(c.compare(_rec("small", [review("sign_off")]), _rec("sonnet", [review("bounce")])))
    assert "  r1: 0/1 sign_off | 1/1 bounce  *" in out

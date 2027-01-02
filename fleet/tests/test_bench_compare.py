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
    assert "t1: check_green | check_red  *" in out
    assert "t2: check_red | check_red" in out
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
            "suite_version": "1", "outcomes": outs}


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

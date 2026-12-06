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

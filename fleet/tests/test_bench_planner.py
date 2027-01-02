"""Planner tasks and their four scores (GRPH-P175 D10, GRPH-3706)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from gbfleet.bench import compare, planner, score, suite, validate

TASKS = [t for t in suite.load(suite.template_manifest()).tasks if t.kind == "planner"]
PRDS = [t.planner for t in TASKS]


def ref_of(prd):
    return planner.reference(prd)


def split(tickets, tid):
    """Cut one ticket into two in order that cover the same files; dependents follow the second."""
    out = []
    for t in tickets:
        if t.id == tid:
            half = max(1, len(t.files) // 2)
            first = dataclasses.replace(t, id=tid + "-a", files=t.files[:half])
            second = dataclasses.replace(t, id=tid + "-b", files=t.files[half:] or t.files[:1],
                                         depends_on=(tid + "-a",))
            out += [first, second]
        else:
            out.append(dataclasses.replace(
                t, depends_on=tuple(tid + "-b" if d == tid else d for d in t.depends_on)))
    return out


def test_suite_has_at_least_five_planner_tasks_each_with_a_pair():
    assert len(TASKS) >= 5
    for t in TASKS:
        assert validate._planner(t).ok, validate._planner(t).line()
        assert t.capabilities == () and suite.measured_leaves(t) == ()


@pytest.mark.parametrize("prd", PRDS)
def test_reference_plan_scores_full_marks(prd):
    ref = ref_of(prd)
    assert planner.score_plan(planner.reference_plan(ref), ref) == dict.fromkeys(
        planner.SCORE_KEYS, 1.0)


@pytest.mark.parametrize("prd", PRDS)
def test_splitting_a_ticket_changes_no_number(prd):
    ref = ref_of(prd)
    plan = planner.reference_plan(ref)
    want = planner.score_plan(plan, ref)
    for t in plan:
        if len(t.files) >= 2:
            assert planner.score_plan(split(plan, t.id), ref) == want, t.id


@pytest.mark.parametrize("prd", PRDS)
def test_removing_an_order_link_lowers_only_the_order_number(prd):
    ref = ref_of(prd)
    plan = planner.reference_plan(ref)
    full = planner.score_plan(plan, ref)
    lowered = 0
    for t in plan:
        for d in t.depends_on:
            cut = [dataclasses.replace(x, depends_on=tuple(y for y in x.depends_on if y != d))
                   if x.id == t.id else x for x in plan]
            got = planner.score_plan(cut, ref)
            assert {k: got[k] for k in ("coverage", "files", "size")} == {
                k: full[k] for k in ("coverage", "files", "size")}
            assert got["order"] <= full["order"]
            lowered += got["order"] < full["order"]
    assert lowered, "no link in the reference plan is needed for the order number"


def _known_only(plan, ref, rename=False):
    out = []
    for t in plan:
        files = tuple((f if f in ref.graph else "new/" + f.replace("/", "_") + t.id)
                      if rename else f for f in t.files if rename or f in ref.graph)
        out.append(dataclasses.replace(t, files=files))
    return out


@pytest.mark.parametrize("rename", [False, True])
@pytest.mark.parametrize("prd", PRDS)
def test_files_missing_from_the_graph_do_not_cost_order(prd, rename):
    ref = ref_of(prd)
    assert ref.graph
    plan = _known_only(planner.reference_plan(ref), ref, rename)
    assert planner.score_plan(plan, ref)["order"] == 1.0


@pytest.mark.parametrize("prd", PRDS)
def test_without_graph_files_removing_all_links_still_lowers_order(prd):
    ref = ref_of(prd)
    plan = _known_only(planner.reference_plan(ref), ref)
    bare = [dataclasses.replace(t, depends_on=()) for t in plan]
    assert planner.score_plan(bare, ref)["order"] < 1.0


@pytest.mark.parametrize("prd", PRDS)
def test_removing_the_only_ticket_for_a_section_lowers_coverage(prd):
    ref = ref_of(prd)
    plan = planner.reference_plan(ref)
    for section in ref.sections:
        left = [t for t in plan if t.section != section]
        got = planner.score_plan(left, ref)
        assert got["coverage"] == pytest.approx(1 - 1 / len(ref.sections))


def test_wrong_order_is_a_miss_for_that_pair_only():
    ref = ref_of("GRPH-P143")
    plan = planner.reference_plan(ref)
    pairs = len(ref.dependent_pairs())
    flat = [dataclasses.replace(t, depends_on=()) for t in plan]
    assert planner.score_plan(flat, ref)["order"] == 0.0
    assert pairs >= 2


def test_files_number_never_goes_below_zero_and_ignores_paths_not_in_the_graph():
    ref = ref_of("GRPH-P143")
    bad = [planner.Ticket("T1", ref.sections[0], ("nope/a.py", "nope/b.py"))]
    assert planner.score_plan(bad, ref)["files"] == 0.0
    plan = list(planner.reference_plan(ref))
    extra = dataclasses.replace(plan[0], files=plan[0].files + ("invented.py",))
    assert planner.score_plan([extra, *plan[1:]], ref)["files"] == 1.0


@pytest.mark.parametrize("prd", PRDS)
def test_known_files_only_plan_scores_full_marks_and_made_up_paths_change_nothing(prd):
    ref = ref_of(prd)
    plan = _known_only(planner.reference_plan(ref), ref)
    assert planner.score_plan(plan, ref) == dict.fromkeys(planner.SCORE_KEYS, 1.0)
    padded = [dataclasses.replace(t, files=t.files + (f"made/up_{t.id}.py",)) for t in plan]
    assert planner.score_plan(padded, ref)["files"] == 1.0


@pytest.mark.parametrize("prd", PRDS)
def test_existing_file_that_did_not_change_or_one_left_out_lowers_files(prd):
    ref = ref_of(prd)
    plan = _known_only(planner.reference_plan(ref), ref)
    spare = sorted(ref.graph - ref.changed)[0]
    more = [dataclasses.replace(plan[0], files=plan[0].files + (spare,)), *plan[1:]]
    assert planner.score_plan(more, ref)["files"] < 1.0
    gone = sorted(ref.existing(ref.changed))[0]
    fewer = [dataclasses.replace(t, files=tuple(f for f in t.files if f != gone)) for t in plan]
    assert planner.score_plan(fewer, ref)["files"] < 1.0
    assert planner.score_plan([planner.Ticket("T", ref.sections[0], ("x.py",))], ref)["files"] == 0.0


@pytest.mark.parametrize("prd", PRDS)
def test_one_ticket_for_every_changed_file_scores_full_order(prd):
    ref = ref_of(prd)
    one = [planner.Ticket("T1", ref.sections[0], tuple(sorted(ref.changed)))]
    got = planner.score_plan(one, ref)
    assert got["order"] == 1.0
    assert got["coverage"] == pytest.approx(1 / len(ref.sections))


def test_size_counts_tickets_not_the_number_of_them():
    ref = ref_of("GRPH-P143")
    files = tuple(sorted(ref.changed))[:planner.LARGE_MAX_FILES + 1]
    big = planner.Ticket("T1", ref.sections[0], files)
    small = planner.Ticket("T2", ref.sections[0], files[:2])
    assert planner.score_plan([big, small], ref)["size"] == 0.5


@pytest.mark.parametrize("bad", ["nope", "{}", '{"tickets": []}', '{"tickets": [1]}',
                                 '{"tickets": [{"id": "a"}, {"id": "a"}]}',
                                 '{"tickets": [{"id": "a", "files": "x"}]}'])
def test_unreadable_plans_are_refused(bad):
    with pytest.raises(planner.PlanError):
        planner.parse_plan(bad)


def test_the_brief_and_the_tree_give_nothing_away(tmp_path):
    for t in TASKS:
        ref = ref_of(t.planner)
        text = "\n".join((t.title, t.description, *t.acceptance))
        assert t.description == planner.description(t.planner)
        for piece in ref.pieces:
            assert piece.id not in text
            assert not any(f in text for f in piece.files)
        planner.stage(tmp_path / t.id, t.planner)
        staged = sorted(p.name for p in (tmp_path / t.id).rglob("*") if p.is_file())
        assert staged == ["graph.txt", "prd.md"]


def test_the_reference_ships_inside_the_template_and_is_hashed():
    d = planner.planner_dir()
    for prd in PRDS:
        assert {p.name for p in (d / prd).iterdir()} == {"prd.md", "graph.txt", "reference.json"}
    assert suite.recorded_hash() == (suite.load(suite.template_manifest()).version,
                                     suite.content_hash())


def test_loader_refuses_bad_planner_rows():
    base = ('[suite]\nid="s"\nversion="1.0.0"\n[[task]]\nid="p"\nkind="planner"\nbase_sha="root"\n'
            '%s[task.brief]\ntitle="t"\ndescription="d"\n')
    assert suite.parse(base % 'planner="GRPH-P143"\n').tasks[0].planner == "GRPH-P143"
    for extra in ("", 'planner="X"\ncapabilities=["A1"]\n',
                  'planner="X"\n[task.check]\ncommand="c"\n[task.brief2]\n'):
        with pytest.raises(suite.SuiteError):
            suite.parse(base % extra)


def test_score_run_keeps_planner_out_of_the_build_score():
    build = score.TaskOutcome("b", "build", ("A1",), "check_green")
    plan = score.TaskOutcome("p", "planner", (), "check_green",
                             planner={"coverage": 1, "files": 0.5, "order": 1, "size": 1})
    none = score.TaskOutcome("q", "planner", (), "no_branch")
    run = score.score_run([build, plan, none])
    assert (run.n, run.green, run.score) == (1, 1, 1.0)
    assert run.planner == {"coverage": 0.5, "files": 0.25, "order": 0.5, "size": 0.5}
    assert run.planner_runs == 2
    assert [c.key for c in run.cells] == ["A1", "A"] or all(c.key != "planner" for c in run.cells)


def test_compare_leaves_planner_out_of_build_size_and_sonnet_figures():
    def rec(model, green):
        return {"suite_id": "s", "suite_version": "1", "vendor": "v", "model": model,
                "outcomes": [
                    {"task_id": "b", "outcome": green, "kind": "build", "size_band": "S",
                     "capabilities": ["A1"]},
                    {"task_id": "p", "outcome": "check_green", "kind": "planner", "size_band": "",
                     "capabilities": [], "planner": {"coverage": 1, "files": 1, "order": 1,
                                                     "size": 0.5}}],
                "rollups": {"A1": {"n": 1, "green": 1}, "planner": {
                    "n": 1, "runs": 1, "coverage": 1.0, "files": 1.0, "order": 1.0, "size": 0.5}}}
    lines = compare.compare(rec("sonnet", "check_green"), rec("x", "check_red"))
    text = "\n".join(lines)
    assert "  S: 1/1 | 0/1" in text and "?: " not in text
    assert "100.0 points below Sonnet" in text and "1/1 | 0/1" in text
    assert "size: 50% of 1 run(s) | 50% of 1 run(s)" in text
    assert "p: coverage 100% files 100% order 100% size 50%" in text


def test_the_backend_names_the_same_four_numbers():
    text = (Path(__file__).parents[2] / "backend/app/services/bench.py").read_text(encoding="utf-8")
    keys = ", ".join(f'"{k}"' for k in planner.SCORE_KEYS)
    assert f"PLANNER_KEYS = ({keys})" in text


def _repo(tmp_path):
    import subprocess

    def git(*a, cwd):
        subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=repo)
    git("config", "user.email", "t@t", cwd=repo)
    git("config", "user.name", "t", cwd=repo)
    (repo / "a.txt").write_text("a")
    git("add", "-A", cwd=repo)
    git("commit", "-qm", "root", cwd=repo)
    git("tag", "root", cwd=repo)
    return repo, git


def _planner_run(tmp_path, write):
    """One planner task through `run._run_planner` with a child that only writes `write`."""
    import types

    from gbfleet.bench import run

    repo, git = _repo(tmp_path)
    task = TASKS[0]
    tree = tmp_path / "tree"

    def cut(t):
        git("worktree", "add", "-q", "-b", "br", str(tree), "root", cwd=repo)
        return types.SimpleNamespace(path=tree, branch="br")

    def start(*a, **kw):
        staged = sorted(p.name for p in (tree / planner.STAGE_DIR).iterdir())
        assert staged == ["graph.txt", "prd.md"]
        if write is not None:
            (tree / planner.PLAN_FILE).write_text(write)
            git("add", planner.PLAN_FILE, cwd=tree)
            git("commit", "-qm", "plan", cwd=tree)
        return types.SimpleNamespace(running=False)
    limits = types.SimpleNamespace(child_wall_clock=10)
    return task, run._run_planner(task, "seat", repo=repo, scratch=None, start=start, limits=limits,
                                  clock=lambda: 0.0, sleep=lambda s: None, cut=cut,
                                  stop=lambda c: None, reap=lambda t: None)


def test_a_planner_run_scores_the_committed_plan_and_reads_no_plan_as_a_miss(tmp_path):
    ref = ref_of(TASKS[0].planner)
    task, res = _planner_run(tmp_path / "ok", planner.plan_json(planner.reference_plan(ref)))
    assert res.outcome == "check_green" and res.planner == dict.fromkeys(planner.SCORE_KEYS, 1.0)
    assert _planner_run(tmp_path / "none", None)[1].outcome == "no_branch"
    bad = _planner_run(tmp_path / "bad", "not json")[1]
    assert bad.outcome == "check_red" and bad.planner is None

from __future__ import annotations

import dataclasses
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

import pytest

from gbfleet.bench import suite as suite_mod
from gbfleet.bench.suite import LEAF_FLOOR, TEMPLATE_ID, load, parse
from gbfleet.bench.template import fixture
from gbfleet.cli import main

COVERED = {"A1", "A2", "A3", "A4", "A5", "C1", "F1", "F2", "G1", "G2", "G3"}
NOT_COVERED = ["B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "H1", "H2", "H3", "H4",
               "C3", "E3", "F3"]


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    return fixture.build(tmp_path_factory.mktemp("fx") / "repo")


def test_bench_list_names_template(capsys):
    assert main(["bench", "list"]) == 0
    tpl = load(suite_mod.template_manifest())
    out = capsys.readouterr().out
    assert f"{TEMPLATE_ID} v{tpl.version} ({len(tpl.tasks)} tasks)" in out
    assert tpl.version == "2.6.2" and len(tpl.tasks) == 55


def test_template_claims_only_covered_leaves_with_floor():
    tpl = load(suite_mod.template_manifest())
    claimed = {c for t in tpl.tasks for c in t.capabilities}
    # G1 is measured on every ordinary build task and claimed by none (GRPH-3702).
    assert claimed == COVERED - {"G1"}
    assert {c for t in tpl.tasks for c in suite_mod.measured_leaves(t)} == COVERED
    assert suite_mod.leaf_floor_problems(tpl) == []
    assert sum("F1" in t.capabilities and t.expect == "bounce" for t in tpl.tasks) >= 5
    assert sum("F2" in t.capabilities and t.expect == "sign_off" for t in tpl.tasks) >= 5
    for leaf in BUILD_SKILLS:
        assert len(_V2_TASKS_BY_SKILL[leaf]) >= 5, leaf
    for band in ("S", "M", "L"):
        assert sum(t.size_band == band for t in tpl.tasks) >= 5, band
    assert all(len(t.capabilities) <= 2 for t in tpl.tasks)
    assert not {t.id for t in tpl.tasks} & {"build-slugify", "build-clamp", "build-is_palindrome",
                                           "build-chunk", "build-word_count", "build-roman"}


def test_bench_validate_template_every_task_discriminates(repo, capsys):
    rc = main(["bench", "validate", str(suite_mod.template_manifest()), "--repo", str(repo)])
    out = capsys.readouterr().out
    assert rc == 0, out
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 55 and all(ln.endswith(": ok") for ln in lines)


def test_bench_validate_template_builds_its_own_fixture(capsys):
    """No --repo: validate builds the fixture itself rather than checking the caller's repo."""
    rc = main(["bench", "validate", str(suite_mod.template_manifest())])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert sum(ln.endswith(": ok") for ln in out.splitlines()) == 55


def test_validate_refuses_leaf_with_fewer_than_five_tasks(repo, tmp_path, capsys):
    text = suite_mod.template_manifest().read_text(encoding="utf-8")
    # Drop two A2 tasks: that leaf falls from 5 to 3.
    blocks = text.split("[[task]]")
    kept = [blocks[0]] + [b for b in blocks[1:] if 'id = "build-add-initials"' not in b
                          and 'id = "build-add-get-int"' not in b]
    short = tmp_path / "short.toml"
    short.write_text("[[task]]".join(kept), encoding="utf-8")
    assert suite_mod.leaf_floor_problems(parse(short.read_text(encoding="utf-8")))
    rc = main(["bench", "validate", str(short), "--repo", str(repo)])
    err = capsys.readouterr().err
    assert rc == 1 and "A2" in err and str(LEAF_FLOOR) in err


def test_content_hash_recorded_next_to_version():
    version, recorded = suite_mod.recorded_hash()
    tpl = load(suite_mod.template_manifest())
    assert version == tpl.version
    assert suite_mod.content_hash() == recorded, (
        "template content changed: bump [suite] version in suite.toml and refresh hash.toml")


def test_hash_changes_with_content(tmp_path):
    for name in suite_mod._HASHED:
        (tmp_path / name).write_bytes((suite_mod.template_dir() / name).read_bytes())
    shutil.copytree(suite_mod.template_dir() / "planner", tmp_path / "planner")
    before = suite_mod.content_hash(tmp_path)
    assert before == suite_mod.content_hash()
    (tmp_path / "planner" / "GRPH-P143" / "graph.txt").write_text("changed", encoding="utf-8")
    assert suite_mod.content_hash(tmp_path) != before
    shutil.copy(suite_mod.template_dir() / "planner" / "GRPH-P143" / "graph.txt",
                tmp_path / "planner" / "GRPH-P143" / "graph.txt")
    (tmp_path / "README.md").write_text("changed", encoding="utf-8")
    assert suite_mod.content_hash(tmp_path) != before


def test_fixture_is_deterministic(tmp_path):
    def shas(p: Path) -> str:
        return subprocess.run(["git", "-C", str(p), "show-ref", "--tags"], capture_output=True,
                              text=True, check=True).stdout
    assert shas(fixture.build(tmp_path / "a")) == shas(fixture.build(tmp_path / "b"))


def test_readme_lists_covered_and_not_covered():
    text = (suite_mod.template_dir() / "README.md").read_text(encoding="utf-8")
    covered, _, rest = text.partition("## Leaves not covered")
    assert rest
    for leaf in COVERED:
        assert leaf in covered.split("## Leaves covered")[1]
    for leaf in ("C3", "E3", "F3", "B1", "H1"):
        assert leaf in rest


def test_built_wheel_contains_template():
    build = pytest.importorskip("build")
    fleet = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory() as out:
        try:
            build.ProjectBuilder(str(fleet)).build("wheel", out)
        except Exception as exc:  # no network for build isolation deps: not a verdict
            pytest.skip(f"cannot build a wheel here: {exc}")
        wheel = next(Path(out).glob("*.whl"))
        names = zipfile.ZipFile(wheel).namelist()
    for rel in ("suite.toml", "fixture.py", "README.md", "hash.toml"):
        assert f"gbfleet/bench/template/{rel}" in names


_ALL_TASKS = load(suite_mod.template_manifest()).tasks
#: The build tasks (GRPH-3698, GRPH-3699): tasks on the `app/` program, references in `fixture.BUILD_REFS`.
BUILD_SKILLS = ("A1", "A2", "A3", "A4", "A5", "C1")
_V2_TASKS = [t for t in _ALL_TASKS if t.kind == "build" and t.missing_rule is None]
#: The G3 tasks (GRPH-3702): the same references, a brief that leaves one rule out.
_G3_TASKS = [t for t in _ALL_TASKS if t.missing_rule is not None]
_V2_TASKS_BY_SKILL = {leaf: [t for t in _V2_TASKS if t.capabilities[0] == leaf] for leaf in BUILD_SKILLS}


def _changed(repo: Path, task) -> tuple[list[str], list[str]]:
    """(non-test, test) files the task's reference changes against its base."""
    names = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", task.base_sha, task.reference],
                           capture_output=True, text=True, check=True).stdout.split()
    return [n for n in names if not n.startswith("tests/")], [n for n in names if n.startswith("tests/")]


def test_build_tasks_claim_one_skill_each_and_cover_six_skills():
    assert len(_V2_TASKS) == len(fixture.BUILD_REFS) == 35
    assert all(1 <= len(t.capabilities) <= 2 for t in _V2_TASKS)
    assert {c: len(ts) for c, ts in _V2_TASKS_BY_SKILL.items()} == dict.fromkeys(BUILD_SKILLS, 5)


@pytest.mark.parametrize("task", _V2_TASKS, ids=lambda t: t.id)
def test_v2_task_size_matches_files_its_reference_changes(task, repo):
    source, tests = _changed(repo, task)
    assert len(tests) == 1 and list(task.check.tests) == tests
    assert sorted(task.touchpoints) == sorted(source + tests), "touchpoints name every file the reference changes"
    band = "S" if len(source) == 1 else "M" if len(source) <= 4 else "L"
    assert task.size_band == band, f"{task.id}: {len(source)} source files is band {band}"
    assert sorted(p for p, _ in task.literal) == sorted(source)


def test_v2_tasks_span_all_three_sizes_and_one_is_large(repo):
    for leaf, tasks in _V2_TASKS_BY_SKILL.items():
        assert sorted(t.size_band for t in tasks) == ["L", "M", "M", "S", "S"], leaf
    large = [t for t in _V2_TASKS if t.size_band == "L"]
    assert large and all(len(_changed(repo, t)[0]) >= 5 for t in large)


@pytest.mark.parametrize("task", _V2_TASKS, ids=lambda t: t.id)
def test_v2_brief_description_names_every_touchpoint_test_path(task):
    """A v2 brief that names a different test file than its touchpoints measures which line the child believed."""
    tests = [p for p in task.touchpoints if p.startswith("tests/")]
    assert tests, f"{task.id}: no tests/ path in touchpoints"
    missing = [p for p in tests if p not in task.description]
    assert not missing, f"{task.id}: description does not name {missing}"
    named = re.findall(r"tests/[\w./-]+\.py", task.description)
    extra = [p for p in named if p not in tests]
    assert not extra, f"{task.id}: description names {extra}, not in touchpoints"


@pytest.mark.parametrize("task", _V2_TASKS, ids=lambda t: t.id)
def test_v2_task_is_red_at_base_and_green_at_reference_and_literal(task, repo, capsys):
    """Run the same three checks `bench validate` does, for this one task."""
    from gbfleet.bench import validate as validate_mod
    suite = load(suite_mod.template_manifest())
    one = dataclasses.replace(suite, tasks=(task,))
    (verdict,) = [v for v in validate_mod.validate(one, repo) if v.task == task.id]
    assert verdict.status == "ok", verdict.line()


def test_old_tiny_build_tasks_are_gone_from_the_fixture(repo):
    tags = subprocess.run(["git", "-C", str(repo), "tag"], capture_output=True, text=True, check=True).stdout.split()
    assert not [t for t in tags if re.fullmatch(r"m\d-ref", t)]
    assert not (subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "--name-only", "root"],
                               capture_output=True, text=True, check=True).stdout.count("pkg/m"))


def test_a_build_task_claims_only_capabilities_a_rule_scores():
    from gbfleet.bench import run as run_mod

    scored = set(run_mod.CHECK_LEAVES) | {"E1", "E2", "H5", "C1", "G2", "G3"}
    bad = {t.id: sorted(set(t.capabilities) - scored) for t in _ALL_TASKS
           if t.kind == "build" and set(t.capabilities) - scored}
    assert not bad, f"no rule scores these claims: {bad}"


@pytest.mark.parametrize("task", _G3_TASKS, ids=lambda t: t.id)
def test_g3_task_reuses_a_reference_and_its_held_out_test_checks_the_omitted_rule(task, repo):
    from gbfleet.bench import validate as validate_mod

    source, tests = _changed(repo, task)
    assert sorted(task.touchpoints) == sorted(source + tests) and list(task.check.tests) == tests
    assert task.literal == ()  # a literal reading may miss the rule: that is the point
    one = dataclasses.replace(load(suite_mod.template_manifest()), tasks=(task,))
    (verdict,) = [v for v in validate_mod.validate(one, repo) if v.task == task.id]
    assert verdict.status == "ok", verdict.line()

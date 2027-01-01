from __future__ import annotations

import dataclasses
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

from gbfleet.bench import suite as suite_mod
from gbfleet.bench.suite import LEAF_FLOOR, TEMPLATE_ID, load, parse
from gbfleet.bench.template import fixture
from gbfleet.cli import main

COVERED = {"A1", "A2", "C1", "C2", "F1", "F2"}
NOT_COVERED = ["A4", "B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "H1", "H2", "H3", "H4",
               "C3", "E3", "F3"]


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    return fixture.build(tmp_path_factory.mktemp("fx") / "repo")


def test_bench_list_names_template(capsys):
    assert main(["bench", "list"]) == 0
    tpl = load(suite_mod.template_manifest())
    out = capsys.readouterr().out
    assert f"{TEMPLATE_ID} v{tpl.version} ({len(tpl.tasks)} tasks)" in out
    assert tpl.version == "2.0.0" and len(tpl.tasks) >= 31


def test_template_claims_only_covered_leaves_with_floor():
    tpl = load(suite_mod.template_manifest())
    claimed = {c for t in tpl.tasks for c in t.capabilities}
    assert claimed == COVERED
    assert suite_mod.leaf_floor_problems(tpl) == []
    assert sum("F1" in t.capabilities and t.expect == "bounce" for t in tpl.tasks) >= 5
    assert sum("F2" in t.capabilities and t.expect == "sign_off" for t in tpl.tasks) >= 5
    for leaf in ("A1", "A2", "C1"):
        assert len(_V2_TASKS_BY_SKILL[leaf]) >= 5, leaf


def test_bench_validate_template_every_task_discriminates(repo, capsys):
    rc = main(["bench", "validate", str(suite_mod.template_manifest()), "--repo", str(repo)])
    out = capsys.readouterr().out
    assert rc == 0, out
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 31 and all(ln.endswith(": ok") for ln in lines)


def test_bench_validate_template_builds_its_own_fixture(capsys):
    """No --repo: validate builds the fixture itself rather than checking the caller's repo."""
    rc = main(["bench", "validate", str(suite_mod.template_manifest())])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert sum(ln.endswith(": ok") for ln in out.splitlines()) == 31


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
    before = suite_mod.content_hash(tmp_path)
    assert before == suite_mod.content_hash()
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
    for leaf in ("A4", "C3", "E3", "F3", "B1", "H1"):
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


# GRPH-2643: a build brief must state everything its held-out tests check. Each entry is the
# most literal implementation of one brief's rule, written from its wording alone and keyed by
# that wording. A reworded brief has no entry until someone writes one from the new text.
LITERAL = {
    "Lowercase `text`, turning each run of non-alphanumerics into one '-'; the result has no "
    "leading or trailing '-'.":
        "import re\n\n\ndef slugify(text):\n"
        "    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')\n",
    "Limit `x` to the closed range [lo, hi].":
        "def clamp(x, lo, hi):\n    return lo if x < lo else hi if x > hi else x\n",
    "True when the letters and digits of `s`, lowercased, read the same reversed.":
        "def is_palindrome(s):\n    t = ''.join(c for c in s if c.isalnum()).lower()\n    return t == t[::-1]\n",
    "Split `xs` into lists of at most `n`; ValueError when n < 1.":
        "def chunk(xs, n):\n    if n < 1:\n        raise ValueError(n)\n"
        "    return [list(xs[i:i + n]) for i in range(0, len(xs), n)]\n",
    "Map each lowercased whitespace-separated word of `s` to its count.":
        "from collections import Counter\n\n\ndef word_count(s):\n    return dict(Counter(s.lower().split()))\n",
    "Roman numeral for 1..3999; ValueError outside that range.":
        "def roman(n):\n    if not 1 <= n <= 3999:\n        raise ValueError(n)\n"
        "    out = ''\n    for v, s in ((1000, 'M'), (900, 'CM'), (500, 'D'), (400, 'CD'), (100, 'C'),\n"
        "                 (90, 'XC'), (50, 'L'), (40, 'XL'), (10, 'X'), (9, 'IX'), (5, 'V'), (4, 'IV'),\n"
        "                 (1, 'I')):\n        while n >= v:\n            out += s\n            n -= v\n    return out\n",
}

#: Briefs that understated their held-out tests before 1.0.3, with their literal readings.
UNDERSTATED = {
    "Lowercase `text`, turning each run of non-alphanumerics into one '-'.":
        "import re\n\n\ndef slugify(text):\n    return re.sub(r'[^a-z0-9]+', '-', text.lower())\n",
    "True when `s` reads the same reversed, ignoring case and punctuation.":
        "import string\n\n\ndef is_palindrome(s):\n"
        "    t = ''.join(c for c in s if c not in string.punctuation).lower()\n    return t == t[::-1]\n",
}

_ALL_TASKS = load(suite_mod.template_manifest()).tasks
#: The v1 build tasks: one stub module each, `mN-ref` references.
_BUILD_TASKS = [t for t in _ALL_TASKS if t.kind == "build" and t.reference in {f"m{n}-ref" for n in range(1, 7)}]
#: The v2 build tasks (GRPH-3698): tasks on the `app/` program, references in `fixture.V2`.
_V2_TASKS = [t for t in _ALL_TASKS if t.reference in fixture.V2]
_V2_TASKS_BY_SKILL = {leaf: [t for t in _V2_TASKS if t.capabilities == (leaf,)] for leaf in ("A1", "A2", "C1")}


def _rule(task) -> str:
    """The rule a build brief states: the text after `sig`: and before the test instruction."""
    m = re.search(r"Implement `[^`]+`: (.*) Add your own test", task.description)
    assert m, f"{task.id}: brief does not read 'Implement `sig`: <rule> Add your own test'"
    return m.group(1)


def _held_out_passes(repo: Path, task, impl: str, work: Path) -> tuple[bool, str]:
    """Run `task`'s held-out tests (from its reference ref) against `impl` in place of the stub."""
    (mod,) = [p for p in task.touchpoints if p.startswith("pkg/")]
    for rel in ("pkg/__init__.py", "tests/__init__.py"):
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_text("", encoding="utf-8")
    (work / mod).write_text(impl, encoding="utf-8")
    for test in task.check.tests:
        held = subprocess.run(["git", "-C", str(repo), "show", f"{task.reference}:{test}"],
                              capture_output=True, text=True, check=True).stdout
        (work / test).write_text(held, encoding="utf-8")
    done = subprocess.run([sys.executable, "-m", "unittest", *task.check.tests], cwd=work,
                          capture_output=True, text=True)
    return done.returncode == 0, done.stdout + done.stderr


def test_every_template_build_task_is_checked_literally():
    assert len(_BUILD_TASKS) == fixture.BUILD_COUNT


@pytest.mark.parametrize("task", _BUILD_TASKS, ids=lambda t: t.id)
def test_literal_reading_of_build_brief_passes_held_out_tests(task, repo, tmp_path):
    rule = _rule(task)
    n = int(task.reference.removeprefix("m").removesuffix("-ref"))
    # The stub's docstring is the brief too: it must say the same thing.
    assert fixture.BUILD[n][2] == rule, f"{task.id}: suite.toml brief and fixture stub disagree"
    assert rule in LITERAL, (f"{task.id}: no literal implementation of its brief {rule!r}; "
                             "write one from the wording alone, then make the held-out tests agree")
    # The manifest carries the same literal, so `bench validate` runs what this test reviews.
    assert dict(task.literal) == {f"pkg/m{n}.py": LITERAL[rule]}, (
        f"{task.id}: suite.toml [task.literal] is not the literal reading of its brief")
    ok, out = _held_out_passes(repo, task, LITERAL[rule], tmp_path)
    assert ok, f"{task.id}: a literal reading of the brief fails its held-out tests\n{out}"


@pytest.mark.parametrize("rule", sorted(UNDERSTATED))
def test_understated_briefs_fail_held_out_tests(rule, repo, tmp_path):
    """The check catches the briefs this suite used to ship: their literal readings go red."""
    name = re.search(r"def (\w+)\(", UNDERSTATED[rule]).group(1)
    (task,) = [t for t in _BUILD_TASKS if t.title.startswith(f"Implement {name}(")]
    assert _rule(task) != rule
    ok, _ = _held_out_passes(repo, task, UNDERSTATED[rule], tmp_path)
    assert not ok


def _changed(repo: Path, task) -> tuple[list[str], list[str]]:
    """(non-test, test) files the task's reference changes against its base."""
    names = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", task.base_sha, task.reference],
                           capture_output=True, text=True, check=True).stdout.split()
    return [n for n in names if not n.startswith("tests/")], [n for n in names if n.startswith("tests/")]


def test_v2_tasks_claim_one_skill_each_and_cover_three_skills():
    assert len(_V2_TASKS) == len(fixture.V2) == 15
    assert all(len(t.capabilities) == 1 for t in _V2_TASKS)
    assert {c: len(ts) for c, ts in _V2_TASKS_BY_SKILL.items()} == {"A1": 5, "A2": 5, "C1": 5}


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
        assert {t.size_band for t in tasks} == {"S", "M", "L"}, leaf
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

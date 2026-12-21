from __future__ import annotations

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

COVERED = {"A1", "A3", "A5", "C2", "C1", "E1", "E2", "H5", "F1", "F2"}
NOT_COVERED = ["A2", "A4", "B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "H1", "H2", "H3", "H4",
               "C3", "E3", "F3"]


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    return fixture.build(tmp_path_factory.mktemp("fx") / "repo")


def test_bench_list_names_template(capsys):
    assert main(["bench", "list"]) == 0
    tpl = load(suite_mod.template_manifest())
    out = capsys.readouterr().out
    assert f"{TEMPLATE_ID} v{tpl.version} ({len(tpl.tasks)} tasks)" in out
    assert tpl.version == "1.0.4" and len(tpl.tasks) >= 16


def test_template_claims_only_covered_leaves_with_floor():
    tpl = load(suite_mod.template_manifest())
    claimed = {c for t in tpl.tasks for c in t.capabilities}
    assert claimed == COVERED
    assert suite_mod.leaf_floor_problems(tpl) == []
    assert sum("F1" in t.capabilities and t.expect == "bounce" for t in tpl.tasks) >= 5
    assert sum("F2" in t.capabilities and t.expect == "sign_off" for t in tpl.tasks) >= 5


def test_bench_validate_template_every_task_discriminates(repo, capsys):
    rc = main(["bench", "validate", str(suite_mod.template_manifest()), "--repo", str(repo)])
    out = capsys.readouterr().out
    assert rc == 0, out
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 16 and all(ln.endswith(": ok") for ln in lines)


def test_bench_validate_template_builds_its_own_fixture(capsys):
    """No --repo: validate builds the fixture itself rather than checking the caller's repo."""
    rc = main(["bench", "validate", str(suite_mod.template_manifest())])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert sum(ln.endswith(": ok") for ln in out.splitlines()) == 16


def test_validate_refuses_leaf_with_fewer_than_five_tasks(repo, tmp_path, capsys):
    text = suite_mod.template_manifest().read_text(encoding="utf-8")
    # Drop one build task: every build leaf now has 5... drop two to get 4.
    blocks = text.split("[[task]]")
    kept = [blocks[0]] + [b for b in blocks[1:] if 'id = "build-roman"' not in b
                          and 'id = "build-word_count"' not in b]
    short = tmp_path / "short.toml"
    short.write_text("[[task]]".join(kept), encoding="utf-8")
    assert suite_mod.leaf_floor_problems(parse(short.read_text(encoding="utf-8")))
    rc = main(["bench", "validate", str(short), "--repo", str(repo)])
    err = capsys.readouterr().err
    assert rc == 1 and "A1" in err and str(LEAF_FLOOR) in err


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
    for leaf in ("A2", "A4", "C3", "E3", "F3", "B1", "H1"):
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

_BUILD_TASKS = [t for t in load(suite_mod.template_manifest()).tasks if t.kind == "build"]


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

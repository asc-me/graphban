"""GRPH-2652 — docs/bench.md is the methodology page, and its commands exist.

**Accept:** docs/bench.md covers each topic the methodology page must explain (GRPH-P135
"Methodology page"), including the reproduce commands and that outcomes can differ between
runs, and every `gbfleet bench` command it names is one the real `gbfleet` parser accepts.

The commands are READ FROM THE DOC and parsed against `gbfleet.cli.build_parser`, the same
way test_upgrading_doc.py guards docs/upgrading.md: a copy in the test would drift with the doc.
"""
from __future__ import annotations

import contextlib
import io
import re
import shlex
from pathlib import Path

from gbfleet.bench import score as score_mod
from gbfleet.bench.harvest import RUNS
from gbfleet.cli import build_parser

REPO = Path(__file__).resolve().parents[2]
DOC = REPO / "docs" / "bench.md"

#: One heading per topic the PRD's "Methodology page" section lists.
TOPICS = (
    "The two suites",
    "How harvest picks a merge",
    "Held-out tests",
    "Review tasks: a seeded defect and a clean control",
    "The validity guard",
    "What is excluded, and why",
    "The sample floor",
    "Reproduce a result on your own repository",
)


def _text() -> str:
    return DOC.read_text(encoding="utf-8")


def _section(heading: str) -> str:
    lines = _text().splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(#+) (.*)$", line)
        if m and m.group(2).strip() == heading:
            level = len(m.group(1))
            out = []
            for rest in lines[i + 1:]:
                n = re.match(r"^(#+) ", rest)
                if n and len(n.group(1)) <= level:
                    break
                out.append(rest)
            return "\n".join(out)
    raise AssertionError(f"docs/bench.md has no heading {heading!r}")


def _commands(text: str) -> list[str]:
    out: list[str] = []
    for block in re.findall(r"```bash\n(.*?)```", text, flags=re.S):
        out.extend(line.strip() for line in block.splitlines() if line.strip())
    return out


def _parses(line: str) -> str:
    """'' when the real gbfleet parser accepts `line`, else what it said."""
    argv = shlex.split(line)
    assert argv[0] == "gbfleet", line
    err = io.StringIO()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            build_parser().parse_args(argv[1:])
    except SystemExit as exc:
        if exc.code not in (0, None):
            return err.getvalue().strip() or f"exit {exc.code}"
    return ""


def _bench_lines() -> list[str]:
    return [c for c in _commands(_text()) if c.startswith("gbfleet bench")]


def _inline_bench_commands() -> set[str]:
    """`gbfleet bench ACT` named in prose (backticks), so a verb named there exists too."""
    return set(re.findall(r"`gbfleet bench ([a-z-]+)", _text()))


def test_every_methodology_topic_has_a_section():
    for heading in TOPICS:
        assert _section(heading).strip(), f"docs/bench.md section {heading!r} is empty"


def test_the_reproduce_section_runs_harvest_adopt_and_run():
    acts = {shlex.split(c)[2] for c in _commands(_section(TOPICS[-1])) if c.startswith("gbfleet bench")}
    assert {"harvest", "adopt", "run"} <= acts, acts


def test_the_doc_says_outcomes_can_differ_between_runs():
    body = " ".join(_section(TOPICS[-1]).split())
    assert "not deterministic" in body
    assert "does not mean getting the same outcome" in body


def test_every_gbfleet_bench_command_in_the_doc_parses():
    lines = _bench_lines()
    assert lines, "docs/bench.md lost its commands"
    refused = {line: said for line in lines if (said := _parses(line))}
    assert not refused, f"docs/bench.md documents commands the parser refuses: {refused}"


def test_every_bench_verb_named_in_prose_exists():
    for act in sorted(_inline_bench_commands()):
        said = _parses(f"gbfleet bench {act} --help")
        assert not said, f"docs/bench.md names `gbfleet bench {act}`, which the parser refuses: {said}"


def test_the_guard_refuses_a_command_that_does_not_exist():
    """The guard can fail: an unknown verb and an unknown flag on a real verb are refused."""
    assert _parses("gbfleet bench list") == ""
    assert "no-such-verb" in _parses("gbfleet bench no-such-verb")
    assert _parses("gbfleet bench run --suite template --adapter claude --server x --project p "
                   "--no-such-flag")


def test_the_figures_the_doc_states_are_the_code_s():
    """The sample floor, harvest's run count and the excluded outcomes are quoted from the code."""
    assert f"fewer than **{score_mod.FLOOR}** tasks" in " ".join(_section("The sample floor").split())
    assert f"{RUNS} times" in " ".join(_section("How harvest picks a merge").split())
    excluded = _section("What is excluded, and why")
    for outcome in score_mod.PLUMBING:
        assert f"`{outcome}`" in excluded, outcome

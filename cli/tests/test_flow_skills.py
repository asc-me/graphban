"""GRPH-2988 (P146 "Skills"): graphban-slowdowns and graphban-ci-speed ship with gban, hold
method rather than this project's numbers, and every Flow finding rule names a shipped skill."""
from __future__ import annotations

import ast
import re
from pathlib import Path

from gban import setup as setup_mod

ROOT = Path(__file__).resolve().parents[2]
FINDINGS = ROOT / "backend/app/services/flow_findings.py"
NEW = ("graphban-slowdowns", "graphban-ci-speed")


def _body(slug: str) -> str:
    return " ".join(setup_mod.skill_source(slug).read_text(encoding="utf-8").split())


def _finding_skills() -> dict[str, str]:
    """The `SKILLS` map in flow_findings.py, read from its source: the CLI does not import the
    backend. Keys are rule-id constant names, values the skill each rule names."""
    tree = ast.parse(FINDINGS.read_text(encoding="utf-8"))
    consts, skills, rules = {}, None, None
    for node in tree.body:
        target = getattr(node, "targets", [None])[0] if isinstance(node, ast.Assign) else None
        if not isinstance(target, ast.Name):
            continue
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            consts[target.id] = node.value.value
        elif target.id == "SKILLS":
            skills = node.value
        elif target.id == "RULES":
            rules = [consts[e.id] for e in node.value.elts]
    assert isinstance(skills, ast.Dict), "flow_findings.SKILLS must be a dict literal"
    mapped = {consts[k.id]: v.value for k, v in zip(skills.keys, skills.values)}
    assert set(mapped) == set(rules), "every finding rule names a skill, and only rules do"
    return mapped


CI_SPEED_STEPS = (
    "Measure on the runners that do the work.",
    "Separate waiting for a runner from running.",
    "Put checks that take seconds first.",
    "Time test setup apart from the tests.",
    "Split the suite by measured time per file, not by file count.",
    "Look at the host when one machine is slow or fails alone.",
    "Before blaming a setting, read the value the running job has.",
    "Run fewer tests only after the smaller set has run beside the full one and missed nothing.",
    "Change one thing, measure again, and record both numbers on the item.",
)

CI_SPEED_NEVER = (
    "Never skip or delete a test to save time.",
    "Never raise a timeout to save time.",
    "Never add a retry to save time.",
    "Never remove a required check to save time.",
)


def test_ci_speed_has_the_nine_steps_in_order_and_the_four_nevers():
    body = _body("graphban-ci-speed")
    at = -1
    for n, step in enumerate(CI_SPEED_STEPS, 1):
        pos = body.find(f"{n}. **{step}**")
        assert pos > at, (n, step)
        at = pos
    for never in CI_SPEED_NEVER:
        assert never in body, never
    assert "It does not make a passing run faster" in body
    assert "The main branch keeps the full suite." in body
    assert "`graphban-red-ci`" in body and "`add_memory`" in body


def test_slowdowns_reads_flow_first_and_says_what_to_do_with_too_little_data():
    body = _body("graphban-slowdowns")
    steps = re.findall(r"(\d)\. \*\*([^*]+)\*\*", body)
    assert steps[0][0] == "1" and "flow summary" in steps[0][1]
    first = body[body.find("1. **"):body.find("2. **")]
    assert "`get_flow`" in first and "`gban flow`" in first
    assert "`findings_held`" in body and "too few items" in body and "longer period" in body
    assert "not measured (null) is unknown, not zero" in body
    assert "do not start on CI" in body
    assert "It changes nothing itself" in body
    assert "short ranked list" in body and "offer to file an item" in body
    assert "`graphban-ci-speed`" in body


def test_neither_skill_carries_an_item_id_a_host_or_a_repo_path():
    for slug in NEW:
        text = setup_mod.skill_source(slug).read_text(encoding="utf-8")
        assert not re.search(r"\b[A-Z]{2,6}-P?\d+\b", text), slug           # GRPH-123, PRD-4
        assert not re.search(r"\b[\w-]+\.(local|lan|internal)\b", text), slug  # host names
        assert not re.search(r"\b(?:ms|gpu|runner|host)-[\w-]*\d\b", text, re.I), slug
        assert not re.search(r"(?:/home/|/Users/|[A-Z]:\\)", text), slug
        assert not re.search(r"\b(?:backend|web|cli|fleet)/(?:app|src|tests)\b", text), slug
        assert "agentledger" not in text.lower() and "graphban.dev" not in text, slug


def test_each_finding_rule_names_a_skill_that_ships():
    shipped = set(setup_mod.shipped_slugs())
    mapped = _finding_skills()
    for rule, skill in mapped.items():
        assert skill in shipped, (rule, skill)
    assert set(mapped.values()) <= set(NEW)


def test_both_skills_ship_and_install_into_every_harness(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for slug in NEW:
        assert slug in setup_mod.shipped_slugs()
        setup_mod.install_skill(repo, slug)
        for dest in setup_mod.SKILL_DEST_DIRS:
            assert (repo / dest / slug / "SKILL.md").is_file(), (slug, dest)

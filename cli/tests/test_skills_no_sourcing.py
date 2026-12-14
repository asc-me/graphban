"""Packaged skills run drains through `gban fleet`: no key sourcing, no bare gbfleet."""

import re
from pathlib import Path

SKILLS = Path(__file__).resolve().parents[1] / "src" / "gban" / "skills"
FORBIDDEN = [
    re.compile(r"\.\s+~/\.config/gbfleet"),
    re.compile(r"source\s+~/\.config/gbfleet"),
    re.compile(r"\bset -a\b"),
    re.compile(r"(?<!gban )\bgbfleet until\b"),
    re.compile(r"(?<!gban )\bgbfleet service (install|status|uninstall)\b"),
]


def _hits(text):
    return [p.pattern for p in FORBIDDEN if p.search(text)]


def test_packaged_skills_do_not_source_or_call_bare_gbfleet():
    files = sorted(SKILLS.glob("*/SKILL.md"))
    assert files
    bad = {str(f.relative_to(SKILLS)): _hits(f.read_text()) for f in files if _hits(f.read_text())}
    assert not bad, bad


def test_wave_skill_uses_gban_fleet():
    text = (SKILLS / "graphban-wave" / "SKILL.md").read_text()
    assert "gban fleet until" in text
    assert "gban fleet service install" in text


def test_grep_catches_a_bare_gbfleet_until():
    assert _hits("gbfleet until --repo .")
    assert _hits("gbfleet service install --name x")
    assert _hits("set -a; . ~/.config/gbfleet/x.env; set +a")
    assert not _hits("gban fleet until --repo .")

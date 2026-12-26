"""The pack's graphban-report skill ships to both skill directories (GRPH-3133)."""
import json
import pathlib

from gban import setup as setup_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_the_report_skill_is_in_the_pack_and_the_manifest():
    assert "graphban-report" in setup_mod.shipped_slugs()
    manifest = json.loads((ROOT / "backend/scripts/gban_skills.json").read_text())
    assert "graphban-report" in manifest["skills"]


def test_the_report_skill_names_the_three_components_and_the_tool():
    body = setup_mod.skill_source("graphban-report").read_text()
    assert "report_graphban_issue" in body
    for component in ("grph", "gbc", "gbr"):
        assert f"`{component}`" in body


def test_both_skill_directories_carry_the_bundled_copy():
    body = setup_mod.skill_source("graphban-report").read_text()
    for rel in (".claude/skills", ".agents/skills"):
        assert (ROOT / rel / "graphban-report" / "SKILL.md").read_text() == body


def test_the_report_skill_says_when_to_file_which_types_and_what_not_to_file():
    """GRPH-3134: the trigger, the two types, and the project-bug exclusion."""
    body = setup_mod.skill_source("graphban-report").read_text()
    assert "When you hit a defect in Graphban itself, Graphban Control, or the rules pack" in body
    assert "the user asks for a change to one of those" in body
    assert "`bug`" in body and "`feature`" in body
    assert "A bug in the project being built is not a Graphban bug. Do not file that here" in body


def test_the_report_skill_is_in_the_generated_playbook_file_and_the_check_passes():
    """GRPH-3135: the playbook manifest carries the skill's exact body, and the
    generator's own --check (the one CI runs) agrees the manifest is current."""
    import hashlib
    import subprocess
    import sys

    body = setup_mod.skill_source("graphban-report").read_text()
    files = json.loads((ROOT / "backend/scripts/gban_playbooks.json").read_text())["files"]
    entry = next(f for f in files if f["path"] == ".claude/skills/graphban-report/SKILL.md")
    assert entry["kind"] == "skill"
    assert entry["body"] == body
    assert entry["sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest()
    if sys.platform == "win32":
        # The generator rebuilds every entry from a Windows checkout, whose line endings
        # and paths differ from the Linux build that writes the manifest. The Linux jobs
        # run this check; the body and sha256 assertions above still hold here.
        return
    check = subprocess.run([sys.executable, str(ROOT / "scripts/gen_playbooks.py"), "--check"],
                           capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr

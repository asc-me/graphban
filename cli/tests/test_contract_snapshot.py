"""The `gban` command tree is a frozen surface (GRPH-P128 "Contract check").

`tests/snapshots/contract.json` is the checked-in contract: every subcommand path and every
flag on it, plus the package MAJOR version the snapshot was taken at. This test regenerates
the tree from `build_parser()` and compares:

- a command path or flag in the snapshot that is gone from the tree is a REMOVAL (a rename
  is a removal plus an addition, so it is caught the same way). A removal fails the test
  unless the major version in `pyproject.toml` is above the snapshot's — i.e. it went up in
  the same change.
- anything in the tree the snapshot does not name is an ADDITION and passes. It is not frozen
  until somebody regenerates the snapshot.

Regenerate with `GRAPHBAN_UPDATE_CONTRACT=1 pytest tests/test_contract_snapshot.py`. Do that
when you add a command you mean to promise, and in the same change as a major bump.

The checker is deliberately duplicated in `fleet/tests/test_contract_snapshot.py` and
`backend/tests/test_mcp_contract_snapshot.py`: the three packages cannot import each other.
"""
from __future__ import annotations

import argparse
import json
import os
import tomllib
from pathlib import Path

import pytest

from gban.cli import _parser as build_parser

PACKAGE = "graphban-cli"
ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = Path(__file__).resolve().parent / "snapshots" / "contract.json"


def command_tree(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> dict[str, list[str]]:
    """Every command path (space-joined, "" for the root) mapped to its sorted flags."""
    flags = sorted({s for a in parser._actions for s in a.option_strings})
    out = {" ".join(path): flags}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                out.update(command_tree(sub, path + (name,)))
    return out


def major(pyproject: Path) -> int:
    return int(tomllib.loads(pyproject.read_text())["project"]["version"].split(".")[0])


def removals(frozen: dict[str, list[str]], current: dict[str, list[str]]) -> list[str]:
    out = []
    for cmd, flags in sorted(frozen.items()):
        label = cmd or "(root)"
        if cmd not in current:
            out.append(f"command removed: gban {label}".rstrip())
            continue
        out += [f"flag removed: gban {label} {f}" for f in flags if f not in current[cmd]]
    return out


def check(snapshot: dict, current: dict[str, list[str]], current_major: int) -> list[str]:
    """The problems that fail CI: removals while the major version did not go up."""
    if current_major > snapshot["major"]:
        return []
    gone = removals(snapshot["commands"], current)
    if not gone:
        return []
    return [*gone, f"{PACKAGE} {current_major}.x promises these. Restore them, or bump the major "
            f"version and regenerate with GRAPHBAN_UPDATE_CONTRACT=1."]


def test_command_tree_matches_the_frozen_contract():
    current = command_tree(build_parser())
    current_major = major(ROOT / "pyproject.toml")
    if os.environ.get("GRAPHBAN_UPDATE_CONTRACT") == "1":
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(json.dumps(
            {"package": PACKAGE, "major": current_major, "commands": current},
            indent=2, sort_keys=True) + "\n")
    snapshot = json.loads(SNAPSHOT.read_text())
    assert snapshot["package"] == PACKAGE
    problems = check(snapshot, current, current_major)
    assert not problems, "\n".join(problems)


def test_the_snapshot_is_not_empty():
    """A walker that silently found nothing would freeze nothing and pass forever."""
    snapshot = json.loads(SNAPSHOT.read_text())
    assert len(snapshot["commands"]) > 10
    assert "seats issue" in snapshot["commands"]
    assert "--json" in snapshot["commands"][""]


# --- the rule itself, on a fixture contract -------------------------------------------------

FROZEN = {"package": PACKAGE, "major": 1,
          "commands": {"": ["--version"], "until": ["--prd", "--once"], "service install": ["--name"]}}


def test_unchanged_passes():
    assert check(FROZEN, dict(FROZEN["commands"]), 1) == []


def test_an_addition_passes():
    current = {**FROZEN["commands"], "until": ["--prd", "--once", "--new"], "brand-new": ["--x"]}
    assert check(FROZEN, current, 1) == []


@pytest.mark.parametrize("current, needle", [
    ({**FROZEN["commands"], "until": ["--prd"]}, "flag removed: gban until --once"),
    ({**FROZEN["commands"], "until": ["--prd", "--only-once"]}, "flag removed: gban until --once"),
    ({"": ["--version"], "until": ["--prd", "--once"]}, "command removed: gban service install"),
])
def test_a_removal_or_rename_fails_on_the_same_major(current, needle):
    problems = check(FROZEN, current, 1)
    assert needle in problems


def test_a_removal_passes_when_the_major_went_up():
    assert check(FROZEN, {"": ["--version"]}, 2) == []


def test_a_flag_removed_from_the_real_tree_fails():
    """The sabotage: drop one real flag from the live parser's tree."""
    current = command_tree(build_parser())
    snapshot = json.loads(SNAPSHOT.read_text())
    current["seats issue"] = [f for f in current["seats issue"] if f != "--wave"]
    assert "flag removed: gban seats issue --wave" in check(snapshot, current, snapshot["major"])

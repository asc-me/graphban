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

Regenerate with `GRAPHBAN_UPDATE_CONTRACT=1 pytest tests/test_contract_snapshot.py` when you
add a command you mean to promise, and in the same change as a major bump. Regenerating can
only ADD at an unchanged major: update mode runs the same check against the snapshot already
on disk FIRST and writes nothing while it reports a removal, so an addition cannot carry a
removal into the contract. What it writes at an unchanged major is old snapshot ∪ current
tree. Only a major above the snapshot's lets an entry leave.

A major bump must re-stamp the snapshot in the same change
(`test_the_snapshot_is_stamped_at_the_current_major`). Without that, a snapshot left at the
old major would admit every later removal for the whole life of the new major.

What no test can see is a hand edit: a line deleted from `contract.json` while `major` in it
is unchanged did not come from update mode. Refuse it in review.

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
UPDATE_ENV = "GRAPHBAN_UPDATE_CONTRACT"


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
            f"version and regenerate with {UPDATE_ENV}=1."]


def regenerated(old: dict | None, current: dict[str, list[str]], current_major: int) -> dict:
    """What update mode writes. Raises instead of returning while `old` still binds.

    At an unchanged major the old snapshot is checked first: a removal refuses the write, so
    regenerating cannot launder it. What is written is then old ∪ current — nothing frozen
    leaves. Only a major above the old snapshot's starts over from the current tree.
    """
    commands = {cmd: sorted(flags) for cmd, flags in current.items()}
    if old is not None and current_major <= old["major"]:
        problems = check(old, current, current_major)
        if problems:
            raise AssertionError("refusing to regenerate the contract:\n" + "\n".join(problems))
        for cmd, flags in old["commands"].items():
            commands[cmd] = sorted(set(flags) | set(commands.get(cmd, ())))
    return {"package": PACKAGE, "major": current_major, "commands": commands}


def current_tree() -> dict[str, list[str]]:
    return command_tree(build_parser())


def current_major() -> int:
    return major(ROOT / "pyproject.toml")


def test_command_tree_matches_the_frozen_contract():
    current, now = current_tree(), current_major()
    if os.environ.get(UPDATE_ENV) == "1":
        old = json.loads(SNAPSHOT.read_text()) if SNAPSHOT.exists() else None
        new = regenerated(old, current, now)  # raises before anything is written
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(json.dumps(new, indent=2, sort_keys=True) + "\n")
    snapshot = json.loads(SNAPSHOT.read_text())
    assert snapshot["package"] == PACKAGE
    problems = check(snapshot, current, now)
    assert not problems, "\n".join(problems)


def test_the_snapshot_is_stamped_at_the_current_major():
    """A major bump re-stamps the snapshot in the same change. A snapshot left at the old
    major would make `check` admit every removal from then on."""
    snapshot = json.loads(SNAPSHOT.read_text())
    assert snapshot["major"] == current_major(), (
        f"{PACKAGE} is at major {current_major()} and the contract snapshot was taken at "
        f"{snapshot['major']}. Regenerate it in this change with {UPDATE_ENV}=1.")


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
    current = current_tree()
    snapshot = json.loads(SNAPSHOT.read_text())
    current["seats issue"] = [f for f in current["seats issue"] if f != "--wave"]
    assert "flag removed: gban seats issue --wave" in check(snapshot, current, snapshot["major"])


# --- update mode cannot launder a removal ---------------------------------------------------

def test_regenerating_refuses_a_removal_on_the_same_major():
    with pytest.raises(AssertionError, match="flag removed: gban until --once"):
        regenerated(FROZEN, {**FROZEN["commands"], "until": ["--prd", "--new"]}, 1)
    with pytest.raises(AssertionError, match="command removed: gban service install"):
        regenerated(FROZEN, {"": ["--version"], "until": ["--prd", "--once"], "added": []}, 1)


def test_regenerating_adds_and_keeps_everything_already_frozen():
    current = {**FROZEN["commands"], "until": ["--new", "--once", "--prd"], "brand-new": ["--x"]}
    new = regenerated(FROZEN, current, 1)
    assert new["major"] == 1
    assert new["commands"]["until"] == ["--new", "--once", "--prd"]
    assert new["commands"]["brand-new"] == ["--x"]
    assert check(FROZEN, new["commands"], 1) == []


def test_regenerating_after_a_major_bump_lets_a_removal_leave():
    new = regenerated(FROZEN, {"": ["--version"], "until": ["--prd"]}, 2)
    assert new == {"package": PACKAGE, "major": 2,
                   "commands": {"": ["--version"], "until": ["--prd"]}}


def test_the_first_snapshot_is_the_current_tree():
    assert regenerated(None, {"": ["--version"]}, 0)["commands"] == {"": ["--version"]}


def _sabotaged_update(monkeypatch, tmp_path, *, now: int):
    """Run the live test in update mode against a copy of the real snapshot, with one real
    flag gone from the tree. Returns (the copy's path, its text before)."""
    import sys

    me = sys.modules[__name__]
    copy = tmp_path / "contract.json"
    copy.write_text(SNAPSHOT.read_text())
    tree = current_tree()
    tree["seats issue"] = [f for f in tree["seats issue"] if f != "--wave"]
    monkeypatch.setattr(me, "SNAPSHOT", copy)
    monkeypatch.setattr(me, "current_tree", lambda: tree)
    monkeypatch.setattr(me, "current_major", lambda: now)
    monkeypatch.setenv(UPDATE_ENV, "1")
    return copy, copy.read_text()


def test_update_mode_refuses_a_same_major_removal_and_writes_nothing(monkeypatch, tmp_path):
    """The bounce on this item: update mode used to overwrite the snapshot BEFORE checking,
    so regenerating stamped the removal into the contract and the next plain run was green."""
    stamped = json.loads(SNAPSHOT.read_text())["major"]
    copy, before = _sabotaged_update(monkeypatch, tmp_path, now=stamped)
    with pytest.raises(AssertionError, match="flag removed: gban seats issue --wave"):
        test_command_tree_matches_the_frozen_contract()
    assert copy.read_text() == before
    # and the plain run after it is still red: nothing was laundered.
    monkeypatch.delenv(UPDATE_ENV)
    with pytest.raises(AssertionError, match="flag removed: gban seats issue --wave"):
        test_command_tree_matches_the_frozen_contract()


def test_update_mode_writes_the_removal_once_the_major_went_up(monkeypatch, tmp_path):
    stamped = json.loads(SNAPSHOT.read_text())["major"]
    copy, _ = _sabotaged_update(monkeypatch, tmp_path, now=stamped + 1)
    test_command_tree_matches_the_frozen_contract()
    written = json.loads(copy.read_text())
    assert written["major"] == stamped + 1
    assert "--wave" not in written["commands"]["seats issue"]
    test_the_snapshot_is_stamped_at_the_current_major()

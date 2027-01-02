"""A push run on main compares with the newest earlier passing commit (GRPH-3551)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import ci_push_base as cpb  # noqa: E402
import stamp_only  # noqa: E402


def _run(sha: str, conclusion: str = "success") -> dict:
    return {"head_sha": sha, "conclusion": conclusion}


def test_picks_newest_passing_ancestor_skipping_dropped_and_failed() -> None:
    runs = [_run("c4"), _run("c3", "cancelled"), _run("c2", "failure"), _run("c1")]
    got = cpb.resolve(ref="refs/heads/main", before="c3", head="c4", runs=lambda: runs,
                      ancestor=lambda a, b: True)
    assert got == {"base": "c1", "all": "false", "covers": "c1"}


def test_skips_a_passing_run_that_is_not_an_ancestor() -> None:
    runs = [_run("x"), _run("c1")]
    got = cpb.resolve(ref="refs/heads/main", before="c3", head="c4", runs=lambda: runs,
                      ancestor=lambda a, b: a != "x")
    assert got["base"] == "c1"


def test_unreadable_runs_run_every_suite() -> None:
    def boom() -> list:
        raise subprocess.CalledProcessError(1, "gh")

    got = cpb.resolve(ref="refs/heads/main", before="c3", head="c4", runs=boom)
    assert got == {"base": "", "all": "true", "covers": ""}
    none = cpb.resolve(ref="refs/heads/main", before="c3", head="c4", runs=lambda: [])
    assert none["all"] == "true"


def test_stable_is_unchanged() -> None:
    got = cpb.resolve(ref="refs/heads/stable", before="b1", head="b2",
                      runs=lambda: (_ for _ in ()).throw(AssertionError("not read")))
    assert got == {"base": "b1", "all": "false", "covers": ""}


def test_an_empty_base_is_never_stamp_only(tmp_path: Path) -> None:
    out = subprocess.run([sys.executable, str(Path(stamp_only.__file__)), "--base", "",
                          "--head", "HEAD"], capture_output=True, text=True)
    assert "stamp_only=false" in out.stdout

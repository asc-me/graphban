"""The codex adapter for Sol (GRPH-2341): launch and result, and the catalog check.

Driven against a FAKE `codex`: a small program that answers `--version` and `debug models`
the way codex-cli 0.174.0 does, and for `exec` records its argv and prints a `--json` stream.
What the real binary printed is recorded in `adapters/codex.py` and `docs/fleet-adapters.md`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import gbfleet.adapters as adapters_mod
from gbfleet import matrix as matrix_mod
from gbfleet.adapters import (
    ADAPTERS, ModelUnsupported, Tuning, reports_tokens, resolve, result_facts,
    startup_refusal,
)
from gbfleet.adapters.codex import API_EFFORTS, CatalogUnreadable, EffortUnsupported
from gbfleet.seat import Seat
from gbfleet.tiers import TierTable
from gbfleet.worktree import create

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the fake codex is a #! script")

SEAT = Seat(code="WORKER-7F3K", server_url="https://gb.invalid", api_key="gbk_secret")

#: The shape `codex debug models` printed on 0.174.0, cut to what the adapter reads.
CATALOG = {"models": [
    {"slug": "gpt-6.2-sol", "default_reasoning_level": "low", "visibility": "list",
     "supported_reasoning_levels": [{"effort": e, "description": ""} for e in
                                    ("low", "medium", "high", "xhigh", "max", "ultra")]},
    {"slug": "gpt-6-luna", "default_reasoning_level": "ultra", "visibility": "list",
     "supported_reasoning_levels": [{"effort": e} for e in ("low", "medium", "ultra")]},
]}

#: A `--json` run's stream as 0.174.0 printed it: the last event carries `usage`.
STREAM = [
    {"type": "thread.started", "thread_id": "t-1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
    {"type": "turn.completed", "usage": {"input_tokens": 12000, "cached_input_tokens": 9000,
                                         "output_tokens": 800, "reasoning_output_tokens": 500}},
]

LIMIT = ("You've hit your usage limit. Upgrade to Plus to continue using Codex "
         "(https://chatgpt.com/explore/plus), or try again at 3:05 PM.")

FAKE = r'''#!{python}
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.174.0"); sys.exit(0)
if args[:2] == ["debug", "models"]:
    mode = open(os.path.join(here, "catalog_mode")).read().strip()
    if mode == "slow":
        time.sleep(5)
    if mode == "fail":
        print("error: not logged in", file=sys.stderr); sys.exit(2)
    if mode == "garbage":
        print("not a catalog"); sys.exit(0)
    print(open(os.path.join(here, "catalog.json")).read()); sys.exit(0)
if args[:1] == ["exec"]:
    with open(os.path.join(here, "argv.json"), "w") as f:
        json.dump(args, f)
    sys.stdin.read()
    mode = open(os.path.join(here, "exec_mode")).read().strip()
    if mode == "limit":
        print(json.dumps({{"type": "thread.started", "thread_id": "t-1"}}))
        print(json.dumps({{"type": "error", "message": {limit!r}}}))
        sys.exit(1)
    for event in {stream!r}:
        print(json.dumps(event))
    sys.exit(0)
print("unexpected argv", args, file=sys.stderr); sys.exit(64)
'''


@pytest.fixture
def fake(tmp_path: Path) -> Path:
    home = tmp_path / "fakecodex"
    home.mkdir()
    binary = home / "codex"
    binary.write_text(FAKE.format(python=sys.executable, stream=STREAM, limit=LIMIT),
                      encoding="utf-8")
    binary.chmod(0o755)
    (home / "catalog.json").write_text(json.dumps(CATALOG), encoding="utf-8")
    (home / "catalog_mode").write_text("ok", encoding="utf-8")
    (home / "exec_mode").write_text("ok", encoding="utf-8")
    return binary


def _set(fake: Path, name: str, value: str) -> None:
    (fake.parent / name).write_text(value, encoding="utf-8")


def _run(fake: Path, git_repo: Path, tmp_path: Path, model: str, effort: str = ""):
    """Resolve as a spawn does, build the launch, and run it against the fake."""
    tuning = Tuning(effort=effort)
    found = resolve("codex", binary=fake, model=model, tuning=tuning)
    tree = create(git_repo, tmp_path / "w-codex", "wave", "1")
    instruction = tmp_path / "instr"
    instruction.write_text(f"code={SEAT.code}", encoding="utf-8")
    launch = found.adapter.launch(SEAT, tree, instruction, found.binary, model, tuning)
    with open(instruction, encoding="utf-8") as stdin:
        proc = subprocess.run(launch.argv, stdin=stdin, capture_output=True, text=True,
                              env={**os.environ, **launch.env}, timeout=30)
    argv = json.loads((fake.parent / "argv.json").read_text(encoding="utf-8"))
    return proc, argv


def _overrides(argv: list[str]) -> dict[str, str]:
    return dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-c")


# --- launch and result ----------------------------------------------------------------


def test_a_codex_child_launches_with_the_model_the_effort_and_no_approvals(
        fake: Path, git_repo: Path, tmp_path: Path):
    proc, argv = _run(fake, git_repo, tmp_path, "gpt-6.2-sol", "high")

    assert proc.returncode == 0
    assert argv[0] == "exec" and "--json" in argv and argv[-1] == "-"
    assert argv[argv.index("-m") + 1] == "gpt-6.2-sol"
    got = _overrides(argv)
    assert got["model_reasoning_effort"] == '"high"'
    assert got["approval_policy"] == '"never"'


def test_a_cell_with_no_effort_passes_none_and_codex_runs_its_catalog_default(
        fake: Path, git_repo: Path, tmp_path: Path):
    assert ADAPTERS["codex"].check_catalog(fake, "gpt-6.2-sol", Tuning()) == "low"
    _proc, argv = _run(fake, git_repo, tmp_path, "gpt-6.2-sol")
    assert "model_reasoning_effort" not in _overrides(argv)


def test_the_result_and_its_turn_completed_tokens_are_read(
        fake: Path, git_repo: Path, tmp_path: Path):
    proc, _argv = _run(fake, git_repo, tmp_path, "gpt-6.2-sol", "high")

    # Cached input is inside input_tokens, reasoning inside output_tokens: neither is added.
    assert result_facts("codex", proc.stdout) == {"tokens_in": 12000, "tokens_out": 800}
    assert reports_tokens("codex")
    assert ADAPTERS["codex"].account_limit(proc.stdout, proc.stderr) == ""


def test_tokens_are_summed_over_turns_and_absent_usage_is_not_zero():
    turn = {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}
    two = "\n".join(json.dumps(turn) for _ in range(2))
    assert result_facts("codex", two) == {"tokens_in": 20, "tokens_out": 4}
    assert result_facts("codex", '{"type":"turn.started"}\nnot json\n') == {}
    assert result_facts("codex", "") == {}


def test_an_account_limit_is_reported_with_codexs_own_words(
        fake: Path, git_repo: Path, tmp_path: Path):
    _set(fake, "exec_mode", "limit")
    proc, _argv = _run(fake, git_repo, tmp_path, "gpt-6.2-sol", "high")

    assert proc.returncode == 1
    assert ADAPTERS["codex"].account_limit(proc.stdout, proc.stderr) == LIMIT
    # A plain line on stderr is recognised as well; an ordinary crash is not a limit.
    assert ADAPTERS["codex"].account_limit("", "Error: " + LIMIT) == "Error: " + LIMIT
    assert ADAPTERS["codex"].account_limit("", "Error: rate of change exceeded") == ""


# --- the catalog check ----------------------------------------------------------------


def test_a_model_the_catalog_does_not_list_is_refused_before_spawn(fake: Path):
    with pytest.raises(ModelUnsupported, match="gpt-9-nope"):
        resolve("codex", binary=fake, model="gpt-9-nope", tuning=Tuning(effort="high"))


@pytest.mark.parametrize("effort", ["ultra", "none"])
def test_an_effort_not_in_both_the_catalog_and_the_api_list_is_refused(fake: Path, effort):
    # `ultra` is in the catalog and not the API list; `none` is in the API list and not the
    # catalog. Neither runs.
    assert ("ultra" not in API_EFFORTS) and ("none" in API_EFFORTS)
    with pytest.raises(EffortUnsupported, match=repr(effort)):
        resolve("codex", binary=fake, model="gpt-6.2-sol", tuning=Tuning(effort=effort))


def test_an_effort_the_api_does_not_know_is_refused_without_the_binary():
    with pytest.raises(matrix_mod.MatrixError, match="bogus"):
        matrix_mod.check_cell("codex", "bogus")


def test_a_catalog_default_outside_the_api_list_is_refused(fake: Path):
    with pytest.raises(EffortUnsupported, match="the catalog default"):
        resolve("codex", binary=fake, model="gpt-6-luna")


def test_a_catalog_that_dropped_a_named_effort_refuses_rather_than_runs_the_default(fake: Path):
    resolve("codex", binary=fake, model="gpt-6.2-sol", tuning=Tuning(effort="high"))
    dropped = json.loads(json.dumps(CATALOG))
    dropped["models"][0]["supported_reasoning_levels"] = [{"effort": "low"}]
    _set(fake, "catalog.json", json.dumps(dropped))
    with pytest.raises(EffortUnsupported, match="'high'"):
        resolve("codex", binary=fake, model="gpt-6.2-sol", tuning=Tuning(effort="high"))


@pytest.mark.parametrize("mode", ["fail", "garbage"])
def test_an_unreadable_catalog_refuses_every_codex_cell(fake: Path, mode: str):
    _set(fake, "catalog_mode", mode)
    for model, effort in (("gpt-6.2-sol", "high"), ("gpt-6.2-sol", ""), ("", "high")):
        with pytest.raises(CatalogUnreadable):
            resolve("codex", binary=fake, model=model, tuning=Tuning(effort=effort))


def test_a_catalog_read_that_times_out_refuses_the_cell(fake: Path):
    _set(fake, "catalog_mode", "slow")
    with pytest.raises(CatalogUnreadable, match="timed out"):
        ADAPTERS["codex"].check_catalog(fake, "gpt-6.2-sol", Tuning(effort="high"), timeout=0.5)


def test_the_catalog_is_read_at_every_spawn_not_cached(fake: Path, monkeypatch):
    reads = []
    real = adapters_mod.codex.read_catalog

    def counting(binary, timeout=20.0):
        reads.append(binary)
        return real(binary, timeout)

    monkeypatch.setattr(adapters_mod.codex, "read_catalog", counting)
    for _ in range(2):
        resolve("codex", binary=fake, model="gpt-6.2-sol", tuning=Tuning(effort="high"))
    assert len(reads) == 2


def test_drain_startup_refuses_a_codex_cell_the_catalog_does_not_accept(
        fake: Path, monkeypatch):
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ.get('PATH', '')}")

    assert TierTable.parse(["s=codex:gpt-6.2-sol@high"]).lanes["s"].effort == "high"
    with pytest.raises(ValueError, match="ultra"):
        TierTable.parse(["s=codex:gpt-6.2-sol@ultra"])
    _set(fake, "catalog_mode", "fail")
    assert "debug models" in (startup_refusal("codex", "gpt-6.2-sol", "high") or "")
    with pytest.raises(ValueError, match="debug models"):
        TierTable.parse(["s=codex:gpt-6.2-sol@high"])


def test_adapters_that_read_no_catalog_keep_the_syntax_only_startup_check():
    assert startup_refusal("claude", "fable", "high") is None
    assert TierTable.parse(["s=claude:fable@high"]).lanes["s"].adapter == "claude"


def test_the_matrix_codex_row_is_sol_at_high_effort_on_tier_s():
    rows = [r for r in matrix_mod.load().rows if r.harness == "codex"]
    assert [(r.model, r.effort, r.tier, r.status) for r in rows] == [
        ("gpt-6.2-sol", "high", "s", "unverified")]

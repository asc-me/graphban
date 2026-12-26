"""GRPH-3117: every child's vendor, model and tier are recorded on its seat before it starts.

Sabotage: drop `_record_seat_launch(...)` from `start_one` and every drain test here fails;
put `(adapter, "")` back in the review branch of `until._loop` and the `--model` one does.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import cli, matrix, supervisor
from gbfleet.client import SEAT_LAUNCHES_PATH, Graphban
from gbfleet.seat import Seat
from gbfleet.supervisor import Limits
from gbfleet.until import run
from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients


@pytest.fixture()
def launches(monkeypatch):
    """Every seat-launch post, through the real `_post` and its path allowlist."""
    seen: list[dict] = []
    real = Graphban._post

    def spy(self, path, payload, **kw):
        if path == SEAT_LAUNCHES_PATH:
            seen.append(dict(payload))
        return real(self, path, payload, **kw)

    monkeypatch.setattr(Graphban, "_post", spy)
    return seen


def _review_drain(git_repo, tmp_path, scripts, state, **kw):
    workspace = tmp_path / "ws"
    planner, supervisor_ = _clients(workspace, review=[
        {"id": "GRPH-9", "status": "review", "claimed_by": "GRPH-A1", "review_claimed_by": ""}])
    return run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor_,
               api_key=KEY, server="http://gb.invalid", state=state, workspace=workspace,
               poll=0, sleep=lambda _: None, empty_ticks=3, matrix=matrix.load(),
               limits=Limits(max_workers=1), **kw)


def test_a_drains_review_seat_is_recorded_on_the_runs_model_and_its_tier(
        git_repo: Path, tmp_path: Path, scripts, state: Path, launches):
    _review_drain(git_repo, tmp_path, scripts, state, adapter="claude", model="opus")
    assert launches and all(p == {"enrolment_code": "WORKER-UNTIL", "vendor": "anthropic",
                                  "model": "opus", "tier": "frontier"} for p in launches), launches


def test_a_drain_with_no_named_model_records_no_model(
        git_repo: Path, tmp_path: Path, scripts, state: Path, launches):
    _review_drain(git_repo, tmp_path, scripts, state, adapter="claude")
    assert launches and all(p == {"enrolment_code": "WORKER-UNTIL", "vendor": "anthropic"}
                            for p in launches), launches


def _launch(model=""):
    return SimpleNamespace(adapter="claude", model=model)


@pytest.mark.parametrize("declare, model, want", [
    # The launch names a model nobody declared: the record is read off the launch.
    (None, "opus", {"vendor": "anthropic", "model": "opus", "tier": "frontier"}),
    # The caller's choice carries the tier it asked for, and is sent whole.
    ({"vendor": "anthropic", "model": "opus", "tier": "s", "effort": "high"}, "opus",
     {"vendor": "anthropic", "model": "opus", "tier": "s", "effort": "high"}),
    # Nothing known: nothing recorded, so the server keeps `undeclared`.
    (None, "", None),
])
def test_what_is_recorded(declare, model, want):
    seen = []
    client = SimpleNamespace(post_seat_launch=lambda code, launched: seen.append((code, launched)))
    seat = replace(Seat(code="W-1", server_url="", api_key="k", review_only=True), declare=declare)
    supervisor._record_seat_launch(client, seat, _launch(model))
    assert seen == ([] if want is None else [("W-1", want)])


def test_up_declares_the_model_it_was_given(git_repo: Path, tmp_path: Path, monkeypatch):
    """`gbfleet up --model` is what a review watcher starts, and it declared nothing."""
    seats_file = tmp_path / "seats"
    seats_file.write_text("WORKER-AAAAAA role=reviewer\n")
    monkeypatch.setenv(cli.API_KEY_ENV, "k")
    monkeypatch.setattr(cli, "make_adapter_factory", lambda *a, **k: None)
    monkeypatch.setattr(cli.server_compat, "check",
                        lambda c: SimpleNamespace(refused=False, outcome="ok", detail=""))
    monkeypatch.setattr(cli, "resolve_wave_base", lambda *a, **k: SimpleNamespace(ref="main"))
    got = {}

    class Stop(Exception):
        pass

    def up(repo, seats, *a, **k):
        got["seats"] = seats
        raise Stop

    monkeypatch.setattr(cli, "up", up)
    args = ["up", "--repo", str(git_repo), "--server", "http://gb.invalid", "--adapter", "claude",
            "--seats-file", str(seats_file)]
    for extra, want in ((["--model", "opus"],
                         {"vendor": "anthropic", "model": "opus", "tier": "frontier"}), ([], None)):
        with pytest.raises(Stop):
            cli.main([*args, *extra])
        assert [s.declare for s in got["seats"]] == [want]


def test_a_review_watcher_refuses_model_and_names_the_adapter_spelling(monkeypatch, capsys):
    monkeypatch.setenv(cli.API_KEY_ENV, "k")
    monkeypatch.setattr(cli, "_watch", lambda *a: pytest.fail("the flag was dropped in silence"))
    monkeypatch.setattr(cli, "make_adapter_factory", lambda *a, **k: None)
    code = cli.main(["until", "--on", "review-ready", "--server", "http://gb.invalid",
                     "--adapter", "claude", "--model", "opus"])
    assert code == 2 and "--adapter claude:opus" in capsys.readouterr().err

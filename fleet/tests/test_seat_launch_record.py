"""GRPH-3117: every child's vendor, model and tier are recorded on its seat before it starts.

Sabotage: drop `_record_seat_launch(...)` from `start_one` and every drain test here fails;
put `(adapter, "")` back in the review branch of `until._loop` and the `--model` one does.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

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
    """Every seat-launch post, through the real `_post` and its path allowlist.

    GRPH-3348: the client adds this machine's host to every launch post; the hostname is
    pinned so the exact-payload assertions below are deterministic.
    """
    import socket
    monkeypatch.setattr(socket, "gethostname", lambda: "test-host")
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
                                  "model": "opus", "tier": "frontier", "host": "test-host"}
                            for p in launches), launches


def test_a_drain_with_no_named_model_records_no_model(
        git_repo: Path, tmp_path: Path, scripts, state: Path, launches):
    _review_drain(git_repo, tmp_path, scripts, state, adapter="claude")
    assert launches and all(p == {"enrolment_code": "WORKER-UNTIL", "vendor": "anthropic",
                                  "host": "test-host"} for p in launches), launches


def _launch(model=""):
    return SimpleNamespace(adapter="claude", model=model)


@pytest.mark.parametrize("declare, model, want", [
    # The launch names a model nobody declared: the record is read off the launch.
    (None, "opus", {"vendor": "anthropic", "model": "opus", "tier": "frontier"}),
    # The caller's choice carries the tier it asked for, and is sent whole.
    ({"vendor": "anthropic", "model": "opus", "tier": "s", "effort": "high"}, "opus",
     {"vendor": "anthropic", "model": "opus", "tier": "s", "effort": "high"}),
    # No model and no declaration. Still a launch: an empty body is a host-only post.
    # The real client adds this machine; this fake records the call. The server keeps a
    # model already stored rather than replacing it (GRPH-3348).
    (None, "", {}),
])
def test_what_is_recorded(declare, model, want):
    seen = []
    client = SimpleNamespace(post_seat_launch=lambda code, launched: seen.append((code, launched)))
    seat = replace(Seat(code="W-1", server_url="", api_key="k", review_only=True), declare=declare)
    supervisor._record_seat_launch(client, seat, _launch(model))
    assert seen == ([] if want is None else [("W-1", want)])


@pytest.mark.parametrize("declare, model", [
    (None, ""),
    (None, "opus"),
    ({"vendor": "anthropic", "model": "opus", "tier": "s"}, "opus"),
])
def test_nothing_is_posted_when_the_starter_recorded_the_launch(monkeypatch, declare, model):
    """The outside reviewer's container (GRPH-3348). The watcher on the host posted the
    launch with the key that minted the seat and set `LAUNCH_RECORDED_ENV`. The container's
    key does not reach the launch route and its hostname is not the machine, so `up` posts
    nothing there, model named or not. Without the marker the same seat is posted."""
    from gbfleet.seat import LAUNCH_RECORDED_ENV

    seen = []
    client = SimpleNamespace(post_seat_launch=lambda code, launched: seen.append(code))
    seat = replace(Seat(code="W-1", server_url="", api_key="k", review_only=True), declare=declare)
    monkeypatch.setenv(LAUNCH_RECORDED_ENV, "1")
    supervisor._record_seat_launch(client, seat, _launch(model))
    assert seen == []
    monkeypatch.delenv(LAUNCH_RECORDED_ENV)
    supervisor._record_seat_launch(client, seat, _launch(model))
    assert seen == ["W-1"]


def test_the_client_records_this_machine_even_with_nothing_else_known(monkeypatch):
    """GRPH-3348: the launching process knows its machine. An empty declaration still posts a
    host, so a child that registers without one is stored on the host it ran on."""
    import socket

    from gbfleet.client import Graphban

    monkeypatch.setattr(socket, "gethostname", lambda: "  box-7 \n")
    seen: list[dict] = []
    client = Graphban(base_url="http://gb.invalid", api_key="k")
    monkeypatch.setattr(client, "_post",
                        lambda path, payload, **kw: seen.append((path, dict(payload))) or {})
    client.post_seat_launch("W-1", {})
    assert seen == [(SEAT_LAUNCHES_PATH, {"enrolment_code": "W-1", "host": "box-7"})]


@pytest.mark.parametrize("lookup", [
    pytest.param(lambda: "   ", id="blank"),
    pytest.param(Mock(side_effect=OSError("hostname unavailable")), id="lookup-failed"),
])
def test_an_unreadable_hostname_is_left_out_not_guessed(monkeypatch, lookup):
    """GRPH-3348: a host that cannot be read is not recorded — never a placeholder."""
    import socket

    from gbfleet.client import Graphban

    monkeypatch.setattr(socket, "gethostname", lookup)
    seen: list[dict] = []
    client = Graphban(base_url="http://gb.invalid", api_key="k")
    monkeypatch.setattr(client, "_post",
                        lambda path, payload, **kw: seen.append((path, dict(payload))) or {})
    declaration = {"vendor": "anthropic", "model": "opus", "tier": "s"}
    client.post_seat_launch("W-1", declaration)
    assert seen == [(SEAT_LAUNCHES_PATH, {"enrolment_code": "W-1", **declaration})]


def test_up_with_a_worker_seat_and_a_literal_command_posts_the_host(
        tmp_path: Path, launches):
    """`gbfleet up` with a worker seat and a literal command is a launch (GRPH-3348).

    The supervisor holds the minter key. `read_seats` leaves the declaration empty and
    the literal command names no model. The host is still posted, and nothing else is,
    so a model already stored is not replaced. Sabotage: restore `if seat.code and
    launched` and this sees zero posts.
    """
    seats_file = tmp_path / "seats"
    seats_file.write_text("WORKER-AAAAAA\n")
    seat = cli.read_seats(str(seats_file), "http://gb.invalid", "k")[0]
    assert seat.declare is None
    factory = cli.make_launch_factory("claude", ["true"])
    launch = factory(seat, SimpleNamespace(path=tmp_path, branch="gb/x"), tmp_path / "instruction")
    assert launch.model == ""
    client = Graphban(base_url="http://gb.invalid", api_key="k")
    supervisor._record_seat_launch(client, seat, launch)
    assert launches == [{"enrolment_code": "WORKER-AAAAAA", "host": "test-host"}]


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

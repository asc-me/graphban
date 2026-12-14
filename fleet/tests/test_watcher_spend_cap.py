"""The standing watcher's daily spend cap (GRPH-P115 D2, GRPH-2288)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from gbfleet import service, spend, watcher
from gbfleet.service import Refused

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def _row(i, hours_ago, tin=100, tout=50):
    at = NOW - timedelta(hours=hours_ago)
    return {"id": i, "item_id": f"GRPH-{i}", "tokens_in": tin, "tokens_out": tout,
            "reported_at": at.isoformat()}


class View:
    def prds(self):
        return [{"id": "GRPH-P1", "status": "approved", "watcher_opt_in": True, "task_count": 2},
                {"id": "GRPH-P2", "status": "approved", "watcher_opt_in": True, "task_count": 2}]


class Server:
    """The server's side of the cap notice (GRPH-2289): the drain notices it holds and the
    starts (seats) it has seen. The watcher keeps nothing; every gate built on the same Server
    is the same watcher restarted."""

    def __init__(self):
        self.posted: list[tuple[str, str, int]] = []  # (condition, text, at)
        self.starts: list[int] = []
        self.tick = 0

    def post(self, condition, text):
        self.tick += 1
        self.posted.append((condition, text, self.tick))

    def start(self):
        self.tick += 1
        self.starts.append(self.tick)

    def latest(self):
        if not self.posted:
            return {"condition": None, "posted_at": None, "started_since": False}
        condition, _text, at = self.posted[-1]
        return {"condition": condition, "posted_at": str(at),
                "started_since": any(t > at for t in self.starts)}


def _gate(rows, tmp_path, notes, cap=300, server=None):
    server = server if server is not None else Server()
    return spend.gate(lambda since: [r for r in rows if spend._when(r) >= since], cap, tmp_path,
                      latest=server.latest, post=server.post, notice=notes.append,
                      clock=lambda: NOW)


def test_cap_reached_starts_nothing_and_posts_one_notice(tmp_path):
    rows, notes, started, server = [_row("a", 1), _row("b", 2)], [], [], Server()
    gate = _gate(rows, tmp_path, notes, server=server)
    for _ in range(3):
        got = watcher.cycle(View(), directory=tmp_path, start=started.append, log=lambda m: None,
                            gate=gate)
        assert got == []
    assert started == []
    assert len(notes) == 1 and "300" in notes[0] and "Room opens at" in notes[0]
    # One drain notice on the server, posted as the `cap` condition — not a Response Needed.
    assert [(c, t) for c, t, _ in server.posted] == [("cap:300", notes[0])]
    assert not list(tmp_path.iterdir()), "the watcher kept a memory of its own"


def test_an_unreadable_last_notice_posts_nothing_and_still_blocks(tmp_path):
    def down():
        raise RuntimeError("down")
    posted = []
    gate = spend.gate(lambda since: [_row("a", 1), _row("b", 2)], 300, tmp_path, latest=down,
                      post=lambda c, t: posted.append(c), clock=lambda: NOW)
    assert "spend cap" in gate() and posted == []


def test_a_notice_that_did_not_land_is_retried_next_cycle(tmp_path):
    server, notes, fails = Server(), [], [1]

    def post(condition, text):
        if fails:
            fails.pop()
            raise RuntimeError("503")
        server.post(condition, text)
    gate = spend.gate(lambda since: [_row("a", 1), _row("b", 2)], 300, tmp_path,
                      latest=server.latest, post=post, notice=notes.append, clock=lambda: NOW)
    gate()
    assert server.posted == [] and "did not land" in notes[0]
    gate()
    gate()
    assert len(server.posted) == 1


def test_older_spend_leaving_the_window_lets_the_next_cycle_start(tmp_path):
    rows = [_row("a", 1), _row("b", 23.9)]
    notes, started = [], []
    assert _gate(rows, tmp_path, notes)() != ""
    rows[1] = _row("b", 24.5)  # now outside the window
    gate = _gate(rows, tmp_path, notes)
    assert gate() == ""
    got = watcher.cycle(View(), directory=tmp_path, start=started.append, log=lambda m: None,
                        gate=gate)
    assert got == ["GRPH-P1", "GRPH-P2"] or got == ["GRPH-P1"]
    assert started[0] == "GRPH-P1"


def test_unreported_child_blocks_until_cleared(tmp_path):
    rows = [{"id": "x", "item_id": "GRPH-9", "tokens_in": None, "tokens_out": None,
             "reported_at": (NOW - timedelta(hours=1)).isoformat()}]
    notes, server = [], Server()
    gate = _gate(rows, tmp_path, notes, server=server)
    assert "GRPH-9" in gate() and gate() != ""
    assert len(notes) == 1 and "GRPH-9" in notes[0]
    assert [c for c, _t, _a in server.posted] == ["unreported:x"]
    spend.clear_unreported(tmp_path, "x")
    assert gate() == ""


def test_unreadable_spend_refuses_the_start(tmp_path):
    def boom(since):
        raise RuntimeError("down")
    gate = spend.gate(boom, 10, tmp_path, latest=Server().latest, post=Server().post,
                      clock=lambda: NOW)
    assert "could not be checked" in gate()


def test_reviews_are_gated_too(tmp_path):
    class RV:
        def reviews(self):
            return [{"id": "GRPH-1", "prd_id": "P", "builder_vendor": "xai", "builder_model": ""}]

        def drain_scopes(self):
            return set()
    minted = []
    got = watcher.review_cycle(RV(), adapter="claude", directory=tmp_path,
                               mint=lambda r: minted.append(r) or "C", start=lambda *a: None,
                               log=lambda m: None, gate=lambda: "cap reached")
    assert got == [] and minted == []


def test_refusals():
    assert "one event" in service.watcher_refusal(["prd-approved", "wait-decision"], 5, "gbagent")
    assert "--cap" in service.watcher_refusal(["prd-approved"], None, "gbagent")
    assert "no token usage" in service.watcher_refusal(["prd-approved"], 5, "no-such-adapter")
    assert service.watcher_refusal(["prd-approved"], 5, "gbagent") == ""


def test_install_refuses_a_watcher_without_a_cap(tmp_path):
    with pytest.raises(Refused, match="--cap"):
        service.make_plan(["--on", "prd-approved", "--repo", str(tmp_path), "--server", "http://x",
                           "--adapter", "gbagent"], kind="systemd")
    with pytest.raises(Refused, match="one event"):
        service.make_plan(["--on", "prd-approved", "--on", "review-ready", "--cap", "9",
                           "--repo", str(tmp_path), "--server", "http://x",
                           "--adapter", "gbagent"], kind="systemd")


@pytest.mark.parametrize("event", ["wait-decision", "stuck"])
def test_install_accepts_a_capped_wait_decision_or_stuck_watcher(tmp_path, event):
    """GRPH-2309: their children post an attempt with tokens, so the cap can be reached. Only
    the ordinary rules (a cap, a reporting adapter) are left."""
    assert service.watcher_refusal([event], 5, "gbagent") == ""
    assert service.watcher_refusal([event], 1000, "agy") == ""
    try:
        service.make_plan(["--on", event, "--cap", "9", "--repo", str(tmp_path),
                           "--server", "http://x", "--adapter", "gbagent"], kind="systemd")
    except Refused as exc:  # tmp_path is no git repository; that refusal is not this test's
        assert "cannot be capped" not in str(exc)
    with pytest.raises(Refused, match="--cap"):
        service.make_plan(["--on", event, "--repo", str(tmp_path), "--server", "http://x",
                           "--adapter", "gbagent"], kind="systemd")


# ---- GRPH-2309: an answer or unstick child's attempt, posted at reap --------------------------

def _owe(directory, key, stdout: str, *, seat_id="seat-1", adapter="claude"):
    import json
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{key}.out").write_text(stdout)
    (directory / f"{key}.attempt").write_text(json.dumps(
        {"seat_id": seat_id, "pid": 0, "out": f"{key}.out", "adapter": adapter,
         "subject": key}))


def test_a_child_with_no_token_record_posts_null_tokens_and_blocks_with_one_notice(tmp_path):
    """D2: no token record is not zero. The attempt is posted with no tokens (the server keeps
    them null), and the next cycles are blocked with ONE notice naming that attempt."""
    _owe(tmp_path, "GRPH-9", "I could not decide.\n")
    posts, logs = [], []
    assert watcher.report_attempts(tmp_path, lambda **kw: posts.append(kw) or {"id": "at_9"},
                                   log=logs.append) == ["GRPH-9"]
    assert posts == [{"enrolment_id": "seat-1", "adapter": "claude"}]
    assert "tokens_in" not in posts[0] and "tokens_out" not in posts[0]
    assert any("reported no tokens" in line for line in logs)
    assert not list(tmp_path.glob("*.attempt")) and not list(tmp_path.glob("*.out"))
    # What the server answers for it, and the cap gate over two cycles:
    rows = [{"id": "at_9", "item_id": None, "tokens_in": None, "tokens_out": None,
             "reported_at": (NOW - timedelta(minutes=5)).isoformat()}]
    notes, server = [], Server()
    gate = _gate(rows, tmp_path, notes, server=server)
    first, second = gate(), gate()
    assert "at_9" in first and first == second
    assert len(notes) == 1 and "at_9" in notes[0]
    assert [c for c, _t, _a in server.posted] == ["unreported:at_9"]


def test_a_childs_tokens_are_read_with_the_adapters_reader(tmp_path):
    from pathlib import Path

    record = (Path(__file__).parent / "fixtures" / "claude_result.json").read_text()
    _owe(tmp_path, "D1--idle", record, seat_id="s1", adapter="claude:opus")
    posts = []
    watcher.report_attempts(tmp_path, lambda **kw: posts.append(kw) or {}, log=lambda _: None)
    assert posts[0]["enrolment_id"] == "s1" and posts[0]["adapter"] == "claude:opus"
    assert posts[0]["tokens_in"] > 0 and posts[0]["tokens_out"] > 0


def test_an_attempt_that_did_not_land_is_kept_and_holds_the_next_start(tmp_path):
    """`post_attempt` answers None when nothing landed: the record stays on disk, and no new
    child starts while spend the cap cannot see is outstanding."""
    _owe(tmp_path, "GRPH-9", "{}")
    logs = []
    assert watcher.report_attempts(tmp_path, lambda **kw: None, log=logs.append) == []
    assert (tmp_path / "GRPH-9.attempt").exists()
    assert "GRPH-9" in watcher.owed_attempts(tmp_path)
    assert watcher.report_attempts(tmp_path, lambda **kw: {}, log=logs.append) == ["GRPH-9"]
    assert watcher.owed_attempts(tmp_path) == ""


def test_a_running_child_owes_nothing_yet(tmp_path, monkeypatch):
    import os
    import json
    _owe(tmp_path, "GRPH-9", "")
    (tmp_path / "GRPH-9.attempt").write_text(json.dumps(
        {"seat_id": "s", "pid": os.getpid(), "out": "GRPH-9.out", "adapter": "claude"}))
    posts = []
    assert watcher.report_attempts(tmp_path, lambda **kw: posts.append(kw)) == []
    assert posts == [] and watcher.owed_attempts(tmp_path) == ""


def test_children_carry_this_watchers_wave_tag():
    """The server counts only seats whose wave starts with the watcher's tag, so a person's own
    drain on the same key (wave `wave`) and another event's watcher are not in this window."""
    assert watcher.child_argv(["--on", "prd-approved", "--wave", "wave"], "P")[-2:] == [
        "--wave", "watch-prd-approved-P"]
    calls = []

    class C:
        def call(self, tool, **kw):
            calls.append((tool, kw))
            return {"agent_id": "A1"} if tool == "register_agent" else {"enrolment_code": "X"}
    watcher.Minter(C(), label="w")({"id": "GRPH-5", "prd_id": "P"})
    wave = [kw for t, kw in calls if t == "mint_enrolment"][0]["wave"]
    assert wave.startswith(watcher.wave_tag(watcher.REVIEW_READY))
    assert not wave.startswith(watcher.wave_tag(watcher.PRD_APPROVED))


def test_clear_spend_command_unblocks_the_named_watcher(tmp_path, monkeypatch, capsys):
    from gbfleet import cli

    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(service, "host", lambda: service.Host(kind="systemd", why=""))
    monkeypatch.setattr(service, "until_args_of", lambda name, kind: (
        ["--on", "prd-approved", "--cap", "300"] if name == "watch" else None))
    rows, notes = [{"id": "x", "item_id": "GRPH-9", "tokens_in": None, "tokens_out": None,
                    "reported_at": (NOW - timedelta(hours=1)).isoformat()}], []
    gate = _gate(rows, tmp_path / "prd-approved", notes)
    assert gate() != ""
    assert cli.main(["service", "clear-spend", "--name", "watch", "x"]) == 0
    assert gate() == ""
    assert cli.main(["service", "clear-spend", "--name", "drain", "x"]) == 2
    assert "not an installed standing watcher" in capsys.readouterr().err


def test_child_argv_drops_the_cap():
    out = watcher.child_argv(["--on", "prd-approved", "--cap", "5", "--repo", "/r"], "P")
    assert "--cap" not in out and "5" not in out


def test_cap_notice_rounds_the_reopen_time_up_to_the_next_minute(tmp_path):
    at = NOW - timedelta(hours=2, seconds=-30)  # drops out at 12:00:30 + 22h... non-minute
    rows = [{"id": "a", "item_id": "GRPH-1", "tokens_in": 400, "tokens_out": 0,
             "reported_at": (NOW - timedelta(hours=23, minutes=59, seconds=-30)).isoformat()}]
    notes = []
    _gate(rows, tmp_path, notes, cap=300)()
    opens = NOW - timedelta(hours=23, minutes=59, seconds=-30) + timedelta(hours=24)
    expect = opens.replace(second=0, microsecond=0) + timedelta(minutes=1)
    assert expect.isoformat(timespec="minutes") in notes[0]
    del at


def test_cap_notice_is_not_repeated_across_a_pause_but_is_after_a_start(tmp_path):
    """Acceptance 2. Every `_gate` is a fresh process (a pause and unpause) on the same server;
    the only memory is the server's latest notice and the starts it has seen."""
    rows, notes, server = [_row("a", 1), _row("b", 2)], [], Server()
    _gate(rows, tmp_path, notes, server=server)()
    _gate(rows, tmp_path, notes, server=server)()  # paused and unpaused, still over the cap
    assert len(server.posted) == 1 and len(notes) == 1
    rows[:] = [_row("a", 30)]
    assert _gate(rows, tmp_path, notes, server=server)() == ""  # under the cap: a start follows
    assert len(server.posted) == 1  # dropping under the cap posts nothing and clears nothing
    rows[:] = [_row("a", 1), _row("b", 2)]
    _gate(rows, tmp_path, notes, server=server)()  # over again, but nothing was started
    assert len(server.posted) == 1
    server.start()
    _gate(rows, tmp_path, notes, server=server)()  # a start, then the cap reached again
    _gate(rows, tmp_path, notes, server=server)()
    assert len(server.posted) == 2 and len(notes) == 2


def test_due_reads_only_the_servers_latest_notice():
    assert spend.due(None, "cap:5")
    assert spend.due({"condition": None}, "cap:5")
    assert not spend.due({"condition": "cap:5", "started_since": False}, "cap:5")
    assert spend.due({"condition": "cap:5", "started_since": True}, "cap:5")
    assert spend.due({"condition": "unreported:x", "started_since": False}, "cap:5")

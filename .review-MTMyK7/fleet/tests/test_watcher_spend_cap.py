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


class Record:
    """The watcher's one drain record (GRPH-2729), in memory."""

    name = "watch-prd-approved"

    def __init__(self):
        self.scopes: list[str] = []

    def prds(self):
        return list(self.scopes)

    def add(self, prd):
        self.scopes.append(prd)

    def remove(self, prd):
        self.scopes.remove(prd)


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


def _gate(rows, tmp_path, notes, cap=300, server=None, strict=False, logs=None):
    server = server if server is not None else Server()
    return spend.gate(lambda since: [r for r in rows if spend._when(r) >= since], cap, tmp_path,
                      latest=server.latest, post=server.post, notice=notes.append,
                      log=(logs.append if logs is not None else lambda text: None),
                      clock=lambda: NOW, strict=strict)


def _unreported(i="x", item="GRPH-9", hours_ago=1):
    return {"id": i, "item_id": item, "tokens_in": None, "tokens_out": None,
            "reported_at": (NOW - timedelta(hours=hours_ago)).isoformat()}


def test_cap_reached_starts_nothing_and_posts_one_notice(tmp_path):
    rows, notes, started, server = [_row("a", 1), _row("b", 2)], [], [], Server()
    gate = _gate(rows, tmp_path, notes, server=server)
    record = Record()
    for i in range(3):
        got = watcher.cycle(View(), directory=tmp_path, start=started.append, log=lambda m: None,
                            record=record, gate=gate)
        # The record is kept in step even under the cap; only the START is held.
        assert got == (["GRPH-P1", "GRPH-P2"] if i == 0 else [])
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
    got = watcher.cycle(View(), directory=tmp_path,
                        start=lambda rec, merge_prds=(): started.append(rec),
                        log=lambda m: None, record=Record(), gate=gate)
    assert got == ["GRPH-P1", "GRPH-P2"]
    assert started == ["watch-prd-approved"]  # one shared drain for both PRDs


def test_unreported_child_blocks_until_cleared_under_strict_spend(tmp_path):
    """--strict-spend is the owner's opt-in to the hold (GRPH-2713): today's behaviour."""
    rows = [_unreported()]
    notes, server = [], Server()
    gate = _gate(rows, tmp_path, notes, server=server, strict=True)
    assert "GRPH-9" in gate() and gate() != ""
    assert len(notes) == 1 and "GRPH-9" in notes[0]
    assert [c for c, _t, _a in server.posted] == ["unreported:x"]
    spend.clear_unreported(tmp_path, "x")
    assert gate() == ""


def test_strict_spend_blocks_where_the_default_warns(tmp_path):
    """GRPH-2713 acceptance: the block with the flag, no block without it, same rows."""
    rows = [_unreported()]
    assert _gate(rows, tmp_path / "default", [], strict=False)() == ""
    assert _gate(rows, tmp_path / "strict", [], strict=True)() != ""


def test_the_gates_own_default_is_warn_not_hold(tmp_path):
    """A caller that passes no `strict` gets the default: warn, not hold. Without this the
    gate's default is untested — every other gate here names it (GRPH-2713)."""
    rows, notes, server = [_unreported()], [], Server()
    gate = spend.gate(lambda since: rows, 300, tmp_path, latest=server.latest,
                      post=server.post, notice=notes.append, clock=lambda: NOW)
    assert gate() == ""
    assert [c for c, _t, _a in server.posted] == ["unreported:x"]


def test_unreported_child_warns_once_and_work_starts_by_default(tmp_path):
    """GRPH-2713: one silent child must not stop every PRD on the watcher. Under the cap,
    work starts, one notice names the attempt and item, and the pass LOG says how many
    children spent unknown — the count is not a notice (it would fire the hook every check).
    Sabotage: make the default strict again — this test goes red."""
    rows = [_row("a", 1), _unreported()]  # 150 measured, under the 300 cap
    notes, logs, started, server = [], [], [], Server()
    gate = _gate(rows, tmp_path, notes, server=server, logs=logs)
    got = watcher.cycle(View(), directory=tmp_path,
                        start=lambda rec, merge_prds=(): started.append(rec),
                        log=lambda m: None, record=Record(), gate=gate)
    assert got and started, "an unreported attempt stopped new work by default"
    assert gate() == ""
    named = [t for t in notes if "attempt x" in t]
    assert len(named) == 1 and "GRPH-9" in named[0]
    assert "spend unknown for one child" in named[0]
    assert "counted as 0 toward the cap" in named[0]
    assert [c for c, _t, _a in server.posted] == ["unreported:x"]
    assert any("1 child(ren)" in t for t in logs), "the pass did not report the unknown count"
    assert not any("child(ren) in the last 24 hours" in t for t in notes), \
        "the per-pass count went through the hook-firing notice"


def test_repeated_checks_do_not_re_notice_a_warned_attempt(tmp_path):
    """The GRPH-2713 bounce: gate() runs before every start, so a count sent through `notice`
    fired the --on-notify hook on every check for the whole 24h window. Once an attempt has
    been warned about, repeated check() calls add no notice — only the per-pass log line."""
    rows, notes, logs, server = [_unreported()], [], [], Server()
    gate = _gate(rows, tmp_path, notes, server=server, logs=logs)
    for _ in range(5):
        assert gate() == ""
    assert len(notes) == 1 and "attempt x" in notes[0], \
        "a repeated check re-noticed an already-warned attempt"
    assert [c for c, _t, _a in server.posted] == ["unreported:x"]
    assert len(logs) == 5 and all("1 child(ren)" in t for t in logs), \
        "the pass count belongs in the log, once per check"


def test_the_unknown_spend_notice_is_not_repeated_while_work_starts(tmp_path):
    """One notice per attempt, not one per cycle: a start makes the server's latest notice
    `started_since`, so the disk record is what keeps the warning once across cycles and
    restarts (a second gate on the same directory is the same watcher restarted)."""
    rows, notes, server = [_unreported()], [], Server()
    assert _gate(rows, tmp_path, notes, server=server)() == ""
    server.start()
    assert _gate(rows, tmp_path, notes, server=server)() == ""
    assert [c for c, _t, _a in server.posted] == ["unreported:x"]
    assert len([t for t in notes if "attempt x" in t]) == 1


def test_the_measured_cap_still_blocks_with_an_unreported_child(tmp_path):
    """The cap is a separate matter: reported spend at the cap blocks either way, and the
    unknown child is still warned about."""
    rows = [_row("a", 1), _row("b", 2), _unreported()]
    notes, server = [], Server()
    gate = _gate(rows, tmp_path, notes, server=server)
    assert "spend cap" in gate()
    assert [c for c, _t, _a in server.posted] == ["unreported:x", "cap:300"]


def test_clear_spend_silences_the_default_warning_too(tmp_path):
    rows, notes, server = [_unreported()], [], Server()
    gate = _gate(rows, tmp_path, notes, server=server)
    spend.clear_unreported(tmp_path, "x")
    assert gate() == ""
    assert server.posted == []
    assert not any("attempt x" in t for t in notes)


def test_an_unknown_notice_that_did_not_land_is_retried_next_cycle(tmp_path):
    rows, notes, fails, server = [_unreported()], [], [1], Server()

    def post(condition, text):
        if fails:
            fails.pop()
            raise RuntimeError("503")
        server.post(condition, text)
    gate = spend.gate(lambda since: rows, 300, tmp_path, latest=server.latest, post=post,
                      notice=notes.append, clock=lambda: NOW)
    gate()
    assert server.posted == [] and any("did not land" in t for t in notes)
    gate()
    assert [c for c, _t, _a in server.posted] == ["unreported:x"]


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


def test_install_accepts_a_watcher_without_a_cap(tmp_path):
    """GRPH-2750. Missing `--cap` is not why install refuses. This directory is not a
    git repository, which still is. Two events are still one watcher too many."""
    with pytest.raises(Refused, match="git repository") as exc:
        service.make_plan(["--on", "prd-approved", "--repo", str(tmp_path), "--server", "http://x",
                           "--adapter", "gbagent"], kind="systemd",
                          binary="/opt/fake/bin/gbfleet")
    assert "--cap TOKENS is required" not in str(exc.value)
    with pytest.raises(Refused, match="one event"):
        service.make_plan(["--on", "prd-approved", "--on", "review-ready", "--cap", "9",
                           "--repo", str(tmp_path), "--server", "http://x",
                           "--adapter", "gbagent"], kind="systemd")


@pytest.mark.parametrize("event", ["wait-decision", "stuck"])
def test_install_accepts_a_capped_wait_decision_or_stuck_watcher(tmp_path, event):
    """GRPH-2309: their children post an attempt with tokens, so a cap can be reached.
    GRPH-2750: a cap is optional. What remains is a reporting adapter, and a directory
    that is not a git repository."""
    assert service.watcher_refusal([event], 5, "gbagent") == ""
    assert service.watcher_refusal([event], 1000, "agy") == ""
    try:
        service.make_plan(["--on", event, "--cap", "9", "--repo", str(tmp_path),
                           "--server", "http://x", "--adapter", "gbagent"], kind="systemd")
    except Refused as exc:  # tmp_path is no git repository; that refusal is not this test's
        assert "cannot be capped" not in str(exc)
        assert "--cap TOKENS is required" not in str(exc)
    with pytest.raises(Refused, match="git repository") as missing:
        service.make_plan(["--on", event, "--repo", str(tmp_path), "--server", "http://x",
                           "--adapter", "gbagent"], kind="systemd",
                          binary="/opt/fake/bin/gbfleet")
    assert "--cap TOKENS is required" not in str(missing.value)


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
    them null), and under --strict-spend the next cycles are blocked with ONE notice naming
    that attempt (the default warns instead — GRPH-2713, tested above)."""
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
    gate = _gate(rows, tmp_path, notes, server=server, strict=True)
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
    assert watcher.child_argv(["--on", "prd-approved", "--wave", "wave"],
                              "watch-prd-approved")[-2:] == [
        "--wave", "watch-prd-approved-shared"]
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
    rows, notes = [_unreported()], []
    gate = _gate(rows, tmp_path / "prd-approved", notes, strict=True)
    assert gate() != ""
    assert cli.main(["service", "clear-spend", "--name", "watch", "x"]) == 0
    assert gate() == ""
    assert cli.main(["service", "clear-spend", "--name", "drain", "x"]) == 2
    assert "not an installed standing watcher" in capsys.readouterr().err


def test_three_unreported_attempts_are_named_and_one_clear_starts_the_next_cycle(
        tmp_path, monkeypatch):
    """GRPH-2737. The notice before the clear names all three, and one `clear-spend` call —
    the command, not the function it calls — lets the next cycle start work.

    Sabotage: have `_clear_spend` pass only the first id through. This test goes red while
    `clear_unreported` itself still accepts several ids."""
    from gbfleet import cli

    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(service, "host", lambda: service.Host(kind="systemd", why=""))
    monkeypatch.setattr(service, "until_args_of", lambda name, kind: (
        ["--on", "prd-approved", "--cap", "300"] if name == "watch" else None))
    rows = [_unreported("a", "GRPH-1"), _unreported("b", "GRPH-2"), _unreported("c", "GRPH-3")]
    notes, started, server = [], [], Server()
    directory = tmp_path / "prd-approved"
    gate = _gate(rows, directory, notes, server=server, strict=True)
    record = Record()

    def start(rec):
        started.append(rec)

    watcher.cycle(View(), directory=directory, start=start, log=lambda m: None,
                  record=record, gate=gate)
    assert started == [], "the hold let a cycle start with three unreported attempts"
    assert len(notes) == 1 and "3 children" in notes[0]
    for attempt in ("a", "b", "c"):
        assert f"attempt {attempt}" in notes[0]
    assert [c for c, _t, _a in server.posted] == ["unreported:a,b,c"]
    assert cli.main(["service", "clear-spend", "--name", "watch", "a", "b", "c"]) == 0
    started.clear()
    watcher.cycle(View(), directory=directory, start=start, log=lambda m: None,
                  record=record, gate=gate)
    assert started == ["watch-prd-approved"]


def _watch_unit(name, kind):
    if name != "watch":
        return None
    return ["--on", "prd-approved", "--server", "http://ledger", "--project", "agentledger",
            "--cap", "300"]


def _freeze_list_clock(monkeypatch, cli):
    """`clear-spend --list` reads the real clock. The rows in this file are stamped at NOW."""

    class Clock:
        @staticmethod
        def now(tz=None):
            return NOW

    monkeypatch.setattr(cli, "datetime", Clock)


def test_clear_spend_list_prints_the_window_and_clears_nothing(tmp_path, monkeypatch, capsys):
    """`--list` is a read. Sabotage: have it call `clear_unreported` — the cleared set grows
    and this test goes red."""
    from gbfleet import cli

    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(service, "host", lambda: service.Host(kind="systemd", why=""))
    monkeypatch.setattr(service, "until_args_of", _watch_unit)
    monkeypatch.setattr(service, "credential_path", lambda name, kind: tmp_path / "watch.env")
    monkeypatch.setattr("gbfleet.teardown.read_key", lambda path: "k")
    rows = [_unreported("newer", "GRPH-2", hours_ago=1), _row("ok", 1),
            _unreported("older", "GRPH-1", hours_ago=4),
            _unreported("gone", "GRPH-9", hours_ago=1)]
    spend.clear_unreported(tmp_path / "prd-approved", "gone")
    seen = {}

    class Fake:
        def __init__(self, **kwargs):
            seen["key"] = kwargs.get("api_key")
            seen["server"] = kwargs.get("base_url")
            seen["project"] = kwargs.get("project_id")

        def get_watcher_attempts(self, since, prefix):
            seen["since"] = since
            seen["prefix"] = prefix
            return rows

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr(cli, "Graphban", Fake)
    _freeze_list_clock(monkeypatch, cli)
    assert cli.main(["service", "clear-spend", "--name", "watch", "--list"]) == 0
    out = capsys.readouterr().out
    assert "2 unreported attempts in the last 24 hours:" in out
    assert out.index("older") < out.index("newer")
    assert "GRPH-1" in out and "GRPH-2" in out
    assert "gone" not in out and "ok" not in out
    assert "clear them with: gbfleet service clear-spend --name watch older newer" in out
    assert spend.cleared(tmp_path / "prd-approved") == {"gone"}
    assert seen["prefix"] == watcher.wave_tag("prd-approved")
    assert seen["server"] == "http://ledger" and seen["project"] == "agentledger"
    assert seen["key"] == "k" and seen["closed"] is True


def test_clear_spend_list_says_zero_when_the_window_was_read(tmp_path, monkeypatch, capsys):
    from gbfleet import cli

    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(service, "host", lambda: service.Host(kind="systemd", why=""))
    monkeypatch.setattr(service, "until_args_of", _watch_unit)
    monkeypatch.setattr(service, "credential_path", lambda name, kind: tmp_path / "watch.env")
    monkeypatch.setattr("gbfleet.teardown.read_key", lambda path: "k")

    class Fake:
        def __init__(self, **kwargs):
            pass

        def get_watcher_attempts(self, since, prefix):
            return [_row("ok", 1)]

        def close(self):
            pass

    monkeypatch.setattr(cli, "Graphban", Fake)
    _freeze_list_clock(monkeypatch, cli)
    assert cli.main(["service", "clear-spend", "--name", "watch", "--list"]) == 0
    assert capsys.readouterr().out.strip() == "0 unreported attempts in the last 24 hours"


def test_clear_spend_list_refuses_a_window_it_could_not_read(tmp_path, monkeypatch, capsys):
    from gbfleet import cli
    from gbfleet.client import ObservationRefused

    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(service, "host", lambda: service.Host(kind="systemd", why=""))
    monkeypatch.setattr(service, "until_args_of", _watch_unit)
    monkeypatch.setattr(service, "credential_path", lambda name, kind: tmp_path / "watch.env")
    monkeypatch.setattr("gbfleet.teardown.read_key", lambda path: "k")

    class Fake:
        def __init__(self, **kwargs):
            pass

        def get_watcher_attempts(self, since, prefix):
            raise ObservationRefused("down")

        def close(self):
            pass

    monkeypatch.setattr(cli, "Graphban", Fake)
    assert cli.main(["service", "clear-spend", "--name", "watch", "--list"]) == 1
    err = capsys.readouterr().err
    assert "could not be read" in err and "nothing was cleared" in err
    assert "0 unreported" not in err
    assert spend.cleared(tmp_path / "prd-approved") == set()


def test_clear_spend_list_with_ids_clears_nothing(tmp_path, monkeypatch, capsys):
    from gbfleet import cli

    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(service, "host", lambda: service.Host(kind="systemd", why=""))
    monkeypatch.setattr(service, "until_args_of", _watch_unit)

    def refuse(**kwargs):
        raise AssertionError("a refused --list must not open a client")

    monkeypatch.setattr(cli, "Graphban", refuse)
    assert cli.main(["service", "clear-spend", "--name", "watch", "--list", "a"]) == 2
    assert "clears nothing" in capsys.readouterr().err
    assert spend.cleared(tmp_path / "prd-approved") == set()


def test_child_argv_drops_the_cap():
    out = watcher.child_argv(["--on", "prd-approved", "--cap", "5", "--repo", "/r"], "P")
    assert "--cap" not in out and "5" not in out


def test_child_argv_drops_strict_spend():
    """The hold is the watcher's; the drain it starts has no watcher gate (GRPH-2713)."""
    out = watcher.child_argv(["--on", "prd-approved", "--cap", "5", "--strict-spend",
                              "--repo", "/r"], "P")
    assert "--strict-spend" not in out


def test_install_refuses_strict_spend_without_on(tmp_path):
    with pytest.raises(Refused, match="--strict-spend"):
        service.make_plan(["--strict-spend", "--repo", str(tmp_path), "--server", "http://x",
                           "--adapter", "gbagent"], kind="systemd")


def test_install_carries_strict_spend_for_a_watcher(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "repo_root", lambda root: root)
    plan = service.make_plan(["--on", "prd-approved", "--cap", "9", "--strict-spend",
                              "--repo", str(tmp_path), "--server", "http://x",
                              "--adapter", "gbagent"], name="watch", kind="systemd")
    assert "--strict-spend" in plan.until_args


def test_until_refuses_strict_spend_without_on(monkeypatch, capsys):
    from gbfleet import cli

    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    assert cli.main(["until", "--strict-spend", "--server", "http://x",
                     "--adapter", "gbagent", "--repo", "/r"]) == 2
    assert "--strict-spend needs --on" in capsys.readouterr().err


@pytest.mark.parametrize("flag,expected", [(["--strict-spend"], True), ([], False)])
def test_watch_wires_strict_spend_into_the_gate(tmp_path, monkeypatch, flag, expected):
    """The CALL, not only the callee: a `strict` parameter `_watch` drops is the old hold
    silently back for every installed watcher (GRPH-2713)."""
    from gbfleet import cli

    captured = {}

    def fake_gate(fetch, cap, directory, **kw):
        captured.update(kw)
        return lambda: ""

    class C:
        def __init__(self, *a, **kw):
            pass

        def close(self):
            pass
    monkeypatch.setattr(spend, "gate", fake_gate)
    monkeypatch.setattr(cli, "Graphban", C)
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(watcher, "watch", lambda *a, **kw: None)
    args = cli.build_parser().parse_args(
        ["until", "--on", "prd-approved", "--cap", "5", *flag,
         "--server", "http://x", "--adapter", "claude", "--repo", str(tmp_path)])
    args.on, args._argv = "prd-approved", []
    assert cli._watch(args, "k") == 0
    assert captured["strict"] is expected


def test_watch_wires_the_pass_count_to_a_log_that_does_not_fire_the_hook(tmp_path, monkeypatch):
    """The CALL, not only the callee (GRPH-2713 bounce): `_watch` must hand the gate a `log`
    that prints without pushing --on-notify, while `notice` still fires it. Sabotage: wire
    `log` to the same hook-firing callback as `notice` and this test goes red."""
    from gbfleet import cli

    captured, fired = {}, []
    monkeypatch.setattr(service, "hook_for", lambda command: fired.append)

    def fake_gate(fetch, cap, directory, **kw):
        captured.update(kw)
        return lambda: ""

    class C:
        def __init__(self, *a, **kw):
            pass

        def close(self):
            pass
    monkeypatch.setattr(spend, "gate", fake_gate)
    monkeypatch.setattr(cli, "Graphban", C)
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(watcher, "watch", lambda *a, **kw: None)
    args = cli.build_parser().parse_args(
        ["until", "--on", "prd-approved", "--cap", "5", "--on-notify", "echo",
         "--server", "http://x", "--adapter", "claude", "--repo", str(tmp_path)])
    args.on, args._argv = "prd-approved", []
    assert cli._watch(args, "k") == 0
    assert "log" in captured and "notice" in captured
    captured["log"]("spend unknown for 1 child(ren)")
    assert fired == [], "the per-pass count fired the --on-notify hook"
    captured["notice"]("spend unknown for one child")
    assert len(fired) == 1 and fired[0]["event"] == "watcher_spend_cap"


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


# ---- GRPH-2746: the deployment's fleet_spend_cap binds a watcher that named no --cap -----------

NONE = {"deployment": None, "org": None, "org_basis": "the project has no org"}


def test_the_lowest_stated_limit_binds_and_a_bool_is_not_a_ceiling():
    assert spend.binding(800, 500, 1000) == (500, "org")
    assert spend.binding(400, 500, None) == (400, "deployment")
    assert spend.binding(None, None, 200) == (200, "--cap")
    assert spend.binding(None, None, None) == (None, "")
    assert spend.binding(True, None, None) == (None, "")
    assert spend.binding(0, 500, None) == (0, "deployment")  # 0 stops; it is not "unset"
    assert spend.binding(None, None, 0) == (None, "")  # --cap below 1 is unstated
    assert spend.binding(100, 100, 100) == (100, "--cap")


def test_a_run_without_a_cap_is_allowed_and_the_default_still_names_one():
    """`until` and `make_plan` pass `cap_required=False` (GRPH-2746, GRPH-2750). The
    function default is still the old required-cap sentence: deleting that argument
    from `make_plan` puts it back. An unknown name with no cap is still refused. A
    known adapter that reports nothing is GRPH-2747, below."""
    assert service.watcher_refusal(["review-ready"], None, "gbagent", cap_required=False) == ""
    assert "--cap TOKENS is required" in service.watcher_refusal(
        ["review-ready"], None, "gbagent")
    assert "no token usage" in service.watcher_refusal(
        ["review-ready"], None, "no-such-adapter", cap_required=False)


def test_a_silent_adapter_with_no_cap_installs_and_runs_and_a_cap_is_refused(git_repo):
    """GRPH-2747. No limit stated: cursor-agent installs and a run is not refused.
    `--cap` on that adapter is still refused. Sabotage: refuse every non-reporting
    adapter again inside `watcher_refusal` and both the install and the run fail."""
    assert service.watcher_refusal(
        ["review-ready"], None, "cursor-agent", cap_required=False) == ""
    assert service.watcher_refusal(["review-ready"], None, "cursor-agent") == ""
    assert "no token usage" in service.watcher_refusal(["review-ready"], 500, "cursor-agent")
    assert "no token usage" in service.watcher_refusal(
        ["stuck"], 500, "cursor-agent", cap_required=False)
    plan = service.make_plan(
        ["--on", "stuck", "--repo", str(git_repo), "--server", "http://x",
         "--adapter", "cursor-agent"],
        kind="systemd", binary="/opt/fake/bin/gbfleet")
    assert "--cap" not in plan.until_args
    assert "--adapter" in plan.until_args and "cursor-agent" in plan.until_args
    with pytest.raises(Refused, match="no token usage"):
        service.make_plan(
            ["--on", "stuck", "--cap", "500", "--repo", str(git_repo), "--server", "http://x",
             "--adapter", "cursor-agent"],
            kind="systemd", binary="/opt/fake/bin/gbfleet")
    # GRPH-2750: a reporting adapter installs with no --cap too.
    reporting = service.make_plan(
        ["--on", "stuck", "--repo", str(git_repo), "--server", "http://x",
         "--adapter", "gbagent"],
        kind="systemd", binary="/opt/fake/bin/gbfleet")
    assert "--cap" not in reporting.until_args


def test_no_ceiling_logs_unreported_attempts_and_does_not_read_them_as_zero(tmp_path):
    """GRPH-2747. A silent adapter's attempts are unreported in the pass log, work
    starts, and `--strict-spend` is still the hold. Sabotage: drop the no-ceiling
    branch in `gate` and this log is empty while the start still returns ""."""
    rows = [_unreported()]
    logs, notes = [], []
    gate = spend.gate(lambda since: rows, None, tmp_path, limits=lambda: dict(NONE),
                      latest=Server().latest, post=Server().post, notice=notes.append,
                      log=logs.append, clock=lambda: NOW, reports=False,
                      adapter="cursor-agent")
    assert gate() == "" and notes == []
    assert logs == ["spend unknown for 1 child(ren) in the last 24 hours; unreported, not zero"]
    assert not any("counted as 0" in line for line in logs)
    held = spend.gate(lambda since: rows, None, tmp_path, strict=True, limits=lambda: dict(NONE),
                      latest=Server().latest, post=Server().post, log=logs.append,
                      clock=lambda: NOW, reports=False, adapter="cursor-agent")
    assert "no token report" in held()


def test_review_ready_on_a_silent_adapter_starts_and_logs_unreported(tmp_path):
    """The CALL. `watch_reviews` runs the gate, so a no-ceiling cycle with an
    unreported attempt both starts the reviewer and logs it as unreported.
    Drop the log from `gate` and the start still happens while this log is missing."""
    rows = [_unreported()]
    logs, started = [], []
    gate = spend.gate(lambda since: rows, None, tmp_path, limits=lambda: dict(NONE),
                      latest=Server().latest, post=Server().post, clock=lambda: NOW,
                      log=logs.append, reports=False, adapter="cursor-agent")

    class View:
        def reviews(self):
            return [{"id": "GRPH-1", "prd_id": "P", "builder_vendor": "xai",
                     "builder_model": ""}]

        def drain_scopes(self):
            return set()

    class Proc:
        def poll(self):
            return 0

    def start(item, code):
        started.append(item)
        return Proc()

    watcher.watch_reviews(View(), adapter="cursor-agent", model="", directory=tmp_path,
                          mint=lambda row: "CODE", start=start, every=1, log=logs.append,
                          sleep=lambda s: None, gate=gate)
    assert started == ["GRPH-1"]
    assert any("unreported, not zero" in line for line in logs)
    assert any(line == "watcher: no spend cap" for line in logs)


def test_until_on_a_silent_adapter_runs_without_a_cap_and_refuses_one(monkeypatch, tmp_path, capsys):
    """The CALL from `until`. A cursor-agent watcher with no `--cap` reaches the loop.
    The same adapter with `--cap` is refused before any watch starts."""
    from gbfleet import cli

    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    seen = {}

    def fake_watch(args, key):
        seen["cap"] = args.cap
        seen["adapter"] = args.adapter
        seen["on"] = args.on
        return 0

    monkeypatch.setattr(cli, "_watch", fake_watch)
    rc = cli.main(["until", "--on", "review-ready", "--server", "http://x",
                   "--adapter", "cursor-agent", "--repo", str(tmp_path)])
    assert rc == 0, capsys.readouterr().err
    assert seen == {"cap": None, "adapter": "cursor-agent", "on": "review-ready"}
    seen.clear()
    rc = cli.main(["until", "--on", "review-ready", "--cap", "500", "--server", "http://x",
                   "--adapter", "cursor-agent", "--repo", str(tmp_path)])
    err = capsys.readouterr().err
    assert rc == 2 and "no token usage" in err and seen == {}


def test_no_limit_anywhere_starts_past_any_total_and_says_no_spend_cap(tmp_path):
    """Acceptance. Spend in the window is still read; it just does not stop a start."""
    rows = [_row("a", 1, tin=10_000_000, tout=10_000_000)]
    notes, logs = [], []
    gate = spend.gate(lambda since: rows, None, tmp_path, limits=lambda: dict(NONE),
                      latest=Server().latest, post=Server().post, notice=notes.append,
                      clock=lambda: NOW)
    watcher.open_cycle(gate, logs.append)
    assert logs == ["watcher: no spend cap"]
    assert gate() == "" and notes == []


def test_the_deployment_ceiling_stops_a_watcher_that_named_no_cap(tmp_path):
    rows = [_row("a", 1, tin=900, tout=200)]  # 1100
    notes, logs = [], []
    gate = spend.gate(lambda since: rows, None, tmp_path,
                      limits=lambda: {"deployment": 1000, "org": None, "org_basis": "no org"},
                      latest=Server().latest, post=Server().post, notice=notes.append,
                      clock=lambda: NOW)
    watcher.open_cycle(gate, logs.append)
    assert logs == ["watcher: spend cap 1000 (the deployment limit)"]
    reason = gate()
    assert "1000" in reason and "the deployment limit binds" in reason and "100 over" in reason
    assert notes == [reason]


def test_the_limits_are_read_once_a_cycle_and_a_failed_read_is_not_no_cap(tmp_path):
    """Part 6: one fetch per cycle, not one per check. A missing field is unread, the same
    as a raise: neither may log "no spend cap"."""
    reads = {"n": 0}
    body = {"deployment": None, "org": None}

    def limits():
        reads["n"] += 1
        return dict(body)

    rows = [_row("a", 1)]  # 150 tokens: under nothing, over a ceiling of 5
    gate = spend.gate(lambda since: rows, None, tmp_path, limits=limits,
                      latest=Server().latest, post=Server().post, clock=lambda: NOW)
    gate.begin_cycle()
    assert gate.start_line() == "watcher: no spend cap"
    assert gate() == "" and gate() == "" and reads["n"] == 1
    body["deployment"] = 5  # invisible until the next cycle
    assert gate() == "" and reads["n"] == 1
    gate.begin_cycle()
    assert gate.start_line() == "" and reads["n"] == 1
    blocked = gate()
    assert reads["n"] == 2 and "5" in blocked and "deployment" in blocked

    def down():
        raise RuntimeError("down")

    logs = []
    broken = spend.gate(lambda since: [], None, tmp_path, limits=down,
                        latest=Server().latest, post=Server().post, clock=lambda: NOW)
    watcher.open_cycle(broken, logs.append)
    assert "could not be read" in broken() and "down" in broken()
    assert not any("no spend cap" in line for line in logs)

    logs = []
    omitted = spend.gate(lambda since: [], None, tmp_path, limits=lambda: {"org": None},
                         latest=Server().latest, post=Server().post, clock=lambda: NOW)
    watcher.open_cycle(omitted, logs.append)
    assert "could not be read" in omitted()
    assert not any("no spend cap" in line for line in logs)


def test_strict_still_holds_when_nothing_caps_spend(tmp_path):
    rows = [_unreported()]
    common = dict(latest=Server().latest, post=Server().post, clock=lambda: NOW,
                  limits=lambda: dict(NONE))
    held = spend.gate(lambda since: rows, None, tmp_path, strict=True, **common)
    assert "no token report" in held()
    free = spend.gate(lambda since: rows, None, tmp_path, strict=False, **common)
    assert free() == ""


def test_prd_approved_reads_the_limits_once_a_cycle(tmp_path):
    """The same call on the prd-approved loop. Drop `open_cycle` from `watch` and the
    start line is missing and the second poll reuses the first cycle's ceiling."""
    reads = {"n": 0}

    def limits():
        reads["n"] += 1
        return dict(NONE)

    logs, started = [], []
    gate = spend.gate(lambda since: [], None, tmp_path, limits=limits,
                      latest=Server().latest, post=Server().post, clock=lambda: NOW)

    class Proc:
        def __init__(self, alive):
            self.left = alive

        def poll(self):
            if self.left:
                self.left -= 1
                return None
            return 0

    def start(name):
        started.append(name)
        return Proc(1 if len(started) == 1 else 0)

    watcher.watch(View(), directory=tmp_path, start=start, every=1, log=logs.append,
                  sleep=lambda s: None, gate=gate, record=Record())
    assert started[:1] == ["watch-prd-approved"]
    assert sum(line == "watcher: no spend cap" for line in logs) == 1
    assert reads["n"] == 2


def test_review_ready_with_no_cap_starts_and_reads_the_limits_once_a_cycle(tmp_path):
    """The CALL. `watch_reviews` opens a cycle before each poll, so the start line is said
    once and the limits are fetched once per cycle that might start a child. Drop
    `open_cycle` from `watch_reviews` and this stays silent, with one fetch for both polls.
    """
    reads = {"n": 0}

    def limits():
        reads["n"] += 1
        return dict(NONE)

    rows = [_row("a", 1, tin=10_000_000, tout=10_000_000)]
    logs, started = [], []
    gate = spend.gate(lambda since: rows, None, tmp_path, limits=limits,
                      latest=Server().latest, post=Server().post, clock=lambda: NOW)

    class View:
        def reviews(self):
            return [{"id": "GRPH-1", "prd_id": "P", "builder_vendor": "xai",
                     "builder_model": ""}]

        def drain_scopes(self):
            return set()

    class Proc:
        def __init__(self, alive):
            self.left = alive

        def poll(self):
            if self.left:
                self.left -= 1
                return None
            return 0

    def start(item, code):
        started.append(item)
        return Proc(1 if len(started) == 1 else 0)

    watcher.watch_reviews(View(), adapter="claude", model="sonnet", directory=tmp_path,
                          mint=lambda row: "CODE", start=start, every=1, log=logs.append,
                          sleep=lambda s: None, gate=gate)
    assert started == ["GRPH-1", "GRPH-1"]
    assert sum(line == "watcher: no spend cap" for line in logs) == 1
    assert reads["n"] == 2


def test_until_on_review_ready_with_no_cap_is_not_refused(monkeypatch, tmp_path, capsys):
    from gbfleet import cli

    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    seen = {}

    def fake_watch(args, key):
        seen["cap"] = args.cap
        seen["on"] = args.on
        return 0

    monkeypatch.setattr(cli, "_watch", fake_watch)
    rc = cli.main(["until", "--on", "review-ready", "--server", "http://x",
                   "--adapter", "gbagent", "--repo", str(tmp_path)])
    assert rc == 0, capsys.readouterr().err
    assert seen == {"cap": None, "on": "review-ready"}
    assert "--cap TOKENS is required" not in capsys.readouterr().err


def test_watch_wires_the_limits_read_into_the_gate(tmp_path, monkeypatch):
    """The CALL, not only the callee: a `limits` argument `_watch` drops leaves a run with
    no `--cap` reading "limits were not read" and starting nothing."""
    from gbfleet import cli

    captured = {}

    def fake_gate(fetch, cap, directory, **kw):
        captured["cap"] = cap
        captured["limits"] = kw.get("limits")
        captured["reports"] = kw.get("reports")
        captured["adapter"] = kw.get("adapter")
        return lambda: ""

    class C:
        def __init__(self, *a, **kw):
            pass

        def close(self):
            pass

        def get_spend_limits(self):
            return {"deployment": None, "org": None, "org_basis": "none stated"}

    monkeypatch.setattr(spend, "gate", fake_gate)
    monkeypatch.setattr(cli, "Graphban", C)
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(watcher, "watch", lambda *a, **kw: None)
    args = cli.build_parser().parse_args(
        ["until", "--on", "prd-approved", "--server", "http://x",
         "--adapter", "gbagent", "--repo", str(tmp_path)])
    args.on, args._argv = "prd-approved", []
    assert cli._watch(args, "k") == 0
    assert captured["cap"] is None
    assert captured["reports"] is True and captured["adapter"] == "gbagent"
    got = captured["limits"]()
    assert got["deployment"] is None and got["org"] is None


# ---- GRPH-2748: overage from timing is tolerated; the org budget is what pauses ------------


def _review_view():
    class View:
        def reviews(self):
            return [{"id": "GRPH-1", "prd_id": "P", "builder_vendor": "xai",
                     "builder_model": ""}]

        def drain_scopes(self):
            return set()

    return View()


def _org_limits(org):
    return {"deployment": None, "org": org, "org_basis": "sum of 1 entitlement"}


def test_an_org_budget_of_1000_with_no_cap_pauses_and_names_the_org(tmp_path):
    """Acceptance. No `--cap`. The org's token_budget is 1000 and the window has
    reached 1000, so `watch_reviews` starts nothing. The notice names the org
    limit as the cause. Sabotage: skip the `gate()` check in `review_cycle` and
    the child starts; drop `org` from `binding` and the start line says there
    is no spend cap."""
    rows = [_row("a", 1, tin=1000, tout=0)]
    notes, logs, started, server = [], [], [], Server()
    gate = spend.gate(lambda since: rows, None, tmp_path, limits=lambda: _org_limits(1000),
                      latest=server.latest, post=server.post, notice=notes.append,
                      clock=lambda: NOW)

    def start(item, code):
        started.append(item)

        class Finished:
            def poll(self):
                return 0

        return Finished()

    watcher.watch_reviews(_review_view(), adapter="claude", model="sonnet", directory=tmp_path,
                          mint=lambda row: "CODE", start=start, every=1, log=logs.append,
                          sleep=lambda s: None, gate=gate)
    assert started == []
    assert any(line == "watcher: spend cap 1000 (the org limit)" for line in logs)
    assert notes and "the org limit binds" in notes[0] and "1000 spent" in notes[0]
    assert " over" not in notes[0]
    assert [c for c, _t, _a in server.posted] == ["cap:1000"]
    assert any("GRPH-1 waiting:" in line and "the org limit binds" in line for line in logs)
    assert not any("no spend cap" in line for line in logs)


def test_a_child_started_under_the_org_limit_may_finish_over_it(tmp_path):
    """Part 5. No `--cap`. The org budget is 5000 and the window holds 400, so
    the first cycle starts a reviewer. While that child still runs the org
    lowers the budget to 1000 and the child's tokens land, taking the window
    to 1600. The next cycle starts nothing. The notice names the org limit and
    states the overage (600 over). The child already running is left to finish.
    Sabotage: stop calling `begin_cycle` and the second cycle keeps 5000 and
    starts again; drop the overage from the notice and `600 over` is absent."""
    body = _org_limits(5000)
    rows = [_row("prior", 1, tin=400, tout=0)]
    reads = {"n": 0}
    notes, logs, started, server = [], [], [], Server()

    def limits():
        reads["n"] += 1
        return dict(body)

    gate = spend.gate(lambda since: list(rows), None, tmp_path, limits=limits,
                      latest=server.latest, post=server.post, notice=notes.append,
                      clock=lambda: NOW)

    class Proc:
        def __init__(self):
            self.polls = 0

        def poll(self):
            self.polls += 1
            if self.polls == 1:
                # Still running. The org lowers the limit under this child, and
                # the attempt that will put the window past that limit lands
                # before the next cycle decides whether to start another.
                body["org"] = 1000
                rows.append(_row("child", 0, tin=1200, tout=0))
                return None
            return 0

    def start(item, code):
        started.append(item)
        # A second start means the next cycle did not pause. That child exits
        # immediately so the loop ends and the assertion below can fail;
        # leaving it alive would keep the watcher up forever.
        if len(started) > 1:
            class Finished:
                def poll(self):
                    return 0

            return Finished()
        return Proc()

    watcher.watch_reviews(_review_view(), adapter="claude", model="sonnet", directory=tmp_path,
                          mint=lambda row: "CODE", start=start, every=1, log=logs.append,
                          sleep=lambda s: None, gate=gate)
    assert started == ["GRPH-1"]
    assert reads["n"] == 2, "the lowered org limit was not read on the next cycle"
    assert notes and "600 over" in notes[-1] and "the org limit binds" in notes[-1]
    assert "1000" in notes[-1]
    assert [c for c, _t, _a in server.posted] == ["cap:1000:600"]
    assert any("GRPH-1 waiting:" in line and "600 over" in line for line in logs)
    assert not any("no spend cap" in line for line in logs)


def test_a_further_overage_without_a_new_start_reposts_the_notice(tmp_path):
    """The posted notice states the current overage. Reaching the org budget
    posts once, with no overage to state. A child that then finishes further
    over — no start in between — posts again naming the new amount. The same
    amount posts nothing more, so a pause while still that far over is quiet.
    Sabotage: pin the key at `cap:<N>` and the second post never happens."""
    rows = [_row("a", 1, tin=1000, tout=0)]
    notes, server = [], Server()
    gate = spend.gate(lambda since: list(rows), None, tmp_path, limits=lambda: _org_limits(1000),
                      latest=server.latest, post=server.post, notice=notes.append,
                      clock=lambda: NOW)
    gate.begin_cycle()
    first = gate()
    assert "1000 spent" in first and "the org limit binds" in first and " over" not in first
    assert [c for c, _t, _a in server.posted] == ["cap:1000"]
    rows.append(_row("child", 0, tin=500, tout=0))
    second = gate()
    assert "1500 spent" in second and "500 over" in second and "the org limit binds" in second
    assert [c for c, _t, _a in server.posted] == ["cap:1000", "cap:1000:500"]
    assert gate() == second
    assert len(server.posted) == 2 and len(notes) == 2


def test_a_silent_adapter_is_handed_to_the_gate_as_not_reporting(tmp_path, monkeypatch):
    """The CALL from `_watch`. A cursor-agent run passes `reports=False`. Dropping
    the argument leaves the gate's default, which counts a silent window as zero
    and would start work under an org limit."""
    from gbfleet import cli

    captured = {}

    def fake_gate(fetch, cap, directory, **kw):
        captured["reports"] = kw.get("reports")
        captured["adapter"] = kw.get("adapter")
        return lambda: ""

    class C:
        def __init__(self, *a, **kw):
            pass

        def close(self):
            pass

        def get_spend_limits(self):
            return {"deployment": None, "org": None, "org_basis": "none stated"}

    monkeypatch.setattr(spend, "gate", fake_gate)
    monkeypatch.setattr(cli, "Graphban", C)
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(watcher, "watch", lambda *a, **kw: None)
    args = cli.build_parser().parse_args(
        ["until", "--on", "prd-approved", "--server", "http://x",
         "--adapter", "cursor-agent", "--repo", str(tmp_path)])
    args.on, args._argv = "prd-approved", []
    assert cli._watch(args, "k") == 0
    assert captured["reports"] is False and captured["adapter"] == "cursor-agent"


def test_the_spend_gate_wrapper_reads_a_limit_that_appears_on_the_next_cycle(tmp_path):
    """`_spend_gate` itself. A bare `lambda: owed or gate()` drops `begin_cycle`,
    so the first "no ceiling" read stays cached and a later org limit never pauses.
    The call from `_watch` is the next test. Sabotage: stop copying the hooks in
    `_spend_gate` and this second check is ""."""
    from gbfleet import cli

    body = {"deployment": None, "org": None}
    reads = {"n": 0}

    def limits():
        reads["n"] += 1
        return dict(body)

    inner = spend.gate(lambda since: [], None, tmp_path, limits=limits,
                       latest=Server().latest, post=Server().post, clock=lambda: NOW,
                       reports=False, adapter="cursor-agent")
    wrapped = cli._spend_gate(tmp_path, inner)
    logs = []
    watcher.open_cycle(wrapped, logs.append)
    assert wrapped() == ""
    assert logs == ["watcher: no spend cap"]
    body["org"] = 1000
    watcher.open_cycle(wrapped, logs.append)
    reason = wrapped()
    assert reads["n"] == 2
    assert "cursor-agent" in reason and "the org limit" in reason and "unseen" in reason
    assert wrapped() == reason  # the same ceiling posts once


def test_watch_hands_watch_a_gate_that_pauses_when_an_org_limit_appears(tmp_path, monkeypatch):
    """The CALL from `_watch` into `watch`. The gate `watch` receives is run
    through `open_cycle` twice: no org limit, then org=1000. The second check
    pauses the silent adapter and the first cycle's start line says there is
    no spend cap. Sabotage: pass `gate=lambda: owed_attempts(directory) or gate()`
    and the start line is missing, the limits are read once, and the second
    check is ""."""
    from gbfleet import cli

    body = {"deployment": None, "org": None}
    reads = {"n": 0}
    captured = {}

    class C:
        def __init__(self, *a, **kw):
            pass

        def close(self):
            pass

        def get_spend_limits(self):
            reads["n"] += 1
            return dict(body)

        def get_watcher_attempts(self, since, tag):
            return []

        def get_cap_notice(self, tag):
            return {"condition": None, "posted_at": None, "started_since": False}

        def post_drain_notice(self, **kw):
            return None

    def fake_watch(*a, **kw):
        captured["gate"] = kw.get("gate")

    monkeypatch.setattr(cli, "Graphban", C)
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(watcher, "watch", fake_watch)
    args = cli.build_parser().parse_args(
        ["until", "--on", "prd-approved", "--server", "http://x",
         "--adapter", "cursor-agent", "--repo", str(tmp_path)])
    args.on, args._argv = "prd-approved", []
    assert cli._watch(args, "k") == 0
    gate = captured["gate"]
    assert callable(getattr(gate, "begin_cycle", None))
    assert callable(getattr(gate, "start_line", None))
    logs = []
    watcher.open_cycle(gate, logs.append)
    assert gate() == ""
    assert logs == ["watcher: no spend cap"]
    body["org"] = 1000
    watcher.open_cycle(gate, logs.append)
    reason = gate()
    assert reads["n"] == 2
    assert "cursor-agent" in reason and "the org limit" in reason and "unseen" in reason
    assert gate() == reason  # the same ceiling posts once


def _run_reviews(tmp_path, rows, *, cap, limits, reports=True, adapter_name="claude"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    notes, logs, started, server = [], [], [], Server()
    gate = spend.gate(lambda since: rows, cap, tmp_path, limits=limits,
                      latest=server.latest, post=server.post, notice=notes.append,
                      clock=lambda: NOW, reports=reports, adapter=adapter_name)

    def start(item, code):
        started.append(item)

        class Finished:
            def poll(self):
                return 0

        return Finished()

    watcher.watch_reviews(_review_view(), adapter=adapter_name, model="sonnet",
                          directory=tmp_path, mint=lambda row: "CODE", start=start,
                          every=1, log=logs.append, sleep=lambda s: None, gate=gate)
    return started, notes, logs, server


def test_the_lower_of_cap_and_the_org_pauses_and_names_which(tmp_path):
    """Acceptance. `--cap 500` and an org limit of 1000 pauses at 500 and names
    `--cap`. `--cap 2000` and an org limit of 1000 pauses at 1000 and names the
    org. Under the lower limit the reviewer starts. Sabotage: drop `own` from
    `binding` and 500 spent starts; drop `org` and 1000 spent starts."""
    def org():
        return {"deployment": None, "org": 1000, "org_basis": "sum of 1 entitlement"}

    started, notes, logs, server = _run_reviews(
        tmp_path, [_row("a", 1, tin=500, tout=0)], cap=500, limits=org)
    assert started == []
    assert notes and "the --cap limit binds" in notes[0] and "500 spent" in notes[0]
    assert "the org limit binds" not in notes[0]
    assert any(line == "watcher: spend cap 500 (the --cap limit)" for line in logs)
    assert [c for c, _t, _a in server.posted] == ["cap:500"]

    started, notes, logs, server = _run_reviews(
        tmp_path / "under", [_row("a", 1, tin=400, tout=0)], cap=500, limits=org)
    assert started == ["GRPH-1"] and notes == []

    started, notes, logs, server = _run_reviews(
        tmp_path / "org", [_row("a", 1, tin=1000, tout=0)], cap=2000, limits=org)
    assert started == []
    assert notes and "the org limit binds" in notes[0] and "1000 spent" in notes[0]
    assert "the --cap limit binds" not in notes[0]
    assert any(line == "watcher: spend cap 1000 (the org limit)" for line in logs)
    assert [c for c, _t, _a in server.posted] == ["cap:1000"]

    started, notes, logs, _server = _run_reviews(
        tmp_path / "under-org", [_row("a", 1, tin=900, tout=0)], cap=2000, limits=org)
    assert started == ["GRPH-1"] and notes == []


def test_a_silent_adapter_pauses_when_a_ceiling_is_in_force_and_names_it(tmp_path):
    """GRPH-2749. No tokens in the window. An org limit, a deployment limit, or
    `--cap` each pause `watch_reviews` on cursor-agent, and the notice names that
    limit. The same org limit on an adapter that reports still starts, because
    the measured total is under it. Sabotage: drop the `not reports` branch and
    the silent watcher starts while the notice is empty."""
    def org():
        return {"deployment": None, "org": 1000, "org_basis": "one entitlement"}

    started, notes, logs, server = _run_reviews(
        tmp_path, [], cap=None, limits=org, reports=False, adapter_name="cursor-agent")
    assert started == []
    assert notes and "cursor-agent" in notes[0] and "the org limit of 1000" in notes[0]
    assert "unseen" in notes[0]
    assert "counted as 0" not in notes[0]
    assert [c for c, _t, _a in server.posted] == ["silent:org:1000"]
    assert any("GRPH-1 waiting:" in line and "unseen" in line for line in logs)
    assert any(line == "watcher: spend cap 1000 (the org limit)" for line in logs)

    started, notes, logs, server = _run_reviews(
        tmp_path / "dep", [], cap=None, reports=False, adapter_name="cursor-agent",
        limits=lambda: {"deployment": 800, "org": None, "org_basis": "no org"})
    assert started == []
    assert "the deployment limit of 800" in notes[0] and "unseen" in notes[0]
    assert [c for c, _t, _a in server.posted] == ["silent:deployment:800"]

    started, notes, logs, server = _run_reviews(
        tmp_path / "cap", [], cap=500, reports=False, adapter_name="cursor-agent",
        limits=lambda: dict(NONE))
    assert started == []
    assert "the --cap limit of 500" in notes[0] and "unseen" in notes[0]
    assert [c for c, _t, _a in server.posted] == ["silent:--cap:500"]

    # A reporting adapter under the same org limit, with nothing spent, starts.
    started, notes, _logs, server = _run_reviews(
        tmp_path / "reports", [], cap=None, limits=org, reports=True, adapter_name="claude")
    assert started == ["GRPH-1"] and notes == [] and server.posted == []


def test_an_org_limit_that_appears_later_pauses_the_silent_adapter(tmp_path):
    """The limit was absent when the watcher started, so the first cycle starts
    a reviewer. The org then sets a budget while that child still runs. The next
    cycle starts nothing and the notice names the org. Sabotage: stop calling
    `begin_cycle` and the second cycle keeps "no ceiling" and starts again."""
    body = dict(NONE)
    notes, logs, started, server = [], [], [], Server()
    gate = spend.gate(lambda since: [], None, tmp_path, limits=lambda: dict(body),
                      latest=server.latest, post=server.post, notice=notes.append,
                      clock=lambda: NOW, reports=False, adapter="cursor-agent")

    class Proc:
        def __init__(self):
            self.polls = 0

        def poll(self):
            self.polls += 1
            if self.polls == 1:
                body["org"] = 1000
                return None
            return 0

    def start(item, code):
        started.append(item)
        if len(started) > 1:
            class Finished:
                def poll(self):
                    return 0

            return Finished()
        return Proc()

    watcher.watch_reviews(_review_view(), adapter="cursor-agent", model="",
                          directory=tmp_path, mint=lambda row: "CODE", start=start,
                          every=1, log=logs.append, sleep=lambda s: None, gate=gate)
    assert started == ["GRPH-1"]
    assert notes and "the org limit of 1000" in notes[-1] and "unseen" in notes[-1]
    assert "cursor-agent" in notes[-1]
    assert [c for c, _t, _a in server.posted] == ["silent:org:1000"]
    assert any("GRPH-1 waiting:" in line and "unseen" in line for line in logs)
    assert any(line == "watcher: no spend cap" for line in logs)
    assert not any("counted as 0" in line for line in logs)


def test_a_failed_limit_read_starts_nothing_and_the_next_cycle_reads_again(tmp_path):
    """A read that raises starts nothing and the log says why. It is not "no
    spend cap", and it is not a silent-adapter pause. The next cycle reads
    again: with no ceiling, the check allows a start. Sabotage: treat the
    exception as no ceiling and the first cycle starts the child."""
    state = {"fail": True}
    reads = {"n": 0}

    def limits():
        reads["n"] += 1
        if state["fail"]:
            raise RuntimeError("org down")
        return dict(NONE)

    notes, logs, started, server = [], [], [], Server()
    gate = spend.gate(lambda since: [], None, tmp_path, limits=limits,
                      latest=server.latest, post=server.post, notice=notes.append,
                      clock=lambda: NOW, reports=False, adapter="cursor-agent")

    def start(item, code):
        started.append(item)

        class Finished:
            def poll(self):
                return 0

        return Finished()

    watcher.watch_reviews(_review_view(), adapter="cursor-agent", model="",
                          directory=tmp_path, mint=lambda row: "CODE", start=start,
                          every=1, log=logs.append, sleep=lambda s: None, gate=gate)
    assert started == [] and notes == [] and server.posted == []
    assert any("could not be read" in line and "org down" in line for line in logs)
    assert not any("no spend cap" in line for line in logs)
    assert not any("unseen" in line for line in logs)
    # The start line already spoke, and it spoke the failure. The next cycle
    # reads again and, with no ceiling, starts the reviewer.
    state["fail"] = False
    watcher.watch_reviews(_review_view(), adapter="cursor-agent", model="",
                          directory=tmp_path, mint=lambda row: "CODE", start=start,
                          every=1, log=logs.append, sleep=lambda s: None, gate=gate)
    assert started == ["GRPH-1"]
    assert reads["n"] == 2
    assert not any("unseen" in line for line in logs)


def test_a_limits_reply_that_omits_a_ceiling_is_refused():
    import httpx

    from gbfleet.client import Graphban, ObservationRefused

    def handler(request):
        assert request.url.path == "/api/fleet/spend-limits"
        return httpx.Response(200, json={"org": None})

    client = Graphban("http://x", "k", transport=httpx.MockTransport(handler))
    with pytest.raises(ObservationRefused, match="deployment and org"):
        client.get_spend_limits()

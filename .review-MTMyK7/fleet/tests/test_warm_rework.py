"""GRPH-2447 (P125 Warm rework, part 1) — a bounce resumes the builder's own session.

The acceptance, driven through `_spawn_one` (the drain's one spawn call) with a fake adapter:

- A bounced item whose builder session is within the window and whose adapter supports
  resume is resumed in that session with the bounce reason.
- Past the window, or on an adapter without resume, a fresh child is started with the notes
  of every earlier attempt in its instruction.

`_start` is replaced by a stand-in that does what `start_one` does with a launch factory —
writes the real instruction file, calls the factory, and "starts" what it returns — so no
process and no git worktree is needed. The server half (the resume count on the attempt
record) is pinned in `backend/tests/test_warm_rework.py`.

Sabotage: make `warm.decide` always answer fresh. The resume test fails.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import adapters, observe, supervisor, until as until_mod, until_delegate, warm
from gbfleet.adapters.claude import POINTER, ClaudeCode
from gbfleet.adapters.codex import Codex
from gbfleet.adapters.grok import Grok
from gbfleet.seat import Seat
from gbfleet.spawn import Launch
from gbfleet.supervisor import Limits, Wave, _report_exits
from gbfleet.worktree import Worktree

SESSION = "0f6d1c2e-5a55-4c1c-9a57-2a2f3b1f8c11"
REASON = "the migration's downgrade drops the wrong column; fix it and add the test"
NOTES = ("first attempt: built the route, tests not written", "second attempt: lease lapsed")
NOW = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)


class _Fake(adapters.Adapter):
    """An adapter that can resume, and records every resume it is asked for."""

    name = "fake"
    vendor = "test"
    binary = "fake"
    resumes = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, Path]] = []

    def resume(self, launch, session_id, cwd):
        self.calls.append((session_id, Path(cwd)))
        return replace(launch, argv=[*launch.argv, "--resume", session_id])

    def context_full(self, stdout, stderr):
        return "context window exceeded" if "CONTEXT WINDOW EXCEEDED" in stdout else ""

    @staticmethod
    def session_facts(stdout):
        return {"session_id": SESSION} if stdout else {}


class _NoResume(adapters.Adapter):
    name = "plain"
    vendor = "test"
    binary = "plain"


@pytest.fixture
def fake(monkeypatch):
    impl = _Fake()
    monkeypatch.setitem(adapters.ADAPTERS, "fake", impl)
    monkeypatch.setitem(adapters.ADAPTERS, "plain", _NoResume())
    monkeypatch.delenv("GBFLEET_RESUME_WINDOW", raising=False)
    return impl


def _session(*, age: timedelta = timedelta(minutes=30), adapter: str = "fake", resumes=0,
             context_full: bool = False) -> dict:
    return {"attempt_id": "at_1", "session_id": SESSION, "adapter": adapter,
            "last_turn_at": (NOW - age).isoformat(), "resumes": resumes,
            "context_full": context_full}


def _rework(**session) -> warm.Rework:
    return warm.Rework(item="GRPH-9", reason=REASON, session=_session(**session), notes=NOTES)


class _Planner:
    def __init__(self) -> None:
        self.posts: list[dict] = []

    def post_attempt(self, **payload):
        self.posts.append(payload)
        return {"id": "at_2"}


class _Drain:
    """One `_spawn_one` call: what it launched, and the turn each launch was handed."""

    def __init__(self, tmp_path: Path, monkeypatch, *, adapter: str = "fake",
                 conflicts: list[str] | None = None, gone: bool | str = False) -> None:
        self.tmp = tmp_path
        self.adapter = adapter
        self.conflicts = conflicts or []
        #: True, or the text the resumed child left behind (GRPH-2450): its resume starts
        #: no child. True is claude's measured "session not found" line.
        self.gone = gone
        self.launches: list[Launch] = []
        self.turns: list[str] = []
        self.events: list[tuple[str, dict]] = []
        self.wave = Wave()
        self.planner = _Planner()
        self.seat = Seat(code="WORKER-7F3K", server_url="http://gb.invalid", api_key="k",
                         item="GRPH-9")
        self.tree = Worktree(path=tmp_path, branch="gb/w-3", repo=tmp_path,
                             behind_ref="origin/main" if conflicts else "",
                             behind_conflicts=list(self.conflicts))
        monkeypatch.setattr(until_delegate, "_start", self._start)
        monkeypatch.setattr(until_delegate, "item_status", lambda planner: {})
        monkeypatch.setattr(observe, "emit", lambda name, **kw: self.events.append((name, kw)))
        monkeypatch.setattr(warm, "_now", lambda: NOW.timestamp())

    def _inner(self, seat, tree, instruction_file, debug_file=None) -> Launch:
        return Launch(adapter=self.adapter, argv=[self.adapter, "run"],
                      seat_path=self.tmp / "seat.json", config={}, instruction="",
                      stdin_file=instruction_file)

    def _start(self, wave, seats, launch_factory, repo, workspace, wave_name, client, limits,
               **kw):
        seat = seats[0]
        path = supervisor._instruction_file(self.tree, seat, wave_name)
        launch = launch_factory(seat, self.tree, path, None)
        self.launches.append(launch)
        self.turns.append(Path(launch.stdin_file).read_text(encoding="utf-8"))
        if self.gone is not False and "--resume" in launch.argv:
            # What `_start` records for a child that exits before registering.
            said = (self.gone if isinstance(self.gone, str)
                    else f"No conversation found with session ID: {SESSION}")
            wave.failures.append("w-3: adapter 'fake': child exited 1 before registering\n"
                                 f"{said}")
            wave.unredeemed.append(f"{seat.code}: child exited 1 before registering")
            wave.unused_seats += 1
            wave.adapters.unregistered(launch.adapter, "No conversation found")
            return kw["into"]
        child = SimpleNamespace(branch=self.tree.branch, adapter=launch.adapter)
        wave.spawned.append(child)
        kw["into"].append(child)
        return kw["into"]

    def spawn(self, rework: warm.Rework | None) -> None:
        until_mod._spawn_one(
            self.wave, [], set(), lambda: None, self.seat, self._inner, self.tmp, self.tmp,
            "w", None, Limits(max_workers=1), self.planner, False, rework=rework,
        )

    def named(self, event: str) -> list[dict]:
        return [kw for name, kw in self.events if name == event]


# ---- the acceptance ---------------------------------------------------------------------------

def test_a_bounce_within_the_window_resumes_the_builders_session_with_the_reason(
        tmp_path, monkeypatch, fake):
    """Acceptance 1. The resume call names the recorded session, and the session's next turn
    is the bounce reason. Sabotage: `warm.decide` always fresh — no resume call is made."""
    drain = _Drain(tmp_path, monkeypatch)
    drain.spawn(_rework())

    assert fake.calls == [(SESSION, tmp_path)], "the adapter's resume, on that exact session"
    (launch,), (turn,) = drain.launches, drain.turns
    assert launch.argv[-2:] == ["--resume", SESSION]
    assert REASON in turn
    # A resumed child is a new process on a new seat: it still has to register.
    assert "enrolment_code='WORKER-7F3K'" in turn and turn.index(REASON) < turn.index(
        "enrolment_code=")
    # The resume is on the item's attempt record, so the count survives a drain restart.
    assert drain.planner.posts == [
        {"enrolment_code": "WORKER-7F3K", "adapter": "fake", "resumed_session": SESSION}]
    assert drain.named("warm_resume")[0]["session"] == SESSION
    assert len(drain.wave.spawned) == 1


def test_past_the_window_a_fresh_child_gets_the_notes_of_every_earlier_attempt(
        tmp_path, monkeypatch, fake):
    """Acceptance 2, first case. 2h01m after the session's last turn: no resume."""
    drain = _Drain(tmp_path, monkeypatch)
    drain.spawn(_rework(age=timedelta(hours=2, minutes=1)))

    assert fake.calls == []
    (launch,), (turn,) = drain.launches, drain.turns
    assert "--resume" not in launch.argv
    assert drain.planner.posts == [], "no resume was recorded"
    for note in NOTES:  # every earlier attempt, not only the last one
        assert note in turn
    assert REASON in turn
    assert turn.startswith("Register with `register_agent`"), "a fresh child's own instruction"
    assert "past the 2h00m window" in drain.named("warm_fresh")[0]["detail"]


def test_an_adapter_without_resume_starts_a_fresh_child_with_the_notes(
        tmp_path, monkeypatch, fake):
    """Acceptance 2, second case. The session is recent, and the adapter cannot resume."""
    drain = _Drain(tmp_path, monkeypatch, adapter="plain")
    drain.spawn(_rework(adapter="plain"))

    assert fake.calls == []
    assert "--resume" not in drain.launches[0].argv
    assert all(note in drain.turns[0] for note in NOTES)
    assert "adapter plain has no resume" in drain.named("warm_fresh")[0]["detail"]


def test_just_inside_the_window_still_resumes(tmp_path, monkeypatch, fake):
    drain = _Drain(tmp_path, monkeypatch)
    drain.spawn(_rework(age=timedelta(hours=1, minutes=59)))
    assert fake.calls == [(SESSION, tmp_path)]


# ---- the resume turn (parts 3 and 7) ----------------------------------------------------------

def test_a_conflicting_merge_is_resumed_anyway_and_named_before_the_bounce(
        tmp_path, monkeypatch, fake):
    """The drain never force-merges: the session is resumed and told which files conflict,
    the conflict first and the bounce second."""
    drain = _Drain(tmp_path, monkeypatch, conflicts=["fleet/src/gbfleet/until.py", "AGENTS.md"])
    drain.spawn(_rework())

    assert fake.calls == [(SESSION, tmp_path)], "resumed, conflict or not"
    turn = drain.turns[0]
    first, second = turn.index("1. First, the merge conflict"), turn.index("2. Then, the bounce")
    assert first < turn.index("- fleet/src/gbfleet/until.py") < turn.index("- AGENTS.md") < second
    assert second < turn.index(REASON)
    assert "no rebase, no force-push" in turn


def test_changed_files_are_a_list_of_paths():
    turn = warm.resume_turn(_rework(), worktree="/w/t", branch="gb/w-3",
                            changed=warm.Changed(ref="origin/main", paths=(
                                "backend/app/models/__init__.py", "docs/api-reference.md")),
                            instruction="REGISTER")
    assert "- backend/app/models/__init__.py\n- docs/api-reference.md" in turn
    assert "paths only" in turn and "diff" not in turn
    assert turn.index("1. The bounce") < turn.index("- backend/app/models/__init__.py")
    assert turn.endswith("REGISTER")


# ---- the cap, the context signal and every "cannot tell" (parts 5, 6, 8) ----------------------

@pytest.mark.parametrize("session, why", [
    ({"resumes": 2}, "already resumed 2 times"),
    ({"context_full": True}, "context is full"),
    ({"adapter": "claude"}, "belongs to claude"),
    ({"resumes": None}, "no resume count"),
])
def test_what_starts_a_fresh_child_with_the_notes(tmp_path, monkeypatch, fake, session, why):
    """A third resume on one item, a full context, another adapter's session, and a ledger
    that reports no count each start fresh — and the fresh child gets every note."""
    drain = _Drain(tmp_path, monkeypatch)
    drain.spawn(_rework(**session))

    assert fake.calls == []
    assert all(note in drain.turns[0] for note in NOTES)
    assert why in drain.named("warm_fresh")[0]["detail"]


def test_a_second_resume_is_still_a_resume(tmp_path, monkeypatch, fake):
    drain = _Drain(tmp_path, monkeypatch)
    drain.spawn(_rework(resumes=1))
    assert fake.calls == [(SESSION, tmp_path)]
    assert drain.named("warm_resume")[0]["resumes"] == 2


def test_decide_is_fresh_whenever_it_cannot_tell(fake):
    now = NOW.timestamp()
    assert warm.decide(_rework(), "fake", now=now) == warm.Decision(True, session_id=SESSION)
    no_time = replace(_rework(), session={**_session(), "last_turn_at": None})
    assert "last-turn time" in warm.decide(no_time, "fake", now=now).why
    garbled = replace(_rework(), session={**_session(), "last_turn_at": "yesterday"})
    assert not warm.decide(garbled, "fake", now=now).resume
    assert "no adapter session" in warm.decide(
        replace(_rework(), session=None), "fake", now=now).why
    # An item that was not sent back is never resumed, session or not.
    assert not warm.decide(replace(_rework(), reason=""), "fake", now=now).resume
    assert not warm.decide(None, "fake", now=now).resume
    assert not warm.decide(_rework(), "no-such-adapter", now=now).resume


def test_the_window_is_two_hours_unless_the_environment_names_one(monkeypatch, fake):
    assert warm.window() == 7200.0
    monkeypatch.setenv("GBFLEET_RESUME_WINDOW", "600")
    assert warm.window() == 600.0
    now = NOW.timestamp()
    assert not warm.decide(_rework(age=timedelta(minutes=30)), "fake", now=now).resume
    assert warm.decide(_rework(age=timedelta(minutes=5)), "fake", now=now).resume
    for bad in ("0", "-5", "soon"):
        monkeypatch.setenv("GBFLEET_RESUME_WINDOW", bad)
        assert warm.window() == 7200.0


def test_the_adapters_own_context_signal_reaches_the_exit_post(fake):
    """`context_full` is whatever the adapter's module read off its CLI; the drain computes
    nothing. Posted only when the adapter said so."""
    posts: list[dict] = []
    client = SimpleNamespace(post_attempt=lambda **payload: posts.append(payload))

    def child(stdout: str):
        return SimpleNamespace(
            running=False, reported=False, process=SimpleNamespace(poll=lambda: 1),
            stdout_text=lambda: stdout, tail=lambda *a, **k: "", adapter="fake",
            seat_id="seat-1", binary_version="", started_at=0.0, turn_budget=None,
            diff_shape=None, stopped_because=None, model="", branch="gb/w-3")

    _report_exits([child("error: CONTEXT WINDOW EXCEEDED")], client)
    _report_exits([child("done")], client)
    assert posts[0]["context_full"] is True and posts[0]["session_id"] == SESSION
    assert "context_full" not in posts[1]
    # No such signal on the base class: it matches nothing, and the cap is the only limit.
    assert adapters.context_full("plain", "context window exceeded", "") == ""
    assert adapters.context_full("no-such-adapter", "x", "y") == ""


# ---- a resume that starts nothing (part 10) ---------------------------------------------------

def test_a_resume_that_starts_no_child_falls_back_to_a_fresh_one_on_the_same_seat(
        tmp_path, monkeypatch, fake):
    """The adapter no longer holds the session: the resumed child exits without registering.
    The drain starts a fresh child with the notes, on the seat that was never redeemed, and
    does not count the lost session against the adapter."""
    drain = _Drain(tmp_path, monkeypatch, gone=True)
    drain.spawn(_rework())

    resumed, fresh = drain.launches
    assert "--resume" in resumed.argv and "--resume" not in fresh.argv
    assert all(note in drain.turns[1] for note in NOTES)
    assert SESSION not in " ".join(fresh.argv), "a fresh child never writes to that session"
    assert len(drain.wave.spawned) == 1
    assert drain.wave.failures == [] and drain.wave.unredeemed == []
    assert drain.wave.unused_seats == 0
    assert drain.wave.adapters.streak.get("fake", 0) == 0
    assert SESSION in drain.named("warm_resume_failed")[0]["detail"]
    assert "treated as gone" in drain.named("warm_fresh")[0]["detail"]


# ---- which host holds the session (GRPH-3101) -------------------------------------------------

HERE, ELSEWHERE = "aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"


def _on_host(rework: warm.Rework, host: str | None) -> warm.Rework:
    return replace(rework, session={**rework.session, "host": host})


def test_a_session_from_another_host_starts_fresh_on_the_first_launch(
        tmp_path, monkeypatch, fake):
    """Acceptance 1 and 3. No `--resume` launch is made, whatever the local store says.
    Sabotage: drop the host comparison from `warm.decide` and a resume is launched."""
    monkeypatch.setattr(fake, "holds_session", lambda sid, env: True, raising=False)
    drain = _Drain(tmp_path, monkeypatch)
    monkeypatch.setattr(until_delegate, "saved_host_id", lambda: HERE)
    monkeypatch.setattr(supervisor, "saved_host_id", lambda: HERE)
    drain.spawn(_on_host(_rework(), ELSEWHERE))

    assert fake.calls == [] and drain.planner.posts == []
    (launch,), (turn,) = drain.launches, drain.turns
    assert "--resume" not in launch.argv
    assert REASON in turn and all(note in turn for note in NOTES)
    assert drain.named("warm_resume") == [] and drain.named("warm_resume_failed") == []
    (fresh,) = drain.named("warm_fresh")
    assert "belongs to another host" in fresh["detail"] and ELSEWHERE in fresh["detail"]


def test_a_session_from_this_host_is_resumed_without_asking_the_store(
        tmp_path, monkeypatch, fake):
    """Acceptance 4."""
    asked: list[str] = []
    monkeypatch.setattr(fake, "holds_session",
                        lambda sid, env: asked.append(sid) or False, raising=False)
    monkeypatch.setattr(supervisor, "saved_host_id", lambda: HERE)
    drain = _Drain(tmp_path, monkeypatch)
    drain.spawn(_on_host(_rework(), HERE))
    assert fake.calls == [(SESSION, tmp_path)] and asked == []
    assert drain.named("warm_fresh") == []


@pytest.mark.parametrize("held, resumed", [(False, False), (True, True), (None, True)])
def test_a_session_with_no_recorded_host_is_looked_for_locally(
        tmp_path, monkeypatch, fake, held, resumed):
    """Acceptance 2 and 3. Only a store that was read and lacks the session starts fresh;
    an adapter that cannot tell resumes as before.
    Sabotage: drop `held=` from `warm.factory`'s `decide` call and the first case resumes."""
    monkeypatch.setattr(fake, "holds_session", lambda sid, env: held, raising=False)
    drain = _Drain(tmp_path, monkeypatch)
    drain.spawn(_on_host(_rework(), None))
    assert len(drain.launches) == 1
    assert fake.calls == ([(SESSION, tmp_path)] if resumed else [])
    if not resumed:
        (fresh,) = drain.named("warm_fresh")
        assert "is not on this host" in fresh["detail"] and SESSION in fresh["detail"]
        assert all(note in drain.turns[0] for note in NOTES)


def test_a_host_id_that_cannot_be_read_falls_back_to_the_store(monkeypatch, fake):
    def unreadable():
        raise OSError("read-only home")

    monkeypatch.setattr(supervisor, "saved_host_id", unreadable)
    rework, now = _on_host(_rework(), ELSEWHERE), NOW.timestamp()
    assert "is not on this host" in warm.decide(rework, "fake", now=now,
                                                held=lambda sid: False).why
    assert warm.decide(rework, "fake", now=now, held=lambda sid: True).resume


def test_the_exit_post_names_the_host_that_ran_the_session(monkeypatch, fake):
    """Sabotage: drop `session_host` from `supervisor._session_post`."""
    monkeypatch.setattr(supervisor, "saved_host_id", lambda: HERE)
    child = SimpleNamespace(adapter="fake", stdout_text=lambda: "done",
                            tail=lambda *a, **k: "")
    post = supervisor._session_post(child)
    assert (post["session_id"], post["session_host"]) == (SESSION, HERE)


@pytest.mark.parametrize("adapter, variable, stored", [
    ("claude", "CLAUDE_CONFIG_DIR", f"projects/-w-line-3/{SESSION}.jsonl"),
    ("codex", "CODEX_HOME", f"sessions/2026/12/25/rollout-2026-12-25T13-10-38-{SESSION}.jsonl"),
    ("grok", "GROK_HOME", f"sessions/%2Fw%2Fline-3/{SESSION}/chat_history.jsonl"),
])
def test_each_real_adapter_looks_where_its_cli_keeps_sessions(
        tmp_path, monkeypatch, adapter, variable, stored):
    """The layouts are the ones claude, codex and grok left on the measuring host. The
    child's own environment names the store, so a selected login is looked up in its own."""
    monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    launch = replace(_launch([adapter], tmp_path), adapter=adapter)
    assert adapters.holds_session(launch, SESSION) is False, "no store at all holds nothing"

    path = tmp_path / "home" / f".{adapter}" / stored
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    assert adapters.holds_session(launch, SESSION) is True
    assert adapters.holds_session(launch, SESSION[:-1] + "0") is False
    assert adapters.holds_session(launch, "*") is False, "an id is not a pattern"
    assert adapters.holds_session(launch, f"../{SESSION}") is False
    other = replace(launch, env={variable: str(tmp_path / "other")})
    assert adapters.holds_session(other, SESSION) is False


def test_a_store_that_cannot_be_read_is_cannot_tell(tmp_path):
    (tmp_path / "file").write_text("")
    assert adapters.stored_under(tmp_path / "file", "*/{id}", SESSION) is None
    launch = _launch(["x"], tmp_path)
    assert adapters.holds_session(replace(launch, adapter="no-such-adapter"), SESSION) is None
    assert adapters.holds_session(replace(launch, adapter="qwen-code"), SESSION) is None


# ---- a first build is untouched ---------------------------------------------------------------

def test_a_first_build_gets_the_instruction_it_always_got(tmp_path, monkeypatch, fake):
    drain = _Drain(tmp_path, monkeypatch)
    drain.spawn(None)
    plain = supervisor.instruction_for(drain.seat, tmp_path, "gb/w-3")
    assert drain.turns == [plain]
    assert drain.planner.posts == [] and drain.events == []
    assert warm.read("GRPH-9", {"id": "GRPH-9", "brief": {"attempts": [], "session": None},
                                "evidence": [{"kind": "note", "detail": "planner note"}]}) is None
    inner = lambda *a, **k: None  # noqa: E731
    assert warm.factory(inner, None) is inner


def test_an_item_that_was_not_bounced_is_not_resumed_but_keeps_its_notes(
        tmp_path, monkeypatch, fake):
    """A stranded attempt left a session and notes, and nobody sent the item back."""
    drain = _Drain(tmp_path, monkeypatch)
    drain.spawn(replace(_rework(), reason=""))
    assert fake.calls == []
    assert all(note in drain.turns[0] for note in NOTES)
    assert drain.named("warm_fresh") == [], "not a bounce, so nothing to say about resuming"


# ---- where the rework is read -----------------------------------------------------------------

def test_the_rework_is_read_at_delegation_before_any_launch_post(tmp_path):
    """`_delegate_next` hands back what the ledger held when it read the item — the session,
    the bounce reason and every note — and `failover` passes it to the spawn."""
    details = {
        "id": "GRPH-9", "status": "next", "blocker": "", "bounce_reason": REASON,
        "evidence": [{"kind": "note", "detail": NOTES[0]},
                     {"kind": "test", "detail": "12 passed"},
                     {"kind": "note", "detail": NOTES[1]}],
        "brief": {"lane": {"value": "backend"}, "tier": {"value": "cheap"}, "blocked_by": [],
                  "attempts": [{"outcome": "bounced"}], "session": _session()},
    }

    class _Ledger:
        def call(self, tool, **kw):
            if tool == "collision_clusters":
                return {"clusters": [{"items": ["GRPH-9"]}]}
            if tool == "get_item_details":
                return dict(details)
            if tool == "related_work":
                return {"results": []}
            if tool == "delegate":
                return {"enrolment_code": "WORKER-X", "bound_only": True}
            raise AssertionError(tool)

    flags: dict = {}
    seed, _code, _want = until_mod._delegate_next(
        _Ledger(), "GRPH-A1", "w", set(), None, repo=tmp_path, base="", bound_out=flags)
    assert seed == "GRPH-9"
    assert flags["rework"].row["bounce_reason"] == REASON
    assert replace(flags["rework"], row={}) == warm.Rework(
        item="GRPH-9", reason=REASON, session=_session(), notes=NOTES)


def test_the_drain_loop_resumes_a_bounced_seed(git_repo, tmp_path, scripts, state, monkeypatch,
                                               fake):
    """The whole loop, not its parts: `until.run` reads the bounced item, delegates it, and
    the child it starts is the builder's session resumed with the bounce reason.
    Sabotage: drop `rework=` from `failover`'s `_spawn_one` call and no resume is made."""
    from tests.test_until import KEY, _clients, _factory

    monkeypatch.setattr(warm, "_now", lambda: NOW.timestamp())
    turns: list[str] = []
    real = warm._rewrite
    monkeypatch.setattr(warm, "_rewrite",
                        lambda path, text: (turns.append(text), real(path, text))[1])
    workspace = tmp_path / "ws"
    posts: list = []
    planner, supervisor_client = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7"]], delegations=[], bound_seats=True,
        item_details={"GRPH-7": {
            "bounce_reason": REASON,
            "evidence": [{"kind": "note", "detail": NOTES[0]}],
            "brief": {"lane": {"value": "backend", "basis": []},
                      "tier": {"value": "cheap", "basis": "none"}, "text": "Item seed",
                      "attempts": [{"outcome": "bounced"}], "session": _session()},
        }},
    )
    post = planner.post_attempt
    monkeypatch.setattr(type(planner), "post_attempt",
                        lambda self, **payload: (posts.append(payload), post(**payload))[1])
    result = until_mod.run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor_client,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
    )

    assert result.spawned == 1, result.detail
    assert [sid for sid, _cwd in fake.calls] == [SESSION]
    assert fake.calls[0][1].parent == workspace, "resumed in the rework's own worktree"
    (turn,) = turns
    assert REASON in turn and "enrolment_code='WORKER-BOUND1'" in turn
    assert {"enrolment_code": "WORKER-BOUND1", "adapter": "fake",
            "resumed_session": SESSION} in posts


# ---- the two real adapters --------------------------------------------------------------------

def _launch(argv: list[str], tmp_path: Path) -> Launch:
    return Launch(adapter="x", argv=argv, seat_path=tmp_path / "seat.json", config={},
                  instruction="", stdin_file=tmp_path / "instruction")


def test_claude_resumes_with_its_flag_before_the_prompt(tmp_path):
    claude = ClaudeCode()
    assert claude.resumes and adapters.supports_resume("claude")
    launch = _launch(["/bin/claude", "--print", "--model", "opus", POINTER], tmp_path)
    resumed = claude.resume(launch, SESSION, tmp_path)
    assert resumed.argv == ["/bin/claude", "--print", "--model", "opus",
                            "--resume", SESSION, POINTER]
    assert resumed.stdin_file == launch.stdin_file, "the turn still arrives on stdin"
    assert "--fork-session" not in resumed.argv
    # An argv this adapter did not build is not resumed on a guess.
    assert claude.resume(_launch(["/bin/claude", "--print"], tmp_path), SESSION, tmp_path) is None
    assert claude.resume(resumed, SESSION, tmp_path) is None


def test_codex_keeps_its_session_and_resumes_it_in_the_new_worktree(tmp_path):
    codex = Codex()
    assert codex.resumes and adapters.supports_resume("codex")
    stream = ('{"type":"thread.started","thread_id":"01a270f1-4863-7e72-847d-9b9e0e363494"}\n'
              '{"type":"turn.started"}\n'
              '{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":1}}\n')
    assert adapters.session_facts("codex", stream) == {
        "session_id": "01a270f1-4863-7e72-847d-9b9e0e363494"}
    assert adapters.session_facts("codex", '{"type":"turn.started"}') == {}

    old, new = tmp_path / "old", tmp_path / "new"
    launch = _launch(["/bin/codex", "exec", "--json", "--ignore-user-config", "--disable",
                      "apps", "--cd", str(old), "-m", "gpt-6.2", "-"], tmp_path)
    resumed = codex.resume(launch, SESSION, new)
    # `resume` has no --cd and a resumed thread runs where it was STARTED; --cd before the
    # subcommand moves it to the rework's worktree (measured on 0.174.0).
    assert resumed.argv == ["/bin/codex", "exec", "--cd", str(new), "resume", "--json",
                            "--ignore-user-config", "--disable", "apps", "-m", "gpt-6.2",
                            SESSION, "-"]
    assert str(old) not in resumed.argv
    assert codex.resume(_launch(["/bin/codex", "review"], tmp_path), SESSION, new) is None
    assert codex.resume(resumed, SESSION, new) is None


def test_grok_reports_its_session_and_resumes_it_in_the_new_worktree(tmp_path):
    """GRPH-2787. Measured on 1.0.116: `--resume <id>` with `--prompt-file` continues a
    session started in another directory and reports the same `session_id`. The session id is
    read from the real exit record, which a grok child prints even when it exits 1."""
    grok = Grok()
    assert grok.resumes and adapters.supports_resume("grok")
    fixtures = Path(__file__).parent / "fixtures"
    record = (fixtures / "grok_1_0_116_result_exit1.json").read_text(encoding="utf-8")
    assert adapters.session_facts("grok", record) == {
        "session_id": "01a2a415-6568-7bc3-b0ee-133cf2979e8a"}
    # A failed run's error object carries no session id: nothing to resume, start fresh.
    error = (fixtures / "grok_1_0_116_error_exit1.json").read_text(encoding="utf-8")
    assert adapters.session_facts("grok", error) == {}

    old, new = tmp_path / "old", tmp_path / "new"
    launch = _launch(["/bin/grok", "--trust", "--allow", "Read", "--prompt-file",
                      str(tmp_path / "instruction"), "--output-format", "json",
                      "--cwd", str(old), "-m", "grok-4.7"], tmp_path)
    resumed = grok.resume(launch, SESSION, new)
    assert resumed.argv == ["/bin/grok", "--trust", "--resume", SESSION, "--allow", "Read",
                            "--prompt-file", str(tmp_path / "instruction"),
                            "--output-format", "json", "--cwd", str(new), "-m", "grok-4.7"]
    assert str(old) not in resumed.argv
    assert "--fork-session" not in resumed.argv
    assert adapters.resume_launch("grok", launch, SESSION, new).argv == resumed.argv
    # An argv this adapter did not build is not resumed on a guess, nor resumed twice.
    assert grok.resume(_launch(["/bin/grok", "models"], tmp_path), SESSION, new) is None
    assert grok.resume(resumed, SESSION, new) is None


def test_an_adapter_that_cannot_resume_is_asked_nothing(tmp_path, fake):
    launch = _launch(["plain", "run"], tmp_path)
    assert not adapters.supports_resume("plain")
    assert adapters.resume_launch("plain", launch, SESSION, tmp_path) is None
    assert adapters.resume_launch("fake", launch, "", tmp_path) is None
    assert adapters.resume_launch("no-such-adapter", launch, SESSION, tmp_path) is None
    assert fake.calls == []

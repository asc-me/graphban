"""A server restart is waited out, not exited on (GRPH-3024).

On 2026-12-25 a box upgrade took the server away for 104 seconds. The standing watcher exited
on the first 502 and took its drain and that drain's children with it. Every test here runs
the real entry point against a server that goes away part way through, on a fake clock.
"""
from __future__ import annotations

import functools
import json
import os
import ssl
import time
from pathlib import Path

import httpx
import pytest

from gbfleet import cli, observe, watcher
from gbfleet.client import (ALLOWED_TOOLS, Graphban, ObservationRefused, ProtocolError,
                            ServerUnreachable, is_restarting, is_timeout)
from gbfleet.outage import GRACE_S, MAX_DELAY_S, RestartWait
from gbfleet.supervisor import Limits
from gbfleet.until import PLANNER_TOOLS, run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients
from tests.test_until_drain_record import LINE, Board, Ledger, _drain_clients, _scope

_real_sleep = time.sleep


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Outage:
    """A handler that stops answering for `lasts` seconds, from the first call to `on`."""

    def __init__(self, inner, clock: Clock, lasts: float, *, on: str, status: int | None = 502,
                 after: int = 0) -> None:
        self.inner, self.clock, self.lasts = inner, clock, lasts
        self.on, self.status, self.after = on, status, after
        self.began: float | None = None
        self.refused = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.began is None and request.content:
            body = json.loads(request.content)
            if (body.get("params") or {}).get("name") == self.on:
                self.after -= 1
                if self.after < 0:
                    self.began = self.clock()
        if self.began is not None and self.clock() - self.began < self.lasts:
            self.refused += 1
            if self.status is None:
                raise httpx.ConnectError("connection refused", request=request)
            if self.status == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(self.status, text="away")
        return self.inner(request)


# ---- the standing watcher -----------------------------------------------------------------------

def _watch(monkeypatch, tmp_path: Path, git_repo: Path, clock: Clock, *, lasts: float,
           status: int | str | None = 502):
    """`until --on prd-approved` through `main`: it starts one drain, then the server goes away
    on its second cycle. Returns `(exit code, drains started, outage)`."""
    scopes: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fleet/watcher-attempts":
            return httpx.Response(200, json={"attempts": []})
        if request.url.path == "/api/fleet/spend-limits":
            return httpx.Response(200, json={"deployment": None, "org": None})
        body = json.loads(request.content) if request.content else {}
        if body.get("method") != "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"),
                                             "result": {}})
        name, args = body["params"]["name"], body["params"]["arguments"]
        payload: dict = {}
        if name == "search_items":
            payload = {"results": [{"id": "GRPH-1", "prd_id": "GRPH-P7", "status": "next"}]
                       if args["status"] == "next" else []}
        elif name == "get_prd":
            payload = {"id": args["prd_id"], "status": "approved", "watcher_opt_in": True}
        elif name == "fleet_status":
            rec = watcher.drain_record_name(watcher.PRD_APPROVED)
            payload = {"agents": [], "drains": [
                {"id": f"drn_{rec}", "name": rec, "scopes": [_scope(s) for s in scopes]}]}
        elif name == "register_agent":
            payload = {"agent_id": "GRPH-AW", "tools_off_limits": []}
        elif name == "add_to_drain":
            scopes.append(args["scope"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload}})

    # One `search_items` per open status is one cycle's listing: the outage starts on the next.
    outage = Outage(serve, clock, lasts, on="search_items", status=status,
                    after=len(watcher._OPEN))
    real = cli.Graphban
    monkeypatch.setattr(cli, "Graphban", lambda **kw: real(
        **kw, transport=httpx.MockTransport(outage)))
    monkeypatch.setattr(cli, "RestartWait", functools.partial(
        RestartWait, clock=clock, sleep=clock.sleep))
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "11")
    # Process-wide, so the client's own sub-second polls come here too and stay real.
    monkeypatch.setattr(watcher.time, "sleep",
                        lambda s: clock.sleep(s) if s >= 1 else _real_sleep(s))
    started: list = []

    class Drain:
        """Alive for one look. It has no `terminate` or `kill`: stopping it would raise."""
        pid = os.getpid()

        def __init__(self) -> None:
            self.looks = 0

        def poll(self):
            self.looks += 1
            return None if self.looks == 1 else 0

    def popen(cmd, **_kw):
        started.append(Drain())
        return started[-1]

    monkeypatch.setattr(watcher, "Popen", popen)
    code = cli.main(["until", "--on", "prd-approved", "--cap", "1000", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "claude"])
    return code, started, outage


@pytest.mark.parametrize("status", [502, 503, 504, None], ids=["502", "503", "504", "refused"])
def test_a_watcher_outlives_a_three_minute_restart_and_keeps_its_drain(
        monkeypatch, tmp_path, git_repo, capsys, status):
    """The same process, the same drain, two log lines.

    Sabotage: make `watcher.ride_out` raise on the first ServerUnreachable. Exit 1 here.
    """
    clock = Clock()
    code, started, outage = _watch(monkeypatch, tmp_path, git_repo, clock, lasts=180,
                                   status=status)
    out = capsys.readouterr()
    assert code == 0, out.err
    assert outage.refused > 3 and clock() - outage.began >= 180
    # One drain, looked at again after the outage: never stopped, never started twice.
    assert [d.looks for d in started] == [2]
    assert out.out.count("the server is not answering") == 1
    assert out.out.count("the server is back after") == 1


def test_a_watcher_exits_once_the_grace_is_spent(monkeypatch, tmp_path, git_repo, capsys):
    clock = Clock()
    code, _started, outage = _watch(monkeypatch, tmp_path, git_repo, clock, lasts=10**6)
    out = capsys.readouterr()
    assert code == 1 and "HTTP 502" in out.err
    assert GRACE_S <= clock() - outage.began < GRACE_S + MAX_DELAY_S
    assert out.out.count("the server is not answering") == 1
    assert out.out.count("still not answering after 600s") == 1


@pytest.mark.parametrize("status", [401, 403, 500])
def test_a_watcher_does_not_wait_on_a_refusal_or_a_failing_server(
        monkeypatch, tmp_path, git_repo, capsys, status):
    """A refused listing is reported and read again next cycle, as before (GRPH-2290); a 500
    still ends the watcher. Neither is waited for."""
    clock = Clock()
    code, _started, _outage = _watch(monkeypatch, tmp_path, git_repo, clock, lasts=10**6,
                                     status=status)
    assert code == (1 if status == 500 else 0)
    assert "the server is not answering" not in capsys.readouterr().out
    assert clock.sleeps == [11]


# ---- a timed-out read (GRPH-3058) ---------------------------------------------------------------

def test_a_watcher_rides_out_one_timed_out_read_and_keeps_its_drain(
        monkeypatch, tmp_path, git_repo, capsys):
    """One read times out, the next answers: the same process, the same drain, two log lines.

    Sabotage: drop `timeouts=True` from `cli._restart_wait` (a timeout raised out of the cycle
    again). The watcher exits 1 on the ReadTimeout and this goes red.
    """
    clock = Clock()
    code, started, outage = _watch(monkeypatch, tmp_path, git_repo, clock, lasts=1,
                                   status="timeout")
    out = capsys.readouterr()
    assert code == 0, out.err
    assert outage.refused == 1
    assert [d.looks for d in started] == [2]
    assert out.out.count("the server is not answering") == 1
    assert "ReadTimeout" in out.out
    assert out.out.count("the server is back after") == 1


def test_a_watcher_whose_every_read_times_out_exits_naming_it_after_the_grace(
        monkeypatch, tmp_path, git_repo, capsys):
    clock = Clock()
    code, _started, outage = _watch(monkeypatch, tmp_path, git_repo, clock, lasts=10**6,
                                    status="timeout")
    out = capsys.readouterr()
    assert code == 1 and "ReadTimeout" in out.err
    assert outage.refused > 3
    assert GRACE_S <= clock() - outage.began < GRACE_S + MAX_DELAY_S
    assert out.out.count("the server is not answering") == 1
    assert out.out.count("still not answering after 600s") == 1


@pytest.mark.parametrize("exc", [
    ServerUnreachable("http://gb/api/mcp: HTTP 500"),
    ObservationRefused("/api/fleet/x: HTTP 401", status=401),
    ObservationRefused("/api/fleet/x: HTTP 403", status=403),
    ProtocolError("HTTP 401: key refused"),
], ids=["500", "401", "403", "refused-key"])
def test_a_watcher_that_waits_out_timeouts_still_does_not_wait_on_a_refusal(exc):
    clock, logs = Clock(), []
    outage = RestartWait(lambda: None, lambda event, _t: logs.append(event), clock=clock,
                         sleep=clock.sleep, timeouts=True)
    assert outage.wait(exc) is False
    assert logs == [] and clock.sleeps == []


def test_only_a_watcher_waits_out_a_timeout():
    """A one-off run's wait (`until`) still fails on a timeout at once, as before."""
    timeout = ServerUnreachable("ReadTimeout('timed out')", timed_out=True)
    clock = Clock()
    assert RestartWait(lambda: None, lambda *_: None, clock=clock,
                       sleep=clock.sleep).wait(timeout) is False
    assert RestartWait(lambda: None, lambda *_: None, clock=clock, sleep=clock.sleep,
                       timeouts=True).wait(timeout) is True


@pytest.mark.parametrize("event", [watcher.STUCK, watcher.WAIT_DECISION, watcher.REVIEW_READY])
def test_the_other_watchers_wait_too(tmp_path, event):
    clock, logs, reads = Clock(), [], []

    def read():
        reads.append(clock())
        if clock() < 1060:
            # `--on stuck` meets it on the unstick route as well, as an ObservationRefused.
            raise ObservationRefused("HTTP 503", status=503)
        return []

    def probe():
        if clock() < 1060:
            raise ServerUnreachable("HTTP 503", restarting=True)

    class View:
        skipped = ()
        stuck = waits = reviewable = staticmethod(read)

        def __getattr__(self, name):
            return lambda *a, **k: read()

    outage = RestartWait(probe, lambda _e, text: logs.append(text), clock=clock,
                         sleep=clock.sleep)
    if event == watcher.REVIEW_READY:
        watcher.watch_reviews(View(), adapter="claude", directory=tmp_path, mint=None,
                              start=None, every=9, log=lambda _s: None, sleep=clock.sleep,
                              outage=outage)
    else:
        watcher.watch(View(), directory=tmp_path, start=None, every=9, event=event,
                      log=lambda _s: None, sleep=clock.sleep, outage=outage)
    assert len(reads) >= 2 and reads[-1] >= 1060
    assert len(logs) == 2


# ---- `until --line` and `until --drain` ----------------------------------------------------------

@pytest.fixture
def heard():
    events: list[tuple[str, dict]] = []
    with observe.listening(lambda event, fields: events.append((event, dict(fields)))):
        yield events


def _until(kind: str, git_repo, tmp_path, scripts, clock: Clock, *, lasts: float,
           on: str = "search_items", status: int | None = 502, after: int = 0, **kw):
    """A run with nothing to build, whose server goes away inside the loop."""
    workspace = tmp_path / "ws"
    if kind == "line":
        planner, supervisor = _clients(
            workspace, maintenance_line={"id": LINE, "key": LINE}, **kw)
        scope = {"line": LINE}
    else:
        planner, supervisor = _drain_clients(workspace, Board(Ledger([_scope("GRPH-P1")])), **kw)
        scope = {"drain": "main"}
    outage = Outage(planner.transport.handler, clock, lasts, on=on, status=status, after=after)
    theirs = supervisor.transport.handler
    planner = Graphban("http://gb.invalid", KEY, allowed=PLANNER_TOOLS,
                       transport=httpx.MockTransport(outage))

    def supervise(request):
        inner, outage.inner = outage.inner, theirs
        try:
            return outage(request)
        finally:
            outage.inner = inner

    supervisor = Graphban("http://gb.invalid", KEY, allowed=ALLOWED_TOOLS,
                          transport=httpx.MockTransport(supervise))
    result = run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                 api_key=KEY, server="http://gb.invalid", adapter="fake",
                 state=tmp_path / "state", workspace=workspace, poll=1.0, sleep=clock.sleep,
                 clock=clock, empty_ticks=2, limits=Limits(max_workers=1), **scope)
    return result, outage


def _lines(heard) -> list[str]:
    return [e for e, _ in heard if e in ("server_wait", "server_back", "server_wait_over")]


@pytest.mark.parametrize("kind", ["line", "drain"])
@pytest.mark.parametrize("on", ["search_items", "collision_clusters", "fleet_status"])
def test_a_run_with_no_live_child_outlives_a_restart(
        git_repo, tmp_path, scripts, heard, kind, on):
    """Wherever in the pass the server goes away, the run is still going when it is back.

    `fleet_status` is a drain's own record read. Start-up makes the first one on a drain run
    and the first two on a line run; the outage starts on the loop's.
    Sabotage: drop the `outage.wait` in `run`'s `_looped`. `server_unreachable` here.
    """
    clock = Clock()
    result, outage = _until(kind, git_repo, tmp_path, scripts, clock, lasts=180, on=on,
                            after=0 if on != "fleet_status" else {"drain": 1, "line": 2}[kind])
    assert outage.refused > 3 and clock() - outage.began >= 180
    assert result.reason == "idle" and result.ok, result.as_json()
    assert _lines(heard) == ["server_wait", "server_back"]


@pytest.mark.parametrize("kind", ["line", "drain"])
def test_a_run_exits_server_unreachable_only_after_the_grace(
        git_repo, tmp_path, scripts, heard, kind):
    clock = Clock()
    result, outage = _until(kind, git_repo, tmp_path, scripts, clock, lasts=10**6)
    assert result.reason == "server_unreachable" and result.exit == 1
    assert "502" in result.detail
    assert GRACE_S <= clock() - outage.began < GRACE_S + 2 * MAX_DELAY_S
    assert _lines(heard) == ["server_wait", "server_wait_over"]


@pytest.mark.parametrize("kind", ["line", "drain"])
@pytest.mark.parametrize("status", [401, 403])
def test_a_run_refused_by_the_server_does_not_wait(
        git_repo, tmp_path, scripts, heard, kind, status):
    """As today: a refusal inside the loop leaves `run` at once, as the ProtocolError it is."""
    clock = Clock()
    with pytest.raises(ProtocolError, match=str(status)):
        _until(kind, git_repo, tmp_path, scripts, clock, lasts=10**6, status=status)
    assert _lines(heard) == [] and clock.sleeps == []


def test_a_one_off_run_still_fails_at_once_when_the_server_is_not_there(
        git_repo, tmp_path, scripts, heard, monkeypatch):
    """A typo in --server is a name that does not resolve. Only an installed service, which
    nobody is watching, waits before its first call."""
    clock = Clock()

    def gone(request):
        raise httpx.ConnectError("nodename nor servname provided", request=request)

    def go():
        clients = [Graphban("http://gb.invalid", KEY, allowed=a,
                            transport=httpx.MockTransport(gone))
                   for a in (PLANNER_TOOLS, ALLOWED_TOOLS)]
        return run(git_repo, _factory(scripts, "works_then_exits"), *clients, api_key=KEY,
                   server="http://gb.invalid", adapter="fake", state=tmp_path / "state",
                   workspace=tmp_path / "ws", sleep=clock.sleep, clock=clock)

    assert go().reason == "config" and _lines(heard) == [] and clock.sleeps == []
    monkeypatch.setenv("GBFLEET_SERVICE_NAME", "main")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "300")
    assert go().reason == "config"
    assert _lines(heard) == ["server_wait", "server_wait_over"]


# ---- what counts as a restart, and the grace over one episode ------------------------------------

def _raised(respond) -> ServerUnreachable:
    client = Graphban("http://gb.invalid", KEY, transport=httpx.MockTransport(respond))
    with pytest.raises(ServerUnreachable) as got:
        client.call("fleet_status")
    return got.value


@pytest.mark.parametrize("failure,restart", [
    (httpx.ConnectError("refused"), True),
    (httpx.ReadError("reset"), True),
    (httpx.RemoteProtocolError("server disconnected"), True),
    (httpx.ReadTimeout("slow"), False),
])
def test_a_lost_connection_is_a_restart_and_a_timeout_is_not(failure, restart):
    def respond(_request):
        raise failure

    assert is_restarting(_raised(respond)) is restart
    assert is_timeout(_raised(respond)) is (not restart)


def test_a_bad_certificate_is_not_a_restart():
    def respond(_request):
        try:
            raise ssl.SSLCertVerificationError("self-signed certificate")
        except ssl.SSLError as exc:
            raise httpx.ConnectError(str(exc)) from exc

    assert not is_restarting(_raised(respond))


def test_a_server_that_answers_the_probe_and_fails_the_call_still_runs_out_of_grace():
    """Without this a tool that always answers 504 would keep a run going for ever. The wait
    is one episode until the caller's own work succeeds, with one line at each end."""
    clock, logs = Clock(), []
    outage = RestartWait(lambda: None, lambda event, _t: logs.append(event), clock=clock,
                         sleep=clock.sleep)
    tries = 0
    while outage.wait(ServerUnreachable("HTTP 504", restarting=True)):
        tries += 1
        assert tries < 1000
    assert clock() - 1000 == GRACE_S
    assert logs == ["server_wait", "server_wait_over"]

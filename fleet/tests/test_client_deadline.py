"""GRPH-1235: the total deadline binds the response-header phase too."""

import io
import json
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from gbfleet.client import ATTEMPT_TIMEOUT, Graphban, _post_within


def _server(behaviour):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    conns = []

    def run():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            conns.append(c)
            threading.Thread(target=behaviour, args=(c,), daemon=True).start()

    threading.Thread(target=run, daemon=True).start()
    return srv, conns


def _run_bounded(url, deadline, limit, client=None):
    """Call `_post_within` on a worker and return its outcome.

    GRPH-2470: only the call is timed. The client is built before the clock starts and closed
    after the worker has signalled, so a slow `httpx.Client()` (SSL context, on a loaded
    Windows runner) or a slow close is not counted against the deadline under test.

    `limit` bounds a hang, not speed (GRPH-2476). It sits inside the client's 30s read
    timeout and above the deadline the tests pass (1s), so a header or body phase that
    ignores the deadline is still blocked when `wait` expires. A fixed `elapsed < 2.5`
    does not say that: Windows CI recorded 2.547s with `ReadTimeout` already raised.
    """
    out = {}
    client = client or httpx.Client(timeout=30.0)
    returned = threading.Event()

    def go():
        t = time.monotonic()
        try:
            _post_within(client, url, {}, deadline)
        except BaseException as exc:  # noqa: BLE001
            out["exc"] = exc
        finally:
            out["elapsed"] = time.monotonic() - t
            returned.set()

    th = threading.Thread(target=go, daemon=True)
    th.start()
    try:
        assert returned.wait(limit), "_post_within hung past its deadline"
    finally:
        threading.Thread(target=client.close, daemon=True).start()
    return out


def test_post_attempt_against_a_silent_server_returns_within_its_bound():
    """GRPH-1786. REST used to call `.post` on the loop's thread. A peer that accepts
    and never answers must come back as None inside the attempt bound, not block it.

    GRPH-2470: only `post_attempt` is timed. The client and its pool are built before the
    clock starts and closed after the call has signalled, so neither counts against the bound.

    Sabotage: send `_post` back to `client.post` with no caller-side deadline and
    `post_attempt` has not returned at the wait bound.
    """
    srv, _ = _server(lambda c: time.sleep(30))
    client = Graphban(base_url=f"http://127.0.0.1:{srv.getsockname()[1]}", api_key="k")
    client._client()  # build the pool now, outside the timed section
    out: dict = {}
    returned = threading.Event()

    def go():
        started = time.monotonic()
        try:
            out["got"] = client.post_attempt(enrolment_code="ENR-1")
        finally:
            out["elapsed"] = time.monotonic() - started
            returned.set()

    th = threading.Thread(target=go, daemon=True)
    th.start()
    try:
        assert returned.wait(5), "timed out: post_attempt still blocked on a silent server"
        assert out["got"] is None
        assert out["elapsed"] < ATTEMPT_TIMEOUT + 2, out["elapsed"]
    finally:
        threading.Thread(target=client.close, daemon=True).start()
        srv.close()


def test_silent_server_times_out_within_deadline():
    srv, _ = _server(lambda c: time.sleep(60))
    try:
        out = _run_bounded(f"http://127.0.0.1:{srv.getsockname()[1]}/", 1, 5)
    finally:
        srv.close()
    assert isinstance(out["exc"], httpx.ReadTimeout)


def test_dribbled_headers_time_out_within_deadline():
    def dribble(c):
        try:
            c.sendall(b"HTTP/1.1 200 OK\r\n")
            while True:
                time.sleep(0.2)
                c.sendall(b"X-A: b\r\n")
        except OSError:
            pass

    srv, _ = _server(dribble)
    try:
        out = _run_bounded(f"http://127.0.0.1:{srv.getsockname()[1]}/", 1, 5)
    finally:
        srv.close()
    assert isinstance(out["exc"], httpx.ReadTimeout)


def test_trickling_body_times_out_within_deadline():
    """GRPH-1179: complete headers, then a body that dribbles a byte every 0.2s forever. Every
    per-read timeout is reset, so only the total deadline can end it."""
    def trickle(c):
        try:
            c.recv(65536)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n")
            while True:
                time.sleep(0.2)
                c.sendall(b"x")
        except OSError:
            pass

    srv, _ = _server(trickle)
    try:
        out = _run_bounded(f"http://127.0.0.1:{srv.getsockname()[1]}/", 1, 5)
    finally:
        srv.close()
    assert isinstance(out["exc"], httpx.ReadTimeout)


class _HalfOpenTransport(httpx.BaseTransport):
    """A peer that vanished without FIN/RST: the read blocks and `close()` cannot wake it."""

    def __init__(self):
        self.release = threading.Event()

    def handle_request(self, request):
        self.release.wait(60)
        raise httpx.ReadError("released", request=request)

    def close(self):
        pass  # what a close() that does not interrupt recv() looks like


def test_half_open_peer_times_out_even_if_close_cannot_unblock_the_read():
    """GRPH-1244: closing the client did not interrupt a blocked recv on macOS. The caller must
    stop waiting at the deadline on its own."""
    transport = _HalfOpenTransport()
    try:
        out = _run_bounded("http://x/", 1, 5, client=httpx.Client(transport=transport))
    finally:
        transport.release.set()
    assert isinstance(out["exc"], httpx.ReadTimeout)
    assert out["elapsed"] < 3


def test_per_read_timeout_applies_on_the_stream_path():
    """Headers sent, then silence: the per-read limit (not the 30s client default) ends it."""
    def headers_then_nothing(c):
        try:
            c.recv(65536)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n")
            time.sleep(60)
        except OSError:
            pass

    srv, _ = _server(headers_then_nothing)
    try:
        # deadline far above the limit: only the per-read timeout can fire in time
        seen = _run_bounded(f"http://127.0.0.1:{srv.getsockname()[1]}/", 2, 6,
                            client=httpx.Client(timeout=30.0))
    finally:
        srv.close()
    assert isinstance(seen["exc"], httpx.ReadTimeout)
    assert seen["elapsed"] < 3.5


def test_real_client_enables_tcp_keepalive():
    from gbfleet.client import _keepalive_options

    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in _keepalive_options()


def _rpc_reply(handler_result):
    def handler(request):
        body = json.loads(request.content)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "structuredContent": handler_result(body["params"]["name"])}})
    return handler


def test_a_client_the_watchdog_closed_after_a_reply_is_replaced():
    """The watchdog can fire between the reply returning and `cancel()`. The next call must get
    a fresh client, not httpx's RuntimeError('client has been closed')."""
    gb = Graphban(base_url="http://x", api_key="k",
                  transport=httpx.MockTransport(_rpc_reply(lambda tool: {"ok": True})))
    assert gb.call("fleet_status") == {"ok": True}
    gb._http.close()  # what a late `_expire` leaves behind
    assert gb.call("fleet_status") == {"ok": True}


class _FirstHangsTransport(httpx.BaseTransport):
    """The first request hangs like a half-open peer; later ones are answered."""

    def __init__(self, reply):
        self.reply = reply
        self.requests = 0
        self.release_read = threading.Event()

    def handle_request(self, request):
        self.requests += 1
        if self.requests == 1:
            self.release_read.wait(60)
            raise httpx.ReadError("released", request=request)
        return self.reply(request)


def test_a_late_close_of_an_abandoned_client_does_not_land_under_the_next_call(monkeypatch):
    """GRPH-1244 review: the abandoned client is closed on a background thread AFTER the caller
    got its timeout. The next call must not reuse that client, or the late close lands under it
    and httpx raises RuntimeError, which `_rpc` does not turn into ServerUnreachable."""
    import gbfleet.client as client_mod
    from gbfleet.client import ServerUnreachable

    real_close = client_mod._close_quietly
    release_close = threading.Event()
    closed = threading.Event()

    def held_close(client):
        release_close.wait(60)  # the background close has not even begun yet
        real_close(client)
        closed.set()

    monkeypatch.setattr(client_mod, "_close_quietly", held_close)
    transport = _FirstHangsTransport(_rpc_reply(lambda tool: {"ok": True}))
    gb = Graphban(base_url="http://x", api_key="k", deadline=1, transport=transport)
    try:
        abandoned = gb._client()
        with pytest.raises(ServerUnreachable):
            gb.call("fleet_status")
        assert gb._client() is not abandoned, "the abandoned client was handed to the next call"
        release_close.set()  # the late close lands now, on whatever the caller holds
        assert closed.wait(5)
        assert abandoned.is_closed
        assert gb.call("fleet_status") == {"ok": True}
    finally:
        transport.release_read.set()
        release_close.set()


class _Stop(Exception):
    pass


def test_until_survives_a_timed_out_collision_clusters_call(tmp_path, git_repo, monkeypatch):
    """Acceptance 4: one `until` iteration whose `collision_clusters` times out is logged as a
    transport failure (a watchdog retry) and the loop goes on to its next iteration."""
    import gbfleet.until as until_mod
    from gbfleet import observe
    from gbfleet import watchdog as watchdog_mod

    buf = io.StringIO()
    observe.configure(tmp_path, stream=buf)
    watchdog_mod.current = watchdog_mod.Watchdog(10_000, time.monotonic)
    monkeypatch.setattr(until_mod, "watch_tick", lambda *a, **k: None)

    clusters_calls = []

    def handler(request):
        body = json.loads(request.content)
        tool = body["params"]["name"]
        if tool == "collision_clusters":
            clusters_calls.append(tool)
            if len(clusters_calls) == 1:
                raise httpx.ReadTimeout("no complete reply within 1s", request=request)
            content = {"clusters": []}
        elif tool == "search_items":
            content = {"results": []}
        else:
            content = {"agents": []}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": {"structuredContent": content}})

    planner = Graphban(base_url="http://x", api_key="k", allowed=until_mod.PLANNER_TOOLS,
                       transport=httpx.MockTransport(handler))
    supervisor = Graphban(base_url="http://x", api_key="k",
                          transport=httpx.MockTransport(handler))

    def sleep(_seconds):
        if len(clusters_calls) >= 2:
            raise _Stop

    # A live child keeps the loop retrying (D-i) rather than ending the run on `cap`.
    live = SimpleNamespace(running=True, held_items=[])
    with pytest.raises(_Stop):
        until_mod._loop(
            until_mod.Wave(), [live], set(), lambda: None, git_repo, tmp_path / "ws", "w",
            "k", "http://x", lambda *a, **k: None, planner, supervisor, {"agent_id": "A-1"},
            [], until_mod.Limits(), 1.0, sleep, False, empty_ticks=3, mint_tries=1,
            mint_budget=1.0, minted_start=0,
        )

    assert len(clusters_calls) == 2, "the loop did not run another iteration after the timeout"
    retries = [json.loads(line) for line in buf.getvalue().splitlines()
               if line.startswith("{") and json.loads(line).get("event") == "retry"]
    assert any(e["tool"] == "collision_clusters" and "ReadTimeout" in e["error"]
               for e in retries), retries


def _fake_clock(monkeypatch, on_sleep=lambda pauses: None):
    """`client.time` with a clock only `sleep` moves, and the pauses that were asked for."""
    from gbfleet import client as client_mod

    now = [100.0]
    pauses: list[float] = []

    def sleep(seconds: float) -> None:
        pauses.append(seconds)
        now[0] += seconds
        on_sleep(pauses)

    monkeypatch.setattr(
        client_mod, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    return now, pauses


def test_a_reply_just_after_the_first_look_is_not_charged_a_whole_fifty_milliseconds(monkeypatch):
    """GRPH-2462. The wait for a reply looks again after 1ms, not after 50.

    Asserted on the pauses the wait asks for, with the clock injected: a wall-clock bound
    here would be a load-sensitive test of a load-sensitive thing. Sabotage: put the flat
    `time.sleep(min(0.05, remaining))` back and the first pause is 0.05.
    """
    from gbfleet.client import _wait_bounded

    done = threading.Event()
    _now, pauses = _fake_clock(
        monkeypatch, on_sleep=lambda seen: done.set() if len(seen) == 3 else None)

    assert _wait_bounded(done, 30.0) is True
    assert pauses == [0.001, 0.002, 0.004], pauses


def test_a_reply_that_never_comes_is_polled_at_fifty_milliseconds_until_the_deadline(monkeypatch):
    """The other half: the pause stops growing at 50ms and the wait ends ON the deadline.

    Sabotage: let the pause keep doubling and the last looks are seconds apart, so the
    cap assertion fails; drop `min(pause, remaining)` and the clock runs past the deadline.
    """
    from gbfleet.client import _wait_bounded

    now, pauses = _fake_clock(monkeypatch)

    assert _wait_bounded(threading.Event(), 2.0) is False
    assert now[0] == pytest.approx(102.0), "the wait did not end at its deadline"
    assert max(pauses) == 0.05, pauses
    # Only the last look may be shorter: it is cut to what is left before the deadline.
    assert pauses[:-1] == sorted(pauses[:-1]), "the pause shrank before the last look"
    # 1+2+4+8+16+32 ms of short looks, then 50ms ones: a 2s wait is about 45 looks, not 2000.
    assert len(pauses) < 60, len(pauses)


"""GRPH-2052 (P106 Bridge — token and doctor): the bridge's token gate, its refusal to move
off a taken port, and `gban doctor` telling our bridge from a stranger on its port."""
from __future__ import annotations

import io
import json
import socket
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from gban import config, doctor, harness


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    return tmp_path


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_bridge(token: str, routes=None):
    port = _free_port()
    server = harness.bind("127.0.0.1", port, harness.make_handler(token, routes))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def _get(port, path, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_token_is_minted_private_and_stable(home):
    token = harness.mint_token(port=9999)
    assert token.startswith("gbh_") and len(token) > 30
    assert harness.stored_token() == token
    assert harness.ensure_token() == token
    assert harness.stored_port() == 9999
    assert config.is_private(harness.state_path())


def test_a_request_without_the_token_never_reaches_a_route(home):
    calls = []
    server, port = _run_bridge("gbh_right", {("GET", "/v1/models"): lambda b: (calls.append(b) or (200, {}))})
    try:
        assert _get(port, "/v1/models")[0] == 401
        assert _get(port, "/v1/models", "gbh_wrong")[0] == 401
        assert _get(port, harness.HEALTH_PATH)[0] == 401
        assert calls == []
        assert _get(port, "/v1/models", "gbh_right")[0] == 200
        assert len(calls) == 1
    finally:
        server.shutdown(); server.server_close()


def test_an_empty_token_authorizes_nothing():
    assert not harness.authorized("Bearer ", "")
    assert not harness.authorized(None, "x")
    assert not harness.authorized("Basic x", "x")
    assert harness.authorized("Bearer x", "x")


def test_a_taken_port_exits_naming_port_and_holder(home, monkeypatch):
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0)); holder.listen()
    port = holder.getsockname()[1]
    monkeypatch.setattr(harness, "port_holder", lambda p: "squatter (pid 4242)")
    err = io.StringIO()
    try:
        code = harness.serve(host="127.0.0.1", port=port, token="gbh_t", stream=err)
    finally:
        holder.close()
    assert code == 1
    assert str(port) in err.getvalue() and "squatter (pid 4242)" in err.getvalue()


def test_port_holder_names_this_process():
    import os
    import shutil
    if not shutil.which("lsof"):
        pytest.skip("no lsof here")
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0)); holder.listen()
    try:
        assert f"pid {os.getpid()}" in harness.port_holder(holder.getsockname()[1])
    finally:
        holder.close()


def test_health_tells_our_bridge_from_a_stranger(home):
    server, port = _run_bridge("gbh_t")
    try:
        assert harness.health(port, "gbh_t") == harness.RUNNING
        assert harness.health(port, "gbh_other") == harness.BAD_TOKEN
    finally:
        server.shutdown(); server.server_close()

    class Stranger(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b'{"ok": true}'
            self.send_response(200); self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)

    stranger = HTTPServer(("127.0.0.1", 0), Stranger)
    threading.Thread(target=stranger.serve_forever, daemon=True).start()
    try:
        assert harness.health(stranger.server_address[1], "gbh_t") == harness.TAKEN
    finally:
        stranger.shutdown(); stranger.server_close()

    raw = socket.socket(); raw.bind(("127.0.0.1", 0)); raw.listen()
    try:
        assert harness.health(raw.getsockname()[1], "gbh_t", timeout=0.5) == harness.TAKEN
    finally:
        raw.close()
    assert harness.health(_free_port(), "gbh_t") == harness.NOT_RUNNING


def test_doctor_reports_a_stranger_on_the_port_as_taken_not_running(home, monkeypatch):
    harness.mint_token()
    raw = socket.socket(); raw.bind(("127.0.0.1", 0)); raw.listen()
    port = raw.getsockname()[1]
    monkeypatch.setattr(harness, "port_holder", lambda p: "squatter (pid 4242)")
    try:
        lines = doctor.bridge_lines(port)
    finally:
        raw.close()
    assert [l["status"] for l in lines] == [doctor.FAIL]
    assert "taken by something else" in lines[0]["detail"]
    assert "squatter (pid 4242)" in lines[0]["detail"]
    assert "running on" not in lines[0]["detail"]


def test_doctor_passes_a_running_bridge_and_warns_when_exposed(home, monkeypatch):
    token = harness.mint_token()
    server, port = _run_bridge(token)
    try:
        monkeypatch.setattr(harness, "reachable_from_outside", lambda p: [])
        assert [l["status"] for l in doctor.bridge_lines(port)] == [doctor.PASS]
        monkeypatch.setattr(harness, "reachable_from_outside", lambda p: ["192.168.1.5"])
        lines = doctor.bridge_lines(port)
    finally:
        server.shutdown(); server.server_close()
    assert [l["status"] for l in lines] == [doctor.PASS, doctor.FAIL]
    assert "reachable from outside" in lines[1]["detail"]


def test_doctor_bridge_not_running_and_not_installed(home):
    port = _free_port()
    assert doctor.bridge_lines(port) == []
    harness.mint_token()
    lines = doctor.bridge_lines(port)
    assert lines[0]["status"] == doctor.UNKNOWN and "gban harness serve" in lines[0]["detail"]


def test_doctor_says_nothing_about_the_port_when_no_bridge_is_installed(home):
    raw = socket.socket(); raw.bind(("127.0.0.1", 0)); raw.listen()
    try:
        assert doctor.bridge_lines(raw.getsockname()[1]) == []
    finally:
        raw.close()


# --- GRPH-2097: `serve` mints the token on a machine that never ran `install` -------------

class _StubServer:
    def __init__(self):
        self.served = False

    def serve_forever(self):
        self.served = True

    def shutdown(self):
        pass

    def server_close(self):
        pass


def _stub_bind(monkeypatch):
    bound: list = []

    def fake_bind(host, port, handler):
        s = _StubServer()
        bound.append((host, port, s))
        return s

    monkeypatch.setattr(harness, "bind", fake_bind)
    return bound


def test_serve_on_an_empty_home_mints_a_private_token_and_starts(home, monkeypatch):
    import os
    import stat
    bound = _stub_bind(monkeypatch)
    out, err = io.StringIO(), io.StringIO()
    assert not harness.state_path().exists()
    code = harness.serve(host="127.0.0.1", port=_free_port(), stream=err, out=out)
    assert code == 0
    token = harness.stored_token()
    assert token.startswith("gbh_")
    if os.name != "nt":  # POSIX modes mean nothing on Windows (it reports 0o666)
        assert stat.S_IMODE(os.stat(harness.state_path()).st_mode) == 0o600
    line = out.getvalue()
    assert str(harness.state_path()) in line and "minted" in line
    assert token not in line and token not in err.getvalue()
    assert bound and bound[0][2].served
    assert "no bridge token" not in err.getvalue()


def test_serve_keeps_a_stored_token_byte_for_byte(home, monkeypatch):
    _stub_bind(monkeypatch)
    harness.mint_token(port=12345)
    before = harness.state_path().read_bytes()
    out = io.StringIO()
    assert harness.serve(host="127.0.0.1", stream=io.StringIO(), out=out) == 0
    assert harness.state_path().read_bytes() == before
    assert out.getvalue() == ""


def test_serve_with_an_explicit_empty_token_still_refuses(home, monkeypatch):
    monkeypatch.setattr(harness, "bind", lambda *a, **k: pytest.fail("bound a socket"))
    err = io.StringIO()
    assert harness.serve(host="127.0.0.1", port=_free_port(), token="", stream=err) == 1
    assert "no bridge token" in err.getvalue()
    assert not harness.stored_token()


def test_install_still_mints_then_reuses(home, monkeypatch):
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(harness.Path, "home", classmethod(lambda cls: home))
    kw = dict(kind="systemd", path_env="/usr/bin", gban=["/opt/gban"],
              run=lambda c: (0, ""), platform="darwin")
    harness.install(**kw)
    first = harness.stored_token()
    assert first.startswith("gbh_")
    harness.install(**kw)
    assert harness.stored_token() == first

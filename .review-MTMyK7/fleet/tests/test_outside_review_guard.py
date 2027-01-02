"""GRPH-3053 (P149 "Running code from outside"): an outside review runs only in its container.

The watcher's limits (`watcher.review_cycle`) and the container's rules
(`outside_container`) are tested without a container runtime: the argv, the proxy's allow
list, the token, the preflight and the cleanup are pure or take a fake `run`.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from gbfleet import outside_container as oc
from gbfleet import watcher

#: The container path is POSIX only (`outside_container.NOT_ON_WINDOWS`): a watcher on Windows
#: refuses an outside review before any of it runs, which is tested on every platform below.
posix_only = pytest.mark.skipif(
    os.name == "nt", reason="an outside review's container is started from a POSIX host only; "
                            "a watcher on Windows refuses it (tested on every platform)")

SERVER = "https://graphban.example.com"
SECRET = "sk-ant-oat01-ACCESS-VALUE"
REFRESH = "sk-ant-ort01-REFRESH-VALUE"
SEAT_KEY = "gb_sk_seat_ONLY-THIS-REVIEW"
WATCHER_KEY = "gb_sk_watcher_CAN-MINT-SEATS"


class _View:
    def __init__(self, rows):
        self.rows = rows

    def reviews(self):
        return [dict(r) for r in self.rows]

    def drain_scopes(self):
        return set()


def _outside(iid="GRPH-9", **kw):
    return {"id": iid, "status": "review", "tags": ["outside-review"],
            "pr": {"url": "https://github.com/acme/widgets/pull/7",
                   "package_sites": ["pypi.org"]},
            "builder_vendor": "openai", "builder_model": "gpt", **kw}


def _cycle(rows, tmp_path, **kw):
    started, outside, minted, logs = [], [], [], []
    got = watcher.review_cycle(
        _View(rows), adapter="claude", model="opus", directory=tmp_path,
        mint=lambda row: minted.append(row["id"]) or f"SEAT-{row['id']}",
        start=lambda item, code: started.append(item), log=logs.append, **kw)
    return got, started, outside, minted, logs


# ---- the watcher's flag ------------------------------------------------------------------

def test_a_watcher_without_the_flag_does_not_start_a_reviewer_for_an_outside_item(tmp_path):
    got, started, _o, minted, logs = _cycle([_outside()], tmp_path)
    assert got == [] and started == [] and minted == []
    assert any("--allow-outside-review" in line and "GRPH-9 skipped" in line for line in logs)


def test_the_flag_alone_without_a_container_start_still_starts_nothing(tmp_path):
    got, started, _o, minted, _logs = _cycle([_outside()], tmp_path, allow_outside=True)
    assert got == [] and started == [] and minted == []


def test_an_ordinary_seat_never_reaches_an_outside_item(tmp_path):
    # An unscoped seat for an ordinary row could claim the outside item and run it on the host.
    ordinary = {"id": "GRPH-1", "status": "review", "tags": [],
                "builder_vendor": "openai", "builder_model": "gpt"}
    got, started, _o, minted, logs = _cycle([_outside(), ordinary], tmp_path)
    assert started == [] and minted == []
    assert any("could also claim GRPH-9" in line for line in logs)


def test_with_the_flag_an_outside_item_starts_in_its_container(tmp_path):
    began = []
    got, started, _o, minted, _logs = _cycle(
        [_outside()], tmp_path, allow_outside=True,
        start_outside=lambda row, code: began.append((row["id"], code)))
    assert got == ["GRPH-9"] and started == [] and began == [("GRPH-9", "SEAT-GRPH-9")]


def test_no_container_runtime_starts_nothing_and_the_item_says_why_once(tmp_path):
    notes, began = [], []
    gate = lambda row: watcher.outside_gate(row, runtime=lambda: oc.runtime_problem(
        os_name="posix", which=lambda name: None))
    for _ in range(2):
        got, started, _o, minted, _logs = _cycle(
            [_outside()], tmp_path, allow_outside=True, outside_gate=gate,
            start_outside=lambda row, code: began.append(row["id"]),
            note=lambda item, why: notes.append((item, why)))
        assert got == [] and minted == [] and began == []
    assert len(notes) == 1 and notes[0][0] == "GRPH-9"
    assert "no container runtime" in notes[0][1]


def test_a_token_that_expires_before_the_time_limit_starts_nothing_and_says_why(tmp_path):
    notes = []
    soon = oc.AccessToken(SECRET, expires_at=__import__("time").time() + 600)
    gate = lambda row: watcher.outside_gate(row, runtime=lambda: "", token=lambda: soon)
    got, _s, _o, minted, _logs = _cycle(
        [_outside()], tmp_path, allow_outside=True, outside_gate=gate,
        start_outside=lambda row, code: None, note=lambda item, why: notes.append(why))
    assert got == [] and minted == []
    assert notes and "expires in" in notes[0] and "time limit" in notes[0]


def test_without_a_seat_limited_key_no_seat_is_minted_and_the_item_says_why_once(tmp_path):
    # The container would exit at `gbfleet up`'s key check; it is refused before the mint, so
    # the next cycle does not mint a seat and build a network again either.
    notes, began = [], []
    gate = lambda row: watcher.outside_gate(row, has_seat_key=False,
                                            runtime=lambda: "", token=lambda: None)
    for _ in range(3):
        got, _s, _o, minted, _logs = _cycle(
            [_outside()], tmp_path, allow_outside=True, outside_gate=gate,
            start_outside=lambda row, code: began.append(row["id"]),
            note=lambda item, why: notes.append((item, why)))
        assert got == [] and minted == [] and began == []
    assert notes == [("GRPH-9", watcher.NO_SEAT_KEY)]
    assert "never handed" in watcher.NO_SEAT_KEY


def test_a_watcher_on_windows_refuses_an_outside_review_before_a_seat_is_minted(tmp_path):
    # Windows is refused before `docker` is even looked for, and before a seat is minted:
    # nothing of the container path (the uid, the 0600 seat file, the mount checks) runs.
    looked: list = []

    def which(name):
        looked.append(name)
        return "/usr/bin/docker"

    why = oc.runtime_problem(os_name="nt", which=which, run=lambda *a, **k: looked.append(a))
    assert why == oc.NOT_ON_WINDOWS and looked == []
    assert "Windows" in why and "Linux" in why and oc.ALLOW_FLAG in why
    notes, began = [], []
    gate = lambda row: watcher.outside_gate(
        row, runtime=lambda: oc.runtime_problem(os_name="nt"), token=lambda: None)
    for _ in range(3):
        got, _s, _o, minted, _logs = _cycle(
            [_outside()], tmp_path, allow_outside=True, outside_gate=gate,
            start_outside=lambda row, code: began.append(row["id"]),
            note=lambda item, w: notes.append((item, w)))
        assert got == [] and minted == [] and began == []
    assert notes == [("GRPH-9", oc.NOT_ON_WINDOWS)]


@posix_only
def test_on_windows_a_review_that_reached_the_runner_still_starts_no_container(
        tmp_path, monkeypatch):
    # The gate is the first refusal; the runner asks the same question again.
    monkeypatch.setattr(oc.os, "name", "nt")
    revoked: list[int] = []
    docker = _Docker()
    with pytest.raises(oc.OutsideRefused, match="Windows"):
        oc.run_outside_review(_job(tmp_path, revoked), run=docker,
                              which=lambda n: "/usr/bin/docker", log=lambda s: None)
    assert docker.calls == [] and revoked == [1]


# ---- preflight ------------------------------------------------------------------------------

def _ran(stdout="", code=0):
    return lambda argv, **kw: subprocess.CompletedProcess(argv, code, stdout=stdout, stderr="")


def test_runtime_problem_names_a_missing_runtime_and_an_old_docker():
    def problem(**kw):  # the answer on a POSIX host, whatever this test runs on
        return oc.runtime_problem(os_name="posix", **kw)

    assert "no container runtime" in problem(which=lambda n: None)
    old = problem(which=lambda n: "/usr/bin/docker", run=_ran("27.5.1\n"))
    assert "Docker 27.5.1" in old and "28" in old
    assert problem(which=lambda n: "/usr/bin/docker", run=_ran("29.1.3\n")) == ""
    assert "did not answer" in problem(which=lambda n: "/usr/bin/docker", run=_ran("", 1))


def test_only_the_access_token_is_read_never_the_refresh_token(tmp_path):
    creds = tmp_path / "creds.json"
    creds.write_text(json.dumps({"claudeAiOauth": {
        "accessToken": SECRET, "refreshToken": REFRESH, "expiresAt": 4_102_444_800_000}}))
    tok = oc.load_access_token(creds)
    assert tok.value == SECRET and tok.expires_at == 4_102_444_800.0
    assert REFRESH not in repr(tok) and SECRET not in repr(tok)
    assert not hasattr(tok, "refresh")


def test_token_problem_refuses_a_token_that_expires_inside_the_limit():
    now = 1_000_000.0
    assert oc.token_problem(oc.AccessToken(SECRET, now + 3 * 3600), limit=3600, now=now) == ""
    why = oc.token_problem(oc.AccessToken(SECRET, now + 1800), limit=3600, now=now)
    assert "expires in 30 min" in why and "60 min time limit" in why


# ---- the container ---------------------------------------------------------------------------

def _reviewer(tmp_path, **kw):
    args = dict(name="r", net="n", proxy="p", checkout=tmp_path / "work",
                seat_file=tmp_path / "seat", claude_bin=Path("/usr/local/bin/claude"),
                server=SERVER, item="GRPH-9", user="1000:1000")
    args.update(kw)
    return oc.reviewer_argv("docker", **args)


@posix_only
def test_the_reviewer_runs_without_root_home_login_or_docker_socket(tmp_path):
    argv = _reviewer(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    oc.refuse_exposure(argv, home=home, env={oc.TOKEN_ENV: SECRET, oc.KEY_ENV: SEAT_KEY})
    assert argv[argv.index("--user") + 1] == "1000:1000"
    for flag in ("--read-only", "--cap-drop", "no-new-privileges", "--pids-limit"):
        assert flag in argv
    mounts = [argv[i + 1].split(":")[0] for i, a in enumerate(argv) if a == "-v"]
    assert str(home) not in mounts
    assert not any("docker.sock" in m or ".config/gh" in m or ".ssh" in m for m in mounts)
    joined = " ".join(argv)
    assert "GH_TOKEN" not in joined and "GITHUB_TOKEN" not in joined


@posix_only
def test_root_and_a_home_mount_and_the_docker_socket_are_refused(tmp_path):
    home = tmp_path / "home"
    (home / ".config" / "gh").mkdir(parents=True)
    with pytest.raises(oc.OutsideRefused, match="root"):
        oc.refuse_exposure(_reviewer(tmp_path, user="0:0"), home=home)
    with pytest.raises(oc.OutsideRefused, match="root"):
        oc.reviewer_user(uid=0, gid=0)
    for bad in (f"{home}:/h", "/var/run/docker.sock:/var/run/docker.sock",
                f"{home}/.config/gh:/gh:ro"):
        with pytest.raises(oc.OutsideRefused):
            oc.refuse_exposure(["docker", "run", "--user", "1:1", "-v", bad, "img"], home=home)
    with pytest.raises(oc.OutsideRefused, match="GH_TOKEN"):
        oc.refuse_exposure(["docker", "run", "--user", "1:1", "-e", "GH_TOKEN=x"], home=home)


@posix_only
def test_the_token_is_passed_by_name_and_never_on_argv(tmp_path):
    argv = _reviewer(tmp_path)
    i = [j for j, a in enumerate(argv) if a == "-e" and argv[j + 1].startswith(oc.TOKEN_ENV)]
    assert len(i) == 1 and argv[i[0] + 1] == oc.TOKEN_ENV
    assert SECRET not in " ".join(argv)
    with pytest.raises(oc.OutsideRefused, match="by name"):
        oc.refuse_exposure(["docker", "run", "--user", "1:1", "-e", f"{oc.TOKEN_ENV}={SECRET}"],
                           home=tmp_path)
    assert "refreshToken" not in " ".join(argv) and REFRESH not in " ".join(argv)


@posix_only
def test_the_container_is_told_its_launch_is_already_recorded(tmp_path):
    """GRPH-3348. The watcher posts the seat's launch and its own machine before it makes
    the container; the container's `gbfleet up` reads this and does not ask the launch
    route, which its key cannot reach. A plain value, not a credential: it is on argv."""
    from gbfleet.seat import LAUNCH_RECORDED_ENV

    argv = _reviewer(tmp_path)
    assert _container_env(argv, {})[LAUNCH_RECORDED_ENV] == "1"
    home = tmp_path / "home"
    home.mkdir()
    oc.refuse_exposure(argv, home=home, env=oc.docker_client_env(
        {}, token=SECRET, seat_key=SEAT_KEY), watcher_key=WATCHER_KEY)


@posix_only
def test_the_graphban_key_is_passed_by_name_and_is_never_the_watchers(tmp_path):
    argv = _reviewer(tmp_path)
    assert [argv[j + 1] for j, a in enumerate(argv) if a == "-e"
            and argv[j + 1].startswith(oc.KEY_ENV)] == [oc.KEY_ENV]
    home = tmp_path / "home"
    home.mkdir()
    env = oc.docker_client_env({oc.KEY_ENV: WATCHER_KEY, "GH_TOKEN": "x", "DOCKER_HOST": "d"},
                               token=SECRET, seat_key=SEAT_KEY)
    assert env[oc.KEY_ENV] == SEAT_KEY and WATCHER_KEY not in env.values()
    oc.refuse_exposure(argv, home=home, env=env, watcher_key=WATCHER_KEY)
    # The watcher's own key inherited by name: refused.
    with pytest.raises(oc.OutsideRefused, match="watcher's own"):
        oc.refuse_exposure(argv, home=home, env={**env, oc.KEY_ENV: WATCHER_KEY},
                           watcher_key=WATCHER_KEY)
    # No key at all: the container could only exit at `gbfleet up`.
    with pytest.raises(oc.OutsideRefused, match="exit at once"):
        oc.refuse_exposure(argv, home=home, env={**env, oc.KEY_ENV: ""},
                           watcher_key=WATCHER_KEY)
    # A key's value on argv, the seat's or the watcher's: refused.
    with pytest.raises(oc.OutsideRefused, match="by name"):
        oc.refuse_exposure(["docker", "run", "--user", "1:1", "-e", f"{oc.KEY_ENV}={SEAT_KEY}"],
                           home=home, env=env)
    with pytest.raises(oc.OutsideRefused, match="on argv"):
        oc.refuse_exposure(["docker", "run", "--user", "1:1", "--label", WATCHER_KEY],
                           home=home, env=env, watcher_key=WATCHER_KEY)


def _container_env(argv, client_env):
    """What the container's process sees: only what `-e` names, by value or from the client."""
    out = {}
    for j, a in enumerate(argv):
        if a == "-e":
            key, eq, val = argv[j + 1].partition("=")
            if eq:
                out[key] = val
            elif key in client_env:
                out[key] = client_env[key]
    return out


def _container_command(argv):
    return argv[argv.index(oc.DEFAULT_IMAGE) + 1:]


class _PastTheKeyCheck(Exception):
    pass


@posix_only
def test_the_reviewers_command_gets_past_gbfleet_ups_key_check(tmp_path, monkeypatch, capsys):
    """The first build's container exited 2 at once: `gbfleet up: $GBFLEET_API_KEY is not set`.
    The real `gbfleet up` is run here with the container's own command and environment."""
    from gbfleet import cli

    argv = _reviewer(tmp_path)
    command = _container_command(argv)
    assert command[:2] == ["gbfleet", "up"]
    client_env = oc.docker_client_env({oc.KEY_ENV: WATCHER_KEY}, token=SECRET, seat_key=SEAT_KEY)
    seen = {}

    def read_seats(source, server, api_key):
        seen["key"], seen["seats"] = api_key, source
        raise _PastTheKeyCheck

    monkeypatch.setattr(cli, "make_adapter_factory", lambda *a, **k: object())
    monkeypatch.setattr(cli, "read_seats", read_seats)
    monkeypatch.setattr(cli, "_shared_servers", lambda args: {})  # /work exists in the container

    def run_in_container(env):
        for name in list(__import__("os").environ):
            if name.startswith(("GBFLEET_", "CLAUDE_CODE_")):
                monkeypatch.delenv(name)
        for key, val in env.items():
            monkeypatch.setenv(key, val)
        return cli.main(command[1:])

    with pytest.raises(_PastTheKeyCheck):
        run_in_container(_container_env(argv, client_env))
    assert seen == {"key": SEAT_KEY, "seats": "/run/gbfleet/seat"}
    # Without the key by name the same command stops where the first build's did.
    stripped = [a for j, a in enumerate(argv)
                if not (a == oc.KEY_ENV and argv[j - 1] == "-e")
                and not (a == "-e" and argv[j + 1] == oc.KEY_ENV)]
    assert run_in_container(_container_env(stripped, client_env)) == 2
    assert f"${oc.KEY_ENV} is not set" in capsys.readouterr().err


def test_the_network_is_internal_with_the_host_isolated():
    argv = oc.network_create_argv("docker", "gbfleet-outside-grph-9")
    assert "--internal" in argv
    assert "com.docker.network.bridge.gateway_mode_ipv4=isolated" in argv


# ---- the proxy's rules -----------------------------------------------------------------------

def _public(host, port):
    return {"api.anthropic.com": ["160.79.104.10"], "graphban.example.com": ["34.120.0.5"],
            "pypi.org": ["151.101.0.223"], "evil.example": ["192.168.1.1"],
            "router.local": ["192.168.1.1"]}.get(host, ["93.184.215.14"])


def test_the_allow_list_is_the_model_graphban_and_the_listed_sites():
    allowed = oc.allowed_targets(SERVER, ["pypi.org", "files.pythonhosted.org:443"])
    assert allowed == ["api.anthropic.com:443", "graphban.example.com:443", "pypi.org:443",
                       "files.pythonhosted.org:443"]
    for host in ("api.anthropic.com", "graphban.example.com", "pypi.org"):
        ip, why = oc.proxy_decision(host, 443, allowed, resolve=_public)
        assert ip and why == "", (host, why)


def test_the_proxy_refuses_an_unlisted_host_and_a_local_network_address():
    allowed = oc.allowed_targets(SERVER, ["pypi.org", "evil.example"])
    ip, why = oc.proxy_decision("github.com", 443, allowed, resolve=_public)
    assert ip == "" and "not on the outside review's allow list" in why
    for host in ("192.168.1.1", "10.0.0.1", "127.0.0.1", "169.254.169.254", "172.17.0.1"):
        ip, why = oc.proxy_decision(host, 22, allowed, resolve=lambda h, p: [h])
        assert ip == "", host
    # A listed site whose name resolves to the local network is refused too.
    ip, why = oc.proxy_decision("evil.example", 443, allowed, resolve=_public)
    assert ip == "" and "local network address" in why
    # The same address as a listed literal: still refused.
    ip, why = oc.proxy_decision("192.168.1.1", 443, ["192.168.1.1:443"],
                                resolve=lambda h, p: [h])
    assert ip == "" and "local network" in why


def test_a_graphban_on_this_host_is_reached_through_the_host_alias_and_exempt():
    inside, _host = oc.server_target("http://localhost:8000")
    assert inside == "host.docker.internal:8000"
    assert oc.container_server_url("http://localhost:8000/") == "http://host.docker.internal:8000"
    allowed = oc.allowed_targets("http://localhost:8000", [])
    ip, why = oc.proxy_decision("host.docker.internal", 8000, allowed, exempt=[inside],
                                resolve=lambda h, p: ["172.17.0.1"])
    assert ip == "172.17.0.1" and why == ""


def test_a_url_is_split_by_hand_into_the_host_and_port_the_proxy_decides_on():
    from gbfleet import outside_proxy as op

    assert op.split_url("http://user:pw@[::1]:8080/a?b=1#frag") == ("http", "::1", 8080, "/a?b=1")
    assert op.split_url("https://Graphban.Example.com") == ("https", "graphban.example.com", None, "")
    assert op.split_url("http://h?x=1") == ("http", "h", None, "/?x=1")
    assert op.split_target("https://pypi.org/simple") == ("pypi.org", 443)
    assert op.split_target("http://localhost:8000") == ("localhost", 8000)
    assert op.split_target("pypi.org") == ("pypi.org", 443)
    assert op.split_target("[2001:db8::1]:8443") == ("2001:db8::1", 8443)
    # The name a request asks for is the name the allow list is read against: userinfo that
    # looks like a listed host does not make an unlisted one pass.
    assert op.split_target("https://api.anthropic.com:443@evil.example/") == ("evil.example", 443)


def _through_proxy(request: bytes, allowed, exempt):
    """Send `request` through the real proxy handler, with a listener on this machine as the
    far side. Returns `(what the client got, what the far side got)`."""
    import socket
    import threading

    from gbfleet import outside_proxy as op

    far = socket.create_server(("127.0.0.1", 0))
    port = far.getsockname()[1]
    got: dict = {"far": b""}

    stop = threading.Event()

    def serve():
        far.settimeout(0.05)
        conn = None
        while conn is None and not stop.is_set():
            try:
                conn, _ = far.accept()
            except OSError:
                continue
        if conn is None:
            return
        conn.settimeout(5)
        got["far"] = conn.recv(65536)
        conn.sendall(b"HELLO-FROM-FAR")
        conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    client, inside = socket.socketpair()
    client.settimeout(5)
    handler = threading.Thread(
        target=op._handle,
        args=(inside, [a.replace("PORT", str(port)) for a in allowed],
              [e.replace("PORT", str(port)) for e in exempt]), daemon=True)
    handler.start()
    client.sendall(request.replace(b"PORT", str(port).encode()))
    back = b""
    try:
        while (chunk := client.recv(65536)):
            back += chunk
            if b"403 Forbidden" in back or b"HELLO-FROM-FAR" in back:
                break
            if b"Connection established" in back and b"PING" in request and not got.get("sent"):
                got["sent"] = True
                client.sendall(b"PING")
    except OSError:
        pass
    client.close()
    stop.set()
    t.join(5)
    far.close()
    return back, got["far"]


@posix_only
def test_the_running_proxy_relays_a_listed_host_and_refuses_every_other():
    # Graphban on this host is the one local address let through (it is exempt by name).
    back, far = _through_proxy(b"CONNECT 127.0.0.1:PORT HTTP/1.1\r\n\r\nPING",
                               ["127.0.0.1:PORT"], ["127.0.0.1:PORT"])
    assert b"200 Connection established" in back and b"HELLO-FROM-FAR" in back
    assert far == b"PING"
    # A plain-HTTP request to it is forwarded with its path and query, not the full URL.
    back, far = _through_proxy(
        b"GET http://127.0.0.1:PORT/api/mcp?x=1 HTTP/1.1\r\nHost: 127.0.0.1:PORT\r\n\r\n",
        ["127.0.0.1:PORT"], ["127.0.0.1:PORT"])
    assert far.startswith(b"GET /api/mcp?x=1 HTTP/1.1\r\nHost: 127.0.0.1:") and b"HELLO" in back
    # The same local address, listed but NOT exempt: refused, and nothing reaches it.
    back, far = _through_proxy(b"CONNECT 127.0.0.1:PORT HTTP/1.1\r\n\r\n",
                               ["127.0.0.1:PORT"], [])
    assert b"403 Forbidden" in back and b"local network address" in back and far == b""
    # An unlisted host: refused by name, by CONNECT and by plain HTTP.
    back, far = _through_proxy(b"CONNECT 127.0.0.1:PORT HTTP/1.1\r\n\r\n",
                               ["api.anthropic.com:443"], [])
    assert b"403 Forbidden" in back and b"not on the outside review's allow list" in back
    assert far == b""
    back, far = _through_proxy(
        b"GET http://127.0.0.1:PORT/ HTTP/1.1\r\nHost: api.anthropic.com\r\n\r\n",
        ["api.anthropic.com:443"], [])
    assert b"403 Forbidden" in back and far == b""


# ---- one review's life ----------------------------------------------------------------------

class _Docker:
    def __init__(self, fail_at: str = ""):
        self.calls: list[tuple[list[str], dict]] = []
        self.fail_at = fail_at

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if argv[1:3] == ["version", "--format"]:
            return subprocess.CompletedProcess(argv, 0, stdout="29.1.3\n", stderr="")
        code = 1 if self.fail_at and self.fail_at in argv else 0
        return subprocess.CompletedProcess(argv, code, stdout="", stderr="")


def _job(tmp_path, revoked, **kw):
    creds = tmp_path / "creds.json"
    creds.write_text(json.dumps({"claudeAiOauth": {
        "accessToken": SECRET, "refreshToken": REFRESH, "expiresAt": 4_102_444_800_000}}))
    (tmp_path / "work").mkdir(exist_ok=True)
    (tmp_path / "seat").write_text("SEAT\n")
    kw.setdefault("seat_key", SEAT_KEY)
    return oc.OutsideReview(item="GRPH-9", checkout=tmp_path / "work",
                            seat_file=tmp_path / "seat", server=SERVER,
                            package_sites=["pypi.org"], revoke=lambda: revoked.append(1),
                            claude_bin=Path("/usr/bin/true"), credentials=creds, **kw)


@posix_only
def test_the_container_is_removed_and_the_seat_revoked_when_the_review_ends(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GH_TOKEN", "host-login")
    monkeypatch.setenv(oc.KEY_ENV, WATCHER_KEY)
    monkeypatch.setenv("DOCKER_HOST", "unix:///run/user/1000/docker.sock")
    revoked: list[int] = []
    docker = _Docker()
    code = oc.run_outside_review(_job(tmp_path, revoked), run=docker,
                                 which=lambda n: f"/usr/bin/{n}", log=lambda s: None)
    assert code == 0 and revoked == [1]
    argvs = [c[0] for c in docker.calls]
    run_reviewer = next(c for c in docker.calls if "gbfleet-outside-grph-9-reviewer" in c[0]
                        and c[0][1] == "run")
    env = run_reviewer[1]["env"]
    assert env[oc.TOKEN_ENV] == SECRET and "GH_TOKEN" not in env
    assert env[oc.KEY_ENV] == SEAT_KEY
    assert SECRET not in " ".join(run_reviewer[0]) and REFRESH not in json.dumps(env)
    assert SEAT_KEY not in " ".join(run_reviewer[0])
    # ONE environment for every docker call: the network, the proxy, the reviewer and the
    # cleanup all reach the daemon DOCKER_HOST names, and none carries the watcher's key.
    assert len(docker.calls) >= 8
    for call_argv, kw in docker.calls:
        assert kw["env"] is env, call_argv
        assert kw["env"]["DOCKER_HOST"] == "unix:///run/user/1000/docker.sock"
        assert WATCHER_KEY not in kw["env"].values()
        assert WATCHER_KEY not in " ".join(call_argv)
    # ...and DOCKER_HOST is never named for the container.
    for call_argv, _kw in docker.calls:
        assert not any(a.startswith("DOCKER_HOST") for a in call_argv)
    tail = argvs[-3:]
    assert tail == [["/usr/bin/docker", "rm", "-f", "gbfleet-outside-grph-9-reviewer"],
                    ["/usr/bin/docker", "rm", "-f", "gbfleet-outside-grph-9-proxy"],
                    ["/usr/bin/docker", "network", "rm", "gbfleet-outside-grph-9"]]


@posix_only
def test_a_failed_start_still_removes_what_was_made_and_revokes_the_seat(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    revoked: list[int] = []
    docker = _Docker(fail_at="connect")
    with pytest.raises(oc.OutsideRefused, match="connect the proxy"):
        oc.run_outside_review(_job(tmp_path, revoked), run=docker,
                              which=lambda n: f"/usr/bin/{n}", log=lambda s: None)
    assert revoked == [1]
    argvs = [c[0] for c in docker.calls]
    assert ["/usr/bin/docker", "rm", "-f", "gbfleet-outside-grph-9-proxy"] in argvs
    assert ["/usr/bin/docker", "network", "rm", "gbfleet-outside-grph-9"] in argvs
    assert not any("gbfleet-outside-grph-9-reviewer" in a and a[1] == "run" for a in argvs)


@posix_only
def test_a_review_with_no_seat_limited_key_starts_no_container_and_revokes(tmp_path, monkeypatch):
    monkeypatch.setenv(oc.KEY_ENV, WATCHER_KEY)
    revoked: list[int] = []
    docker = _Docker()
    with pytest.raises(oc.OutsideRefused, match="no Graphban key limited to its review seat"):
        oc.run_outside_review(_job(tmp_path, revoked, seat_key=""), run=docker,
                              which=lambda n: f"/usr/bin/{n}", log=lambda s: None)
    assert docker.calls == [] and revoked == [1]


@posix_only
def test_the_watchers_own_key_as_the_seat_key_is_refused_before_any_container(
        tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv(oc.KEY_ENV, WATCHER_KEY)
    revoked: list[int] = []
    docker = _Docker()
    with pytest.raises(oc.OutsideRefused, match="watcher's own"):
        oc.run_outside_review(_job(tmp_path, revoked, seat_key=WATCHER_KEY), run=docker,
                              which=lambda n: f"/usr/bin/{n}", log=lambda s: None)
    assert [c[0][1] for c in docker.calls] == ["version"] and revoked == [1]


@posix_only
def test_no_runtime_starts_no_container_and_still_revokes(tmp_path):
    revoked: list[int] = []
    docker = _Docker()
    with pytest.raises(oc.OutsideRefused, match="no container runtime"):
        oc.run_outside_review(_job(tmp_path, revoked), run=docker, which=lambda n: None,
                              log=lambda s: None)
    assert docker.calls == [] and revoked == [1]


@posix_only
def test_an_expiring_token_refuses_before_any_container(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    revoked: list[int] = []
    docker = _Docker()
    job = _job(tmp_path, revoked)
    with pytest.raises(oc.OutsideRefused, match="expires in"):
        oc.run_outside_review(job, run=docker, which=lambda n: f"/usr/bin/{n}",
                              now=lambda: 4_102_444_800.0 - 60, log=lambda s: None)
    assert [c[0][1] for c in docker.calls] == ["version"] and revoked == [1]


def _wait(child):
    for _ in range(500):
        if child.poll() is not None:
            return child.poll()
        __import__("time").sleep(0.01)
    raise AssertionError("the outside review never ended")


@posix_only
def test_a_refused_outside_review_writes_the_reason_and_revokes(tmp_path):
    reasons: list[str] = []
    revoked: list[int] = []
    seen: dict = {}

    def refuse(job, **k):
        seen["mode"] = oct(job.seat_file.stat().st_mode & 0o777)
        seen["key"] = job.seat_key
        raise oc.OutsideRefused("no container runtime on this machine")

    child = watcher.spawn_outside_reviewer(
        _outside(), "SEAT", repo=tmp_path, directory=tmp_path / "w", server=SERVER, model="",
        revoke=lambda: revoked.append(1), refused=reasons.append, log=lambda s: None,
        seat_key=lambda row, code: SEAT_KEY, watcher_key=WATCHER_KEY,
        prepare=lambda *a: tmp_path, runner=refuse)
    assert _wait(child) == 3 and reasons == ["no container runtime on this machine"]
    assert revoked == [1] and seen == {"mode": "0o600", "key": SEAT_KEY}
    # Nothing of the review is left: no pid mark, no seat file, no checkout.
    assert not (tmp_path / "w" / "review-GRPH-9.pid").exists()
    assert not (tmp_path / "w" / "review-GRPH-9.seats").exists()
    assert not (tmp_path / "w" / "outside-GRPH-9").exists()


@posix_only
def test_with_no_seat_key_minter_the_review_is_refused_and_the_seat_revoked(tmp_path):
    reasons: list[str] = []
    revoked: list[int] = []
    ran: list[int] = []
    child = watcher.spawn_outside_reviewer(
        _outside(), "SEAT", repo=tmp_path, directory=tmp_path / "w", server=SERVER, model="",
        revoke=lambda: revoked.append(1), refused=reasons.append, log=lambda s: None,
        watcher_key=WATCHER_KEY, prepare=lambda *a: ran.append(1),
        runner=lambda job, **k: ran.append(2))
    assert _wait(child) == 3 and reasons == [watcher.NO_SEAT_KEY]
    assert revoked == [1] and ran == []


@posix_only
def test_a_container_that_exits_non_zero_leaves_the_reason_on_the_item(tmp_path):
    reasons: list[str] = []
    child = watcher.spawn_outside_reviewer(
        _outside(), "SEAT", repo=tmp_path, directory=tmp_path / "w", server=SERVER, model="",
        revoke=lambda: None, refused=reasons.append, log=lambda s: None,
        seat_key=lambda row, code: SEAT_KEY, prepare=lambda *a: tmp_path,
        runner=lambda job, **k: 2)
    assert _wait(child) == 2
    assert len(reasons) == 1 and "the reviewer's container exited 2" in reasons[0]


@posix_only
def test_a_key_mint_that_fails_starts_nothing_revokes_the_seat_and_says_why(tmp_path):
    reasons: list[str] = []
    revoked: list[int] = []
    ran: list[int] = []

    def no_key(row, code):
        raise RuntimeError("/api/fleet/keys: HTTP 403: not the seat's minter")

    child = watcher.spawn_outside_reviewer(
        _outside(), "SEAT", repo=tmp_path, directory=tmp_path / "w", server=SERVER, model="",
        revoke=lambda: revoked.append(1), refused=reasons.append, log=lambda s: None,
        seat_key=no_key, watcher_key=WATCHER_KEY, prepare=lambda *a: ran.append(1),
        runner=lambda job, **k: ran.append(2))
    assert _wait(child) == 3 and revoked == [1] and ran == []
    assert len(reasons) == 1 and "HTTP 403: not the seat's minter" in reasons[0]
    assert "never handed to the container" in reasons[0]


@posix_only
def test_a_checkout_that_fails_after_the_key_was_minted_still_revokes_the_seat(tmp_path):
    # The key is live from the mint on; it must not outlast a review that never started.
    revoked: list[int] = []

    def broken(*a):
        raise subprocess.CalledProcessError(128, ["git", "fetch"])

    child = watcher.spawn_outside_reviewer(
        _outside(), "SEAT", repo=tmp_path, directory=tmp_path / "w", server=SERVER, model="",
        revoke=lambda: revoked.append(1), refused=lambda why: None, log=lambda s: None,
        seat_key=lambda row, code: SEAT_KEY, watcher_key=WATCHER_KEY, prepare=broken,
        runner=lambda job, **k: 0)
    assert _wait(child) == 1 and revoked == [1]


# ---- the key the container holds: minted for one seat and one item (GRPH-3087) ---------------

def _graphban(handler, key=WATCHER_KEY):
    import httpx

    from gbfleet.client import Graphban

    return Graphban("http://graphban.invalid", key, project_id="alpha",
                    transport=httpx.MockTransport(handler))


def _key_route(reply, sent):
    import httpx

    def handler(request):
        sent.append((request.url.path, json.loads(request.content),
                     request.headers.get("x-api-key")))
        status, body = reply(json.loads(request.content))
        return httpx.Response(status, json=body)
    return handler


def _bound(body):
    return 201, {"id": "k1", "plaintext": SEAT_KEY, "role": "worker", "roles": ["worker"],
                 "wave": body["wave"], "review_seat": body["review_seat"], "item": body["item"]}


def test_the_key_is_asked_for_one_seat_and_one_item_and_nothing_wider(tmp_path):
    sent: list = []
    gb = _graphban(_key_route(_bound, sent))
    key = gb.mint_review_seat_key(seat="ENR-7", item="GRPH-9", wave="review-ready-GRPH-9")
    assert key == SEAT_KEY
    (path, body, asked_with), = sent
    assert path == "/api/fleet/keys" and asked_with == WATCHER_KEY
    assert body == {"project_id": "alpha", "role": "worker", "wave": "review-ready-GRPH-9",
                    "label": "outside review of GRPH-9", "review_seat": "ENR-7",
                    "item": "GRPH-9"}


@pytest.mark.parametrize("payload", [
    {"project_id": "alpha", "role": "planner", "wave": "w"},
    {"project_id": "alpha", "role": "worker", "wave": "w"},
    {"project_id": "alpha", "role": "worker", "wave": "w", "review_seat": "ENR-7"},
    {"project_id": "alpha", "role": "worker", "wave": "w", "item": "GRPH-9"},
    {"project_id": "alpha", "role": "planner", "review_seat": "ENR-7", "item": "GRPH-9"},
    {"project_id": "alpha", "role": "worker", "also": ["planner"], "review_seat": "ENR-7",
     "item": "GRPH-9"},
])
def test_the_client_posts_no_other_body_to_the_key_route(payload):
    from gbfleet.client import FLEET_KEYS_PATH, NotPermitted

    sent: list = []
    gb = _graphban(_key_route(_bound, sent))
    with pytest.raises(NotPermitted):
        gb._post(FLEET_KEYS_PATH, payload, timeout=1.0, strict=True)
    assert sent == []


def test_a_server_that_ignores_the_binding_gets_its_key_dropped():
    from gbfleet.client import ReviewSeatKeyUnsupported

    # A server from before GRPH-3087 does not know the two fields: it answers with an
    # ordinary worker wave key. That key reaches build work; it is never returned.
    def unbound(body):
        return 201, {"id": "k1", "plaintext": "gb_sk_UNBOUND-WAVE-KEY", "role": "worker",
                     "wave": body["wave"]}

    def other_seat(body):
        return 201, {**_bound(body)[1], "review_seat": "ENR-OTHER"}

    def other_item(body):
        return 201, {**_bound(body)[1], "item": "GRPH-1"}

    def wider(body):
        return 201, {**_bound(body)[1], "roles": ["worker", "planner"]}

    for reply in (unbound, other_seat, other_item, wider):
        with pytest.raises(ReviewSeatKeyUnsupported) as err:
            _graphban(_key_route(reply, [])).mint_review_seat_key(
                seat="ENR-7", item="GRPH-9", wave="w")
        assert "UNBOUND" not in str(err.value) and SEAT_KEY not in str(err.value)


def test_a_refused_mint_raises_and_an_unknown_seat_asks_nothing():
    from gbfleet.client import ObservationRefused

    sent: list = []
    gb = _graphban(_key_route(lambda body: (403, {"detail": "not the seat's minter"}), sent))
    with pytest.raises(ObservationRefused) as err:
        gb.mint_review_seat_key(seat="ENR-7", item="GRPH-9", wave="w")
    assert err.value.status == 403 and len(sent) == 1
    with pytest.raises(ObservationRefused):
        gb.mint_review_seat_key(seat="", item="GRPH-9", wave="w")
    assert len(sent) == 1


class _Mcp:
    """The watcher's MCP client as `Minter` uses it."""

    def __init__(self):
        self.calls: list = []

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "register_agent":
            return {"agent_id": "GRPH-A1", "active_role": "planner"}
        return {"enrolment_code": "WORKER-CODE", "seat_id": "ENR-7"}


def _seat_key_mint(reply, sent):
    mcp = _Mcp()
    minter = watcher.Minter(mcp, label="watcher")
    code = minter(_outside())
    return watcher.SeatKeyMint(_graphban(_key_route(reply, sent)), minter), code


def test_the_watcher_mints_the_key_for_the_seat_it_just_minted(tmp_path):
    sent: list = []
    mint, code = _seat_key_mint(_bound, sent)
    assert code == "WORKER-CODE" and mint(_outside(), code) == SEAT_KEY
    (_path, body, asked_with), = sent
    # The seat's ID names it; the enrolment code — the secret a child registers with — is
    # not sent anywhere but the seat file.
    assert body["review_seat"] == "ENR-7" and body["item"] == "GRPH-9"
    assert "WORKER-CODE" not in json.dumps(body) and asked_with == WATCHER_KEY
    # The wave is the one `retire_wave` revokes when the review ends.
    assert body["wave"] == f"{watcher.wave_tag(watcher.REVIEW_READY)}GRPH-9" == mint.wave(_outside())
    assert mint.gate.__self__.cannot == ""


def test_a_server_that_cannot_mint_the_key_is_refused_at_the_gate_from_then_on(tmp_path):
    from gbfleet.client import ObservationRefused

    sent: list = []
    mint, code = _seat_key_mint(lambda body: (404, {"detail": "Not Found"}), sent)
    with pytest.raises(ObservationRefused):
        mint(_outside(), code)
    why = mint.gate(_outside())
    assert "would not mint a Graphban key limited to one review seat" in why
    assert "never handed to the container" in why
    # The next cycles ask the gate first: no seat is minted, nothing starts, one note.
    notes, began = [], []
    for _ in range(3):
        got, _s, _o, minted, _logs = _cycle(
            [_outside()], tmp_path, allow_outside=True, outside_gate=mint.gate,
            start_outside=lambda row, c: began.append(row["id"]),
            note=lambda item, w: notes.append((item, w)))
        assert got == [] and minted == [] and began == []
    assert notes == [("GRPH-9", why)] and len(sent) == 1


def test_a_refusal_about_one_seat_does_not_close_the_gate(tmp_path, monkeypatch):
    from gbfleet.client import ObservationRefused

    mint, code = _seat_key_mint(lambda body: (422, {"detail": "that seat is already used"}), [])
    with pytest.raises(ObservationRefused):
        mint(_outside(), code)
    monkeypatch.setattr(watcher, "outside_gate", lambda row: "")
    assert mint.cannot == "" and mint.gate(_outside()) == ""


# ---- the checkout: the real git steps against a hub that holds refs/pull/<n>/head ----------

def _git(cwd, *args):
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
           "PATH": __import__("os").environ["PATH"], "HOME": str(cwd)}
    got = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env)
    assert got.returncode == 0, (args, got.stderr)
    return got.stdout.strip()


@pytest.fixture()
def hub(tmp_path, monkeypatch):
    """A bare hub as GitHub serves a pull request: `main`, and `refs/pull/7/head` (and the
    test merge `refs/pull/7/merge`) for a branch that is on no `refs/heads`. `repo` is the
    watcher's clone of it, made before the pull request existed."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    bare = tmp_path / "hub.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(bare)], check=True)
    _git(seed, "init", "--quiet", "-b", "main")
    (seed / "app.py").write_text("print('base')\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "--quiet", "-m", "base")
    base = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "--quiet", str(bare), "main")
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "--quiet", str(bare), str(repo)], check=True)
    # The pull request arrives afterwards, from a branch the hub keeps only under refs/pull.
    _git(seed, "checkout", "--quiet", "-b", "feature")
    (seed / "app.py").write_text("print('from the pull request')\n")
    _git(seed, "commit", "--quiet", "-am", "the change")
    head = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "--quiet", str(bare), "feature:refs/pull/7/head")
    _git(seed, "checkout", "--quiet", "main")
    _git(seed, "merge", "--quiet", "--no-ff", "-m", "test merge", "feature")
    _git(seed, "push", "--quiet", str(bare), "HEAD:refs/pull/7/merge")
    return {"bare": bare, "repo": repo, "seed": seed, "head": head, "base": base}


@posix_only
def test_the_checkout_is_the_pull_requests_head_fetched_from_the_real_remote(hub, tmp_path):
    repo = hub["repo"]
    # The watcher's clone holds no refs/pull/*: fetching it from the clone is what failed.
    assert "refs/pull" not in _git(repo, "for-each-ref")
    dest = watcher.prepare_outside_checkout(repo, tmp_path / "w" / "work", 7,
                                            log=lambda s: None)
    assert _git(dest, "rev-parse", "HEAD") == hub["head"]
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == watcher.OUTSIDE_BRANCH
    assert (dest / "app.py").read_text() == "print('from the pull request')\n"
    # The base the pull request is measured against, so the reviewer can diff.
    assert _git(dest, "rev-parse", watcher.OUTSIDE_BASE_BRANCH) == hub["base"]
    assert _git(dest, "diff", "--name-only", f"{watcher.OUTSIDE_BASE_BRANCH}...HEAD") == "app.py"
    # No remote, no way back to the hub or the watcher's clone, and nothing else in it.
    assert _git(dest, "remote") == ""
    config = (dest / ".git" / "config").read_text()
    assert "url" not in config and str(hub["bare"]) not in config and str(repo) not in config
    refs = _git(dest, "for-each-ref", "--format=%(refname)").splitlines()
    assert sorted(refs) == ["refs/heads/outside-review", "refs/heads/outside-review-base"]
    # The watcher's clone is left as it was: the private ref it held the head under is gone.
    assert "refs/gbfleet" not in _git(repo, "for-each-ref")


@posix_only
def test_a_pull_request_with_no_test_merge_is_checked_out_without_a_base(hub, tmp_path):
    _git(hub["bare"], "update-ref", "-d", "refs/pull/7/merge")
    logs: list[str] = []
    dest = watcher.prepare_outside_checkout(hub["repo"], tmp_path / "w" / "work", 7,
                                            log=logs.append)
    assert _git(dest, "rev-parse", "HEAD") == hub["head"]
    assert _git(dest, "for-each-ref", "--format=%(refname)") == "refs/heads/outside-review"
    assert any("no test merge" in line for line in logs)


@posix_only
def test_a_pull_request_the_remote_does_not_have_is_refused_by_name(hub, tmp_path):
    with pytest.raises(oc.OutsideRefused, match="could not prepare the checkout") as exc:
        watcher.prepare_outside_checkout(hub["repo"], tmp_path / "w" / "work", 8,
                                         log=lambda s: None)
    assert "pull/8/head" in str(exc.value)
    assert "refs/gbfleet" not in _git(hub["repo"], "for-each-ref")


@posix_only
def test_a_clone_with_no_remote_is_refused(hub, tmp_path):
    _git(hub["repo"], "remote", "remove", "origin")
    with pytest.raises(oc.OutsideRefused, match="has no remote"):
        watcher.prepare_outside_checkout(hub["repo"], tmp_path / "w" / "work", 7,
                                         log=lambda s: None)


@posix_only
def test_the_whole_spawn_path_reaches_the_container_with_a_real_checkout(hub, tmp_path):
    """`prepare` is NOT stubbed: the runner is handed a job whose checkout is the pull
    request's head, made by the real git steps, and whose key is the seat's."""
    seen: dict = {}

    def container(job, **k):
        seen["head"] = _git(job.checkout, "rev-parse", "HEAD")
        seen["key"], seen["sites"] = job.seat_key, job.package_sites
        return 0

    reasons: list[str] = []
    revoked: list[int] = []
    child = watcher.spawn_outside_reviewer(
        _outside(), "SEAT", repo=hub["repo"], directory=tmp_path / "w", server=SERVER,
        model="", revoke=lambda: revoked.append(1), refused=reasons.append,
        log=lambda s: None, seat_key=lambda row, code: SEAT_KEY, watcher_key=WATCHER_KEY,
        runner=container)
    assert _wait(child) == 0 and reasons == []
    assert seen == {"head": hub["head"], "key": SEAT_KEY, "sites": ["pypi.org"]}
    assert not (tmp_path / "w" / "outside-GRPH-9").exists()


# ---- `gbfleet up` in the container: only the routes the seat key reaches ---------------------

#: Every route a review-seat key reaches (backend `app.security.deps.REVIEW_SEAT_KEY_ROUTES`,
#: GRPH-3087). The server answers 403 on anything else when asked with that key.
SEAT_KEY_ROUTES = ("/api/mcp", "/api/fleet/observations", "/api/fleet/attempts")


@posix_only
@pytest.mark.parametrize("model", ["", "opus"])
def test_gbfleet_up_starts_the_reviewer_when_only_the_seat_keys_routes_answer(
        hub, tmp_path, monkeypatch, scripts, state, capsys, model):
    """The container's own `gbfleet up` command, run for real — the parser, the key, the seat
    file, the supervisor, a child process — in a real outside checkout (no remote), against
    a server that answers the three routes a review-seat key reaches and 403 on every other.
    A child is started, and the wave does not stop on a refused route.

    With a named model too (GRPH-3348): `up --model` declares the seat's launch, and the
    launch route is not one of the three. The watcher on the host recorded the launch and
    its own machine before it made the container, and says so in the container's
    environment (`seat.LAUNCH_RECORDED_ENV`), so `up` does not ask."""
    import httpx

    from gbfleet import cli, server_compat
    from gbfleet.client import Graphban

    checkout = watcher.prepare_outside_checkout(hub["repo"], tmp_path / "work", 7,
                                                log=lambda s: None)
    seat = tmp_path / "seat"
    seat.write_text("WORKER-SEAT\n")
    argv = _reviewer(tmp_path, model=model)
    # The container's paths, as its own mounts map them onto this machine. The container's
    # root is read-only, so a path `up` is given that is under no writable mount is a path it
    # cannot write: the repository and the workspace must both be mounts.
    mounts = {inside: Path(host) for host, inside, _mode in (
        argv[j + 1].split(":") for j, a in enumerate(argv) if a == "-v")}
    assert "--read-only" in argv
    assert mounts["/work"] == checkout and mounts[oc.WORKSPACE_MOUNT] == oc.workspace_for(checkout)
    workspace = mounts[oc.WORKSPACE_MOUNT]
    workspace.mkdir()
    inside = _container_command(argv)
    assert inside[inside.index("--repo") + 1] == "/work"
    assert inside[inside.index("--workspace") + 1] == oc.WORKSPACE_MOUNT
    assert f"{workspace}:{oc.WORKSPACE_MOUNT}:rw" in argv
    command = [str(mounts[a]) if a in mounts else a for a in inside]
    assert command[:2] == ["gbfleet", "up"] and str(checkout) in command and str(seat) in command

    asked: list[tuple[str, str]] = []
    refused: list[str] = []
    keys: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        keys.add(request.headers.get("x-api-key", ""))
        if path not in SEAT_KEY_ROUTES:
            refused.append(f"{request.method} {path}")
            return httpx.Response(403, json={"detail": "a review-seat key does not reach this"})
        body = json.loads(request.content or b"{}")
        if path != "/api/mcp":
            asked.append((path, str(body.get("kind") or "")))
            if body.get("kind") == "seats":
                return httpx.Response(200, json={"kind": "seats", "ok": True, "checked": [
                    {"index": i, "seat": "", "ok": True, "minted_by": "GRPH-P1"}
                    for i, _ in enumerate(body.get("seats") or [])]})
            return httpx.Response(200, json={"ok": True})
        method = body.get("method")
        if method == "initialize":
            asked.append((path, "initialize"))
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "graphban", "version": server_compat.RELEASED_WITH}}})
        tool = (body.get("params") or {}).get("name") or str(method)
        asked.append((path, tool))
        if tool == "propose_allocation":
            payload = {"workers": 0, "reviewers": 0, "mapping": [], "rationale": "one reviewer"}
        elif tool == "fleet_status":
            trees = sorted(p for p in workspace.glob("*") if p.is_dir() and p.name != "logs")
            payload = {"agents": [{"id": f"GRPH-A{i + 1}", "worktree": str(p), "state": "idle",
                                   "enrolled": True, "enrolment_id": f"seat-{i + 1}",
                                   "holdings": []} for i, p in enumerate(trees)]}
        else:
            payload = {}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload}})

    monkeypatch.setattr(cli, "Graphban", lambda *a, **kw: Graphban(
        *a, transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(cli, "make_adapter_factory", lambda *a, **k: cli.make_launch_factory(
        "claude", [str(scripts["python"]), str(scripts["works_then_exits"])]))
    client_env = oc.docker_client_env({oc.KEY_ENV: WATCHER_KEY}, token=SECRET, seat_key=SEAT_KEY)
    for name in list(os.environ):
        if name.startswith(("GBFLEET_", "CLAUDE_CODE_")):
            monkeypatch.delenv(name)
    for key, val in _container_env(argv, client_env).items():
        if key not in ("HOME",) and not key.lower().endswith("_proxy"):
            monkeypatch.setenv(key, val)
    monkeypatch.setattr("tempfile.tempdir", str(state))  # the supervisor's state root

    before = sorted(p.name for p in tmp_path.iterdir())
    code = cli.main(command[1:])
    out = capsys.readouterr()

    assert code == 0, out.err
    assert "spawned 1" in out.out and "no remote" in out.out, out.out
    # The child ran in a worktree of the checkout, cut from the pull request's head, inside
    # the mounted workspace — and nothing was made beside the repository, where the
    # container could not have written it.
    assert any(workspace.iterdir())
    branch, = _git(checkout, "for-each-ref", "--format=%(refname:short)",
                   "refs/heads/gb/").splitlines()
    assert branch.startswith("gb/review-grph-9-")
    assert _git(checkout, "merge-base", branch, "outside-review") == hub["head"]
    assert _git(checkout, "show", f"{branch}:app.py") == "print('from the pull request')"
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    # Asked with the seat's key and never the watcher's, on the three routes only: nothing
    # `up` needs before or after it starts a child is refused.
    assert keys == {SEAT_KEY}
    assert refused == [], f"`gbfleet up` asked for a route the seat key does not reach: {refused}"
    assert {path for path, _what in asked} <= set(SEAT_KEY_ROUTES)
    assert ("/api/fleet/observations", "seats") in asked  # the start-up seat check
    assert {"initialize", "propose_allocation", "fleet_status"} <= {w for _p, w in asked}

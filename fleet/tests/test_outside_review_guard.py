"""GRPH-3053 (P149 "Running code from outside"): an outside review runs only in its container.

The watcher's limits (`watcher.review_cycle`) and the container's rules
(`outside_container`) are tested without a container runtime: the argv, the proxy's allow
list, the token, the preflight and the cleanup are pure or take a fake `run`.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import outside_container as oc
from gbfleet import watcher

SERVER = "https://graphban.example.com"
SECRET = "sk-ant-oat01-ACCESS-VALUE"
REFRESH = "sk-ant-ort01-REFRESH-VALUE"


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
        which=lambda name: None))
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


# ---- preflight ------------------------------------------------------------------------------

def _ran(stdout="", code=0):
    return lambda argv, **kw: subprocess.CompletedProcess(argv, code, stdout=stdout, stderr="")


def test_runtime_problem_names_a_missing_runtime_and_an_old_docker():
    assert "no container runtime" in oc.runtime_problem(which=lambda n: None)
    old = oc.runtime_problem(which=lambda n: "/usr/bin/docker", run=_ran("27.5.1\n"))
    assert "Docker 27.5.1" in old and "28" in old
    assert oc.runtime_problem(which=lambda n: "/usr/bin/docker", run=_ran("29.1.3\n")) == ""
    assert "did not answer" in oc.runtime_problem(which=lambda n: "/usr/bin/docker",
                                                  run=_ran("", 1))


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


def test_the_reviewer_runs_without_root_home_login_or_docker_socket(tmp_path):
    argv = _reviewer(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    oc.refuse_exposure(argv, home=home, env={oc.TOKEN_ENV: SECRET})
    assert argv[argv.index("--user") + 1] == "1000:1000"
    for flag in ("--read-only", "--cap-drop", "no-new-privileges", "--pids-limit"):
        assert flag in argv
    mounts = [argv[i + 1].split(":")[0] for i, a in enumerate(argv) if a == "-v"]
    assert str(home) not in mounts
    assert not any("docker.sock" in m or ".config/gh" in m or ".ssh" in m for m in mounts)
    joined = " ".join(argv)
    assert "GH_TOKEN" not in joined and "GITHUB_TOKEN" not in joined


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


def test_the_token_is_passed_by_name_and_never_on_argv(tmp_path):
    argv = _reviewer(tmp_path)
    i = [j for j, a in enumerate(argv) if a == "-e" and argv[j + 1].startswith(oc.TOKEN_ENV)]
    assert len(i) == 1 and argv[i[0] + 1] == oc.TOKEN_ENV
    assert SECRET not in " ".join(argv)
    with pytest.raises(oc.OutsideRefused, match="by name"):
        oc.refuse_exposure(["docker", "run", "--user", "1:1", "-e", f"{oc.TOKEN_ENV}={SECRET}"],
                           home=tmp_path)
    assert "refreshToken" not in " ".join(argv) and REFRESH not in " ".join(argv)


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
    return oc.OutsideReview(item="GRPH-9", checkout=tmp_path / "work",
                            seat_file=tmp_path / "seat", server=SERVER,
                            package_sites=["pypi.org"], revoke=lambda: revoked.append(1),
                            claude_bin=Path("/usr/bin/true"), credentials=creds, **kw)


def test_the_container_is_removed_and_the_seat_revoked_when_the_review_ends(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GH_TOKEN", "host-login")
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
    assert SECRET not in " ".join(run_reviewer[0]) and REFRESH not in json.dumps(env)
    tail = argvs[-3:]
    assert tail == [["/usr/bin/docker", "rm", "-f", "gbfleet-outside-grph-9-reviewer"],
                    ["/usr/bin/docker", "rm", "-f", "gbfleet-outside-grph-9-proxy"],
                    ["/usr/bin/docker", "network", "rm", "gbfleet-outside-grph-9"]]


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


def test_no_runtime_starts_no_container_and_still_revokes(tmp_path):
    revoked: list[int] = []
    docker = _Docker()
    with pytest.raises(oc.OutsideRefused, match="no container runtime"):
        oc.run_outside_review(_job(tmp_path, revoked), run=docker, which=lambda n: None,
                              log=lambda s: None)
    assert docker.calls == [] and revoked == [1]


def test_an_expiring_token_refuses_before_any_container(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    revoked: list[int] = []
    docker = _Docker()
    job = _job(tmp_path, revoked)
    with pytest.raises(oc.OutsideRefused, match="expires in"):
        oc.run_outside_review(job, run=docker, which=lambda n: f"/usr/bin/{n}",
                              now=lambda: 4_102_444_800.0 - 60, log=lambda s: None)
    assert [c[0][1] for c in docker.calls] == ["version"] and revoked == [1]


def test_a_refused_outside_review_writes_the_reason_and_revokes(tmp_path):
    reasons: list[str] = []
    revoked: list[int] = []

    def refuse(*a, **k):
        raise oc.OutsideRefused("no container runtime on this machine")

    child = watcher.spawn_outside_reviewer(
        _outside(), "SEAT", repo=tmp_path, directory=tmp_path / "w", server=SERVER, model="",
        revoke=lambda: revoked.append(1), refused=reasons.append, log=lambda s: None,
        prepare=lambda *a: tmp_path, runner=refuse)
    for _ in range(200):
        if child.poll() is not None:
            break
        __import__("time").sleep(0.01)
    assert child.poll() == 3 and reasons == ["no container runtime on this machine"]
    assert revoked == [1]
    assert not (tmp_path / "w" / "review-GRPH-9.pid").exists()
    seat = tmp_path / "w" / "review-GRPH-9.seats"
    assert oct(seat.stat().st_mode & 0o777) == "0o600"

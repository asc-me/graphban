"""Instance update check — three states, unknown is not current (P32)."""
import pytest

from app.services import instance_update as svc

_real_fetch_tag = svc.fetch_tag  # before the autouse fixture swaps it out


_real_fetch_release_list = svc.fetch_release_list


@pytest.fixture(autouse=True)
def _offline_tag_feed(monkeypatch):
    """REST tests look up fetch_tag and the releases list at call time. Do not hit GitHub.

    The Updates check asks for the newest cut on each channel. A list that was not
    stubbed would open a socket, and on a Beta box an unread list must stay unread.
    """
    monkeypatch.setattr(svc, "fetch_tag", lambda tag: None)
    monkeypatch.setattr(svc, "fetch_release_list", lambda: None)
    svc._cache.update(at=0.0, payload=None, channel="", cuts=False)
    svc.reset_github_state()


def test_placeholder_version_is_unknown_even_when_the_feed_matches():
    """0.1.0 matching a 0.1.0 tag would read as current. That is the lie this exists to stop."""
    got = svc.check(
        fetch=lambda: {"tag": "0.1.0", "url": "https://example/0.1.0"},
        run={"version": "0.1.0", "git_sha": "abc"},
        hosted=False,
    )
    assert got["state"] == "unknown"
    assert got["apply"] is False
    assert "not current" in got["note"]


def test_unreachable_feed_is_unknown_not_current():
    got = svc.check(
        fetch=lambda: None,
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=False,
    )
    assert got["state"] == "unknown"
    assert got["latest"] is None
    assert "not current" in got["note"]


def test_matching_cut_is_current():
    got = svc.check(
        fetch=lambda: {"tag": "2026.09.1", "url": "https://github.com/asc-me/graphban/releases/tag/2026.09.1"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=False,
    )
    assert got["state"] == "current"
    assert got["latest"]["tag"] == "2026.09.1"
    assert got["apply"] is False


def test_newer_tag_is_available():
    got = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/2026.10.1"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=True,
    )
    assert got["state"] == "available"
    assert got["hosted"] is True
    assert got["apply"] is False


def test_v_prefix_on_the_tag_does_not_invent_a_mismatch():
    got = svc.check(
        fetch=lambda: {"tag": "v2026.09.1", "url": "https://example"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
    )
    assert got["state"] == "current"
    assert got["latest"]["tag"] == "2026.09.1"


def test_fetch_latest_strips_v_and_drops_empty(monkeypatch):
    class _Resp:
        status_code = 200
        def json(self):
            return {"tag_name": "v2026.09.1", "html_url": "https://github.com/asc-me/graphban/releases/tag/2026.09.1"}

    monkeypatch.setattr(svc.httpx, "get", lambda *a, **k: _Resp())
    got = svc.fetch_latest()
    assert got == {
        "tag": "2026.09.1",
        "url": "https://github.com/asc-me/graphban/releases/tag/2026.09.1",
        "asset": "",
        "notes_body": "",
        # The body never said. That is unknown, not Stable.
        "channel": "unknown",
        "digest": "",
    }


def _release_response(body):
    class _Resp:
        status_code = 200

        def json(self):
            return body

    return _Resp()


def test_the_feed_names_a_beta_cut_and_keeps_its_digest_when_it_is_stable(monkeypatch):
    """Promotion clears the pre-release mark. The feed reads the same tarball digest.

    Sabotage: drop `digest` from `_parse_release` and this, which calls `fetch_latest`, fails.
    """
    digest = "sha256:4c6dae91fe4fe54af6ba19ab144497a953b987a7dd2e305803bc9e2e7d52d9f8"
    asset = ("https://github.com/asc-me/graphban/releases/download/"
             "2026.12.49/graphban-2026.12.49.tar.gz")
    beta = {
        "tag_name": "2026.12.49",
        "html_url": "https://github.com/asc-me/graphban/releases/tag/2026.12.49",
        "draft": False,
        "prerelease": True,
        "assets": [{"name": "graphban-2026.12.49.tar.gz", "digest": digest,
                    "browser_download_url": asset}],
    }
    monkeypatch.setattr(svc.httpx, "get", lambda *a, **k: _release_response(beta))
    got_beta = svc.fetch_latest()
    svc.reset_github_state()
    stable = {**beta, "prerelease": False}
    monkeypatch.setattr(svc.httpx, "get", lambda *a, **k: _release_response(stable))
    got_stable = svc.fetch_latest()
    assert got_beta["channel"] == svc.CHANNEL_BETA
    assert got_stable["channel"] == svc.CHANNEL_STABLE
    assert got_beta["digest"] == digest == got_stable["digest"]
    assert got_beta["asset"] == got_stable["asset"] == asset


def test_a_release_that_does_not_say_is_unknown_not_stable(monkeypatch):
    body = {
        "tag_name": "2026.12.49",
        "html_url": "https://example/2026.12.49",
        "draft": False,
        "assets": [{"name": "graphban-2026.12.49.tar.gz",
                    "browser_download_url": "https://example/tarball"}],
    }
    monkeypatch.setattr(svc.httpx, "get", lambda *a, **k: _release_response(body))
    got = svc.fetch_latest()
    assert got["channel"] == svc.CHANNEL_UNKNOWN
    assert got["digest"] == ""


def test_a_draft_is_not_a_channel(monkeypatch):
    body = {
        "tag_name": "2026.12.49",
        "html_url": "https://example/2026.12.49",
        "draft": True,
        "prerelease": False,
    }
    monkeypatch.setattr(svc.httpx, "get", lambda *a, **k: _release_response(body))
    assert svc.fetch_latest()["channel"] == svc.CHANNEL_UNKNOWN


def test_fetch_latest_names_the_packed_tarball(monkeypatch):
    class _Resp:
        status_code = 200
        def json(self):
            return {
                "tag_name": "2026.09.3",
                "html_url": "https://github.com/asc-me/graphban/releases/tag/2026.09.3",
                "assets": [{
                    "name": "graphban-2026.09.3.tar.gz",
                    "browser_download_url": "https://example/graphban-2026.09.3.tar.gz",
                }],
            }
    monkeypatch.setattr(svc.httpx, "get", lambda *a, **k: _Resp())
    got = svc.fetch_latest()
    assert got["asset"] == "https://example/graphban-2026.09.3.tar.gz"


def test_fetch_latest_none_on_timeout(monkeypatch):
    def boom(*a, **k):
        raise svc.httpx.TimeoutException("nope")
    monkeypatch.setattr(svc.httpx, "get", boom)
    assert svc.fetch_latest() is None


def test_rest_call_returns_available_not_a_green_check(client, auth, monkeypatch):
    """Sabotage the CALL: the page consumes this JSON. A handler that always says
    current would make Settings look up to date while a newer cut exists."""
    monkeypatch.setattr(
        svc, "fetch_latest",
        lambda: {"tag": "2026.10.1", "url": "https://example/2026.10.1"},
    )
    # The running tag's notes and contract are fetched too; neither may reach GitHub (GRPH-2387).
    monkeypatch.setattr(svc, "fetch_tag", lambda tag: None)
    monkeypatch.setattr(svc, "fetch_contract_api", lambda tag: None)
    monkeypatch.setattr(
        svc, "running",
        lambda: {"version": "2026.09.1", "git_sha": "d596e57"},
    )
    # Also pin the default lookup inside check() so a bind-time default cannot
    # quietly keep hitting GitHub (the CALL this test exists to catch).
    r = client.get("/api/platform/update-check", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "available"
    assert body["apply"] is False
    assert "Apply" not in r.text


def test_rest_call_unknown_when_feed_is_down(client, auth, monkeypatch):
    monkeypatch.setattr(svc, "fetch_latest", lambda: None)
    monkeypatch.setattr(
        svc, "running",
        lambda: {"version": "2026.09.1", "git_sha": "d596e57"},
    )
    body = client.get("/api/platform/update-check", headers=auth).json()
    assert body["state"] == "unknown"
    assert body["latest"] is None


def test_rest_requires_jwt(client):
    assert client.get("/api/platform/update-check").status_code in (401, 403)


def test_apply_true_only_when_the_helper_socket_exists():
    got = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=False,
        helper=True,
    )
    assert got["state"] == "available"
    assert got["apply"] is True


def test_hosted_never_sets_apply_even_with_a_helper():
    got = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=True,
        helper=True,
    )
    assert got["apply"] is False
    assert got["hosted"] is True


def test_helper_present_is_a_socket_not_a_file(tmp_path):
    missing = tmp_path / "nope"
    assert svc.helper_present(str(missing)) is False
    regular = tmp_path / "file"
    regular.write_text("x", encoding="utf-8")
    assert svc.helper_present(str(regular)) is False


def test_apply_starts_the_advertised_tag_only():
    payload = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=False,
        helper=True,
    )
    seen: list[dict] = []

    def send(msg, path=None, **kw):
        seen.append(msg)
        return {"ok": True, "started": True, "tag": msg["tag"]}

    got = svc.apply("2026.10.1", check_fn=lambda **k: payload, send=send)
    assert got["ok"] is True
    assert got["status"] == 202
    assert seen == [{"op": "apply", "tag": "2026.10.1"}]

    wrong = svc.apply("main", check_fn=lambda **k: payload, send=send)
    assert wrong["ok"] is False
    assert wrong["status"] == 409
    assert len(seen) == 1  # did not call the helper


def test_apply_hosted_is_403_and_does_not_talk():
    payload = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=True,
        helper=True,
    )

    def send(msg, **kw):
        raise AssertionError("hosted must not talk to the helper")

    got = svc.apply("2026.10.1", check_fn=lambda **k: payload, send=send)
    assert got["status"] == 403


def test_apply_empty_via_is_not_compose():
    """THE CALL. apply True + empty via must not start deploy.sh."""
    payload = {
        "state": "available",
        "running": {"version": "2026.09.1", "git_sha": "d596e57"},
        "latest": {"tag": "2026.10.1", "url": "https://example/x", "asset": ""},
        "apply": True,
        "via": "",
        "hosted": False,
        "note": "",
    }

    def send(msg, **kw):
        raise AssertionError("empty via must not talk to the compose helper")

    def native_start(tag, asset, **kw):
        raise AssertionError("empty via must not start native upgrade")

    got = svc.apply(
        "2026.10.1", check_fn=lambda **k: payload, send=send, native_start=native_start)
    assert got["ok"] is False
    assert got["status"] == 503
    assert "not compose" in got["error"]


def test_rest_apply_empty_via_is_not_compose(client, auth, monkeypatch):
    """Sabotage the CALL: apply() defaulting empty via to compose would 202."""
    monkeypatch.setattr(
        svc, "check",
        lambda **k: {
            "state": "available",
            "running": {"version": "2026.09.1", "git_sha": "d596e57"},
            "latest": {"tag": "2026.10.1", "url": "https://example/x", "asset": ""},
            "apply": True,
            "via": "",
            "hosted": False,
            "note": "",
        },
    )

    def talk(msg, **kw):
        raise AssertionError("empty via must not talk to the compose helper")

    monkeypatch.setattr(svc, "talk", talk)
    r = client.post(
        "/api/platform/update-apply",
        headers=auth,
        json={"tag": "2026.10.1"},
    )
    assert r.status_code == 503, r.text
    assert "not compose" in r.json()["detail"]


def test_rest_apply_call_posts_the_tag(client, auth, monkeypatch):
    """Sabotage the CALL: deleting the router branch would 404 while unit tests pass."""
    monkeypatch.setattr(
        svc, "fetch_latest",
        lambda: {"tag": "2026.10.1", "url": "https://example/x"},
    )
    monkeypatch.setattr(
        svc, "running",
        lambda: {"version": "2026.09.1", "git_sha": "d596e57"},
    )
    monkeypatch.setattr(svc, "helper_present", lambda path=None: True)
    monkeypatch.setattr(
        svc, "talk",
        lambda msg, path=None, **kw: {"ok": True, "started": True, "tag": msg["tag"]},
    )
    r = client.post(
        "/api/platform/update-apply",
        headers=auth,
        json={"tag": "2026.10.1"},
    )
    assert r.status_code == 202, r.text
    assert r.json()["started"] is True
    assert r.json()["tag"] == "2026.10.1"


def test_rest_apply_without_helper_is_503(client, auth, monkeypatch):
    monkeypatch.setattr(
        svc, "fetch_latest",
        lambda: {"tag": "2026.10.1", "url": "https://example/x"},
    )
    monkeypatch.setattr(
        svc, "running",
        lambda: {"version": "2026.09.1", "git_sha": "d596e57"},
    )
    monkeypatch.setattr(svc, "helper_present", lambda path=None: False)
    monkeypatch.setattr(svc, "native_present", lambda root=None: False)
    r = client.post(
        "/api/platform/update-apply",
        headers=auth,
        json={"tag": "2026.10.1"},
    )
    assert r.status_code == 503


def test_rest_apply_requires_jwt(client):
    assert client.post("/api/platform/update-apply", json={"tag": "x"}).status_code in (401, 403)


def test_native_sets_apply_without_a_helper():
    got = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x",
                       "asset": "https://example/graphban-2026.10.1.tar.gz"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=False,
        helper=False,
        native=True,
    )
    assert got["apply"] is True
    assert got["via"] == "native"


def test_compose_helper_wins_over_native():
    got = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=False,
        helper=True,
        native=True,
    )
    assert got["via"] == "compose"


def test_hosted_never_sets_apply_even_when_native():
    got = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=True,
        helper=False,
        native=True,
    )
    assert got["apply"] is False
    assert got["via"] == ""


def test_native_apply_starts_upgrade_not_the_compose_helper(tmp_path):
    """THE CALL. Native Install must popen graphban_host.py upgrade with the
    unpacked tree. A path that talks to the compose socket, or that unpacks
    GitHub's source zip, is the wrong topology wearing a 202.
    """
    root = tmp_path / "opt"
    (root / "current" / "scripts").mkdir(parents=True)
    (root / "current" / "backend").mkdir()
    (root / "current" / "scripts" / "graphban_host.py").write_text("# host\n", encoding="utf-8")
    packed = tmp_path / "graphban-2026.10.1"
    packed.mkdir()
    (packed / "GIT_SHA").write_text("deadbee\n", encoding="utf-8")
    (packed / "backend").mkdir()
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(packed, arcname="graphban-2026.10.1")
    blob = buf.getvalue()
    seen: list[list[str]] = []

    def popen(cmd, **kw):
        seen.append(list(cmd))
        return None

    payload = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x",
                       "asset": "https://example/graphban-2026.10.1.tar.gz"},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=False, helper=False, native=True,
    )

    def starter(tag, asset):
        return svc.start_native(
            tag, asset, root=str(root), download=lambda url: blob, popen=popen)

    got = svc.apply("2026.10.1", check_fn=lambda **k: payload, native_start=starter)
    assert got["ok"] is True
    assert got["via"] == "native"
    assert got["sha"] == "deadbee"
    assert seen, "upgrade was not started"
    cmd = seen[0]
    assert "upgrade" in cmd
    assert "--root" in cmd and str(root) in cmd
    assert "--release" in cmd
    assert "--sha" in cmd and "deadbee" in cmd
    assert "docker.sock" not in " ".join(cmd)


def test_native_apply_without_a_tarball_is_not_the_source_zip():
    payload = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x", "asset": ""},
        run={"version": "2026.09.1", "git_sha": "d596e57"},
        hosted=False, helper=False, native=True,
    )
    got = svc.apply("2026.10.1", check_fn=lambda **k: payload,
                    native_start=lambda tag, asset: svc.start_native(tag, asset))
    assert got["ok"] is False
    assert got["status"] == 502
    assert "tarball" in got["error"]


def test_rest_native_apply_call(client, auth, monkeypatch):
    monkeypatch.setattr(
        svc, "fetch_latest",
        lambda: {"tag": "2026.10.1", "url": "https://example/x",
                 "asset": "https://example/graphban-2026.10.1.tar.gz"},
    )
    monkeypatch.setattr(svc, "running", lambda: {"version": "2026.09.1", "git_sha": "d596e57"})
    monkeypatch.setattr(svc, "helper_present", lambda path=None: False)
    monkeypatch.setattr(svc, "native_present", lambda root=None: True)
    monkeypatch.setattr(
        svc, "start_native",
        lambda tag, asset, **kw: {"ok": True, "started": True, "tag": tag, "sha": "deadbee"},
    )
    r = client.post("/api/platform/update-apply", headers=auth, json={"tag": "2026.10.1"})
    assert r.status_code == 202, r.text
    assert r.json()["via"] == "native"
    assert r.json()["sha"] == "deadbee"


def test_empty_release_body_is_not_a_failed_fetch():
    got = svc.check(
        fetch=lambda: {"tag": "2026.09.1", "url": "https://example", "notes_body": ""},
        run={"version": "2026.09.1", "git_sha": "abc"},
        hosted=False,
    )
    assert got["state"] == "current"
    assert got["notes"]["running"] == {
        "tag": "2026.09.1", "state": "empty", "body": "",
    }
    assert got["notes"]["latest"] is None


def test_failed_notes_fetch_is_unknown_not_empty():
    got = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example",
                       "notes_body": "## New\n"},
        fetch_running=lambda tag: None,
        run={"version": "2026.09.1", "git_sha": "abc"},
        hosted=False,
    )
    assert got["state"] == "available"
    assert got["notes"]["running"]["state"] == "unknown"
    assert got["notes"]["running"]["body"] == ""
    assert got["notes"]["latest"]["state"] == "present"
    assert "## New" in got["notes"]["latest"]["body"]


def test_current_does_not_duplicate_latest_notes():
    body = "CalVer cut of Graphban.\n"
    got = svc.check(
        fetch=lambda: {"tag": "2026.09.1", "url": "https://example", "notes_body": body},
        run={"version": "2026.09.1", "git_sha": "abc"},
        hosted=False,
    )
    assert got["notes"]["running"]["state"] == "present"
    assert got["notes"]["running"]["body"] == body
    assert got["notes"]["latest"] is None


def test_THE_CALL_rest_notes_unknown_is_not_empty(client, auth, monkeypatch):
    """A handler that omits notes, or maps a failed tag fetch to empty, makes
    the page say nobody wrote notes when nobody looked."""
    monkeypatch.setattr(
        svc, "fetch_latest",
        lambda: {"tag": "2026.10.1", "url": "https://example/x", "notes_body": "latest notes"},
    )
    monkeypatch.setattr(svc, "fetch_tag", lambda tag: None)
    monkeypatch.setattr(svc, "fetch_contract_api", lambda tag: None)  # no GitHub (GRPH-2387)
    monkeypatch.setattr(
        svc, "running",
        lambda: {"version": "2026.09.1", "git_sha": "d596e57"},
    )
    body = client.get("/api/platform/update-check", headers=auth).json()
    assert body["state"] == "available"
    assert "notes" in body
    assert body["notes"]["running"]["state"] == "unknown"
    assert body["notes"]["latest"]["state"] == "present"
    assert body["notes"]["latest"]["body"] == "latest notes"


def test_fetch_latest_keeps_the_github_body(monkeypatch):
    class _Resp:
        status_code = 200
        def json(self):
            return {
                "tag_name": "2026.09.4",
                "html_url": "https://github.com/asc-me/graphban/releases/tag/2026.09.4",
                "body": "Fourth CalVer cut.\n",
                "assets": [],
            }
    monkeypatch.setattr(svc.httpx, "get", lambda *a, **k: _Resp())
    got = svc.fetch_latest()
    assert got["notes_body"] == "Fourth CalVer cut.\n"


# --- GRPH-1293: total deadline, concurrent notes, per-call feed reason, cache ---------

import socket as _socket  # noqa: E402
import threading as _threading  # noqa: E402
import time as _time  # noqa: E402


class _Status:
    def __init__(self, code):
        self.status_code = code

    def json(self):
        return {}


def test_stalled_feed_returns_unknown_within_the_deadline(monkeypatch):
    """A feed that never answers must not hang the check: unknown, with a reason."""
    monkeypatch.setattr(svc, "CHECK_DEADLINE", 0.3)
    release = _threading.Event()
    left = _threading.Event()

    def stalled():
        # Longer than the hang guard below, so the ordering assertion cannot
        # pass or fail by timing (GRPH-3315).
        try:
            release.wait(30)
            return {"tag": "2026.11.1", "url": "https://example"}
        finally:
            left.set()

    t0 = _time.monotonic()
    got = svc.check(fetch=stalled, run={"version": "2026.10.27", "git_sha": "x"}, hosted=False)
    took = _time.monotonic() - t0
    returned_with_fetch_blocked = not left.is_set()
    release.set()
    assert left.wait(10), "the abandoned fetch thread did not leave the stub"
    # The deadline won while the fetch was still stalled: the stub had not returned.
    assert returned_with_fetch_blocked
    # Hang guard only, well clear of a loaded runner's scheduling delay.
    assert took < 10.0, took
    assert got["state"] == "unknown"
    assert got["latest"] is None
    assert "did not answer within" in got["feed_error"]


def test_stalled_name_lookup_is_bounded_by_the_deadline(monkeypatch):
    """httpx's timeout does not cover getaddrinfo. Stall it and the real fetch_latest
    path must still come back as unknown inside CHECK_DEADLINE.

    `_run_concurrently` abandons that fetch at the deadline. The thread has to
    leave this stub before the test returns: monkeypatch then puts the guarded
    resolver back, and a getaddrinfo for api.github.com that lands later is
    charged to whichever test runs next on the worker (GRPH-2571)."""
    monkeypatch.setattr(svc, "CHECK_DEADLINE", 0.3)
    release = _threading.Event()
    entered = _threading.Event()
    left = _threading.Event()

    def slow_dns(host, *a, **k):
        # Stall, then fail as an absent resolver would — never a real lookup (GRPH-2387).
        # The wait is longer than the hang guard below, so the ordering assertion
        # cannot pass or fail by timing (GRPH-3315).
        entered.set()
        try:
            release.wait(30)
            raise _socket.gaierror(_socket.EAI_NONAME, f"{host}: stalled lookup (test)")
        finally:
            left.set()

    monkeypatch.setattr(_socket, "getaddrinfo", slow_dns)
    monkeypatch.setattr(svc, "fetch_tag", lambda tag: None)
    # Thread objects, not idents: an ident is handed to the next thread as soon as
    # its owner exits, and the fetch left by the test before this one exits about now.
    before = set(_threading.enumerate())
    t0 = _time.monotonic()
    got = svc.check(run={"version": "2026.10.27", "git_sha": "x"}, hosted=False)
    took = _time.monotonic() - t0
    spawned = [t for t in _threading.enumerate() if t not in before]
    # The deadline won while the lookup was still stalled: the stub has not returned.
    returned_with_lookup_blocked = not left.is_set()
    release.set()
    # Join is the wait for the thread to finish the stub, not a budget. It has to
    # happen before this function returns, while `slow_dns` is still installed.
    for t in spawned:
        t.join(10)
    still = [t.name for t in spawned if t.is_alive()]
    assert returned_with_lookup_blocked
    # Hang guard only, well clear of a loaded runner's scheduling delay.
    assert took < 10.0, took
    assert got["state"] == "unknown"
    assert "did not answer within" in got["feed_error"]
    assert spawned, "the stalled fetch thread was not visible to join"
    assert not still, still
    assert entered.is_set()
    assert left.is_set()


def test_slow_running_notes_do_not_hold_up_state(monkeypatch):
    """Latest answers at once; the running-tag notes fetch stalls. State is decided,
    the notes degrade to unknown, and the call does not wait for the notes forever."""
    monkeypatch.setattr(svc, "CHECK_DEADLINE", 0.3)
    release = _threading.Event()
    finished = _threading.Event()

    def slow_notes(tag):
        release.wait(30)
        finished.set()
        return {"tag": tag, "url": "", "asset": "", "notes_body": "late"}

    got = svc.check(
        fetch=lambda: {"tag": "2026.11.1", "url": "https://example", "notes_body": "new"},
        fetch_running=slow_notes,
        run={"version": "2026.10.27", "git_sha": "x"},
        hosted=False,
    )
    # No wall-clock budget: `check` returned while the notes fetch was still
    # blocked on `release`, so it did not wait for it.
    returned_with_fetch_blocked = not finished.is_set()
    release.set()
    assert returned_with_fetch_blocked
    assert got["state"] == "available"
    assert got["notes"]["running"]["state"] == "unknown"
    assert got["notes"]["latest"]["state"] == "present"
    assert got["feed_error"] == ""


def test_latest_and_running_fetches_run_concurrently(monkeypatch):
    """The two fetches overlap: each one, once started, sees the other start
    before it returns. A serial `check` never lets the first see the second, so
    it fails every time; a slow host only delays both, it never fails this."""
    started = {"latest": _threading.Event(), "running": _threading.Event()}
    saw_other = {}

    def meet(me, other):
        started[me].set()
        # Bounded well inside CHECK_DEADLINE so a serial run still returns.
        saw_other[me] = started[other].wait(2.0)

    def latest():
        meet("latest", "running")
        return {"tag": "2026.11.1", "url": "u"}

    def notes(tag):
        meet("running", "latest")
        return {"tag": tag, "url": "", "asset": "", "notes_body": "old"}

    got = svc.check(fetch=latest, fetch_running=notes,
                    run={"version": "2026.10.27", "git_sha": "x"}, hosted=False)
    assert saw_other == {"latest": True, "running": True}, saw_other
    assert got["notes"]["running"]["state"] == "present"


@pytest.mark.parametrize("code", [403, 429])
def test_rate_limited_feed_names_the_status(monkeypatch, code):
    monkeypatch.setattr(svc.httpx, "get", lambda *a, **k: _Status(code))
    got = svc.check(run={"version": "2026.10.27", "git_sha": "x"}, hosted=False)
    assert got["state"] == "unknown"
    assert str(code) in got["feed_error"]
    assert "rate limited" in got["feed_error"]


def test_running_tag_404_does_not_become_the_latest_reason(monkeypatch):
    """The notes fetch 404s; latest fails with a timeout. The reason shown is the
    latest's, not the notes'."""
    def fake_get(url, *a, **k):
        if "/tags/" in url:
            _time.sleep(0.1)  # notes fail last, so a shared slot would end on 404
            return _Status(404)
        raise svc.httpx.ConnectTimeout("slow")

    monkeypatch.setattr(svc.httpx, "get", fake_get)
    monkeypatch.setattr(svc, "fetch_tag", _real_fetch_tag)  # undo the offline fixture
    got = svc.check(run={"version": "2026.10.27", "git_sha": "x"}, hosted=False)
    assert got["state"] == "unknown"
    assert "ConnectTimeout" in got["feed_error"]
    assert "404" not in got["feed_error"]


def test_feed_reason_is_per_call_not_shared(monkeypatch):
    """An abandoned fetch thread from an earlier call that finishes late must not
    rewrite a later call's reason."""
    release = _threading.Event()
    calls = {"n": 0}

    def fake_get(url, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            release.wait(5)  # first call: stalls, abandoned, then answers 500
            return _Status(500)
        return _Status(403)

    monkeypatch.setattr(svc.httpx, "get", fake_get)
    run = {"version": "0.1.0", "git_sha": "x"}  # placeholder: no running-tag fetch
    # Only the first call runs under the short deadline, so it is the one that times
    # out. The second call keeps the production deadline: its 403 must not depend on
    # answering within a sub-second window on a busy host (GRPH-3356).
    before = set(_threading.enumerate())
    with monkeypatch.context() as m:
        m.setattr(svc, "CHECK_DEADLINE", 0.2)
        first = svc.check(run=run, hosted=False)
    assert "did not answer" in first["feed_error"]
    spawned = [t for t in _threading.enumerate() if t not in before]
    release.set()
    # Join the abandoned thread rather than sleeping a fixed interval: its 500 has to
    # be recorded before the second call, or a shared reason would slip past unchecked.
    for t in spawned:
        t.join(10)
    assert spawned, "the abandoned fetch thread was not visible to join"
    assert not [t.name for t in spawned if t.is_alive()]
    second = svc.check(run=run, hosted=False)
    assert "403" in second["feed_error"]
    assert "500" not in second["feed_error"]


def test_check_cached_hits_and_refresh_bypasses(monkeypatch):
    n = {"calls": 0}

    def fake_check(**_):
        n["calls"] += 1
        return {"state": "current", "n": n["calls"]}

    monkeypatch.setattr(svc, "check", fake_check)
    assert svc.check_cached()["n"] == 1
    assert svc.check_cached()["n"] == 1  # cached
    assert svc.check_cached(refresh=True)["n"] == 2  # button bypasses
    assert svc.check_cached()["n"] == 2  # refresh result is the new cache


def test_check_cached_expires(monkeypatch):
    monkeypatch.setattr(svc, "CACHE_TTL", 0.05)
    n = {"calls": 0}

    def fake_check(**_):
        n["calls"] += 1
        return {"state": "available", "n": n["calls"]}

    monkeypatch.setattr(svc, "check", fake_check)
    svc.check_cached()
    _time.sleep(0.08)
    assert svc.check_cached()["n"] == 2


def test_unknown_is_not_cached(monkeypatch):
    n = {"calls": 0}

    def fake_check(**_):
        n["calls"] += 1
        return {"state": "unknown", "n": n["calls"]}

    monkeypatch.setattr(svc, "check", fake_check)
    assert svc.check_cached()["n"] == 1
    assert svc.check_cached()["n"] == 2


def test_rest_update_check_caches_and_refresh_param_bypasses(client, auth, monkeypatch):
    n = {"calls": 0}

    def latest():
        n["calls"] += 1
        return {"tag": "2026.11.1", "url": "https://example"}

    monkeypatch.setattr(svc, "fetch_latest", latest)
    monkeypatch.setattr(svc, "running", lambda: {"version": "2026.11.1", "git_sha": "x"})
    assert client.get("/api/platform/update-check", headers=auth).json()["state"] == "current"
    client.get("/api/platform/update-check", headers=auth)
    assert n["calls"] == 1
    client.get("/api/platform/update-check?refresh=true", headers=auth)
    assert n["calls"] == 2



# ---- native upgrade.log steps (GRPH-1302) ----------------------------------------------------

_NATIVE_HEAD = "=== apply 2026.11.1 2026-11-03T02:00:00+0000 1793680000\n"


def test_native_log_lists_the_stages_it_printed_with_labels():
    text = (_NATIVE_HEAD + "==> stopping the service\n==> swapping in the release\n"
            "==> starting the service\n")
    got = svc.parse_progress(text, "native")
    assert got["state"] == "running"
    assert [(s["key"], s["label"], s["status"]) for s in got["steps"]] == [
        ("stop", "Stopping the service", "done"),
        ("swap", "Swapping in the release", "done"),
        ("start", "Starting the service", "active"),
    ]  # no deps (never printed), no pending verify/live invented


def test_native_log_full_run_succeeds_in_script_order():
    text = (_NATIVE_HEAD + "==> stopping the service\n==> swapping in the release\n"
            "==> installing Python dependencies\n==> starting the service\n"
            "==> verifying release identity\n    api      beef\n==> beef is live\n")
    got = svc.parse_progress(text, "native")
    assert got["state"] == "succeeded"
    assert [s["label"] for s in got["steps"]] == [
        "Stopping the service", "Swapping in the release", "Installing Python dependencies",
        "Starting the service", "Verifying release identity", "Release is live"]
    assert all(s["status"] == "done" for s in got["steps"])


def test_native_log_failure_marks_the_last_printed_stage():
    text = (_NATIVE_HEAD + "==> stopping the service\n==> swapping in the release\n"
            "==> starting the service\n==> verifying release identity\n"
            "upgrade failed: api serves 'cafe', expected 'beef'\n")
    got = svc.parse_progress(text, "native")
    assert got["state"] == "failed"
    assert [s["status"] for s in got["steps"]] == ["done", "done", "done", "failed"]
    assert got["steps"][-1]["key"] == "verify"


def test_compose_log_does_not_take_native_stage_lines():
    text = "=== apply T x 1\n==> stopping the service\n"
    got = svc.parse_progress(text, "compose")
    assert "stop" not in [s["key"] for s in got["steps"]]


# --- GitHub REST budget (GRPH-1663) -----------------------------------------------------

_LATEST_BODY = {
    "tag_name": "2026.11.28",
    "html_url": "https://github.com/asc-me/graphban/releases/tag/2026.11.28",
    "body": "notes",
    "assets": [{"name": "graphban-2026.11.28.tar.gz",
                "browser_download_url": "https://github.com/asc-me/graphban/releases/"
                                        "download/2026.11.28/graphban-2026.11.28.tar.gz"}],
}


class _GH:
    """A recording stand-in for httpx.get: answers per URL, keeps every call."""

    def __init__(self, answer):
        self.calls = []
        self.answer = answer

    def __call__(self, url, *a, headers=None, **k):
        self.calls.append((url, dict(headers or {})))
        code, hdrs, body = self.answer(url, headers or {})
        return svc.httpx.Response(code, headers=hdrs, json=body,
                                  request=svc.httpx.Request("GET", url))

    def api_calls(self):
        return [c for c in self.calls if c[0].startswith("https://api.github.com/")]


def test_token_goes_to_the_api_and_not_to_the_asset_download(monkeypatch):
    monkeypatch.setattr(svc.settings, "github_token", "ghp_secret")
    gh = _GH(lambda url, h: (200, {}, _LATEST_BODY))
    monkeypatch.setattr(svc.httpx, "get", gh)
    rel = svc.fetch_latest()
    blob_gh = _GH(lambda url, h: (200, {}, {}))
    monkeypatch.setattr(svc.httpx, "get", blob_gh)
    svc._download_asset(rel["asset"])
    assert gh.calls[0][1]["Authorization"] == "Bearer ghp_secret"
    assert blob_gh.calls[0][0].startswith("https://github.com/")
    assert "Authorization" not in blob_gh.calls[0][1]


def test_no_token_sends_no_authorization(monkeypatch):
    monkeypatch.setattr(svc.settings, "github_token", "")
    gh = _GH(lambda url, h: (200, {}, _LATEST_BODY))
    monkeypatch.setattr(svc.httpx, "get", gh)
    assert svc.fetch_latest()["tag"] == "2026.11.28"
    assert "Authorization" not in gh.calls[0][1]


def test_a_304_with_the_stored_etag_returns_the_cached_release(monkeypatch):
    def answer(url, h):
        if h.get("If-None-Match") == '"abc"':
            return 304, {"ETag": '"abc"'}, None
        return 200, {"ETag": '"abc"'}, _LATEST_BODY
    gh = _GH(answer)
    monkeypatch.setattr(svc.httpx, "get", gh)
    first = svc.fetch_latest()
    second = svc.fetch_latest()
    assert "If-None-Match" not in gh.calls[0][1]
    assert gh.calls[1][1]["If-None-Match"] == '"abc"'
    assert second == first and second["tag"] == "2026.11.28"


def test_a_spent_budget_makes_no_further_call_before_the_reset(monkeypatch):
    reset = int(_time.time()) + 1800
    gh = _GH(lambda url, h: (403, {"X-RateLimit-Remaining": "0",
                                   "X-RateLimit-Reset": str(reset)}, {}))
    monkeypatch.setattr(svc.httpx, "get", gh)
    run = {"version": "2026.11.27", "git_sha": "x"}
    first = svc.check_cached()
    n = len(gh.calls)
    assert n >= 1
    again = svc.check_cached(refresh=True)  # the Check button does not bypass it
    assert len(gh.calls) == n
    hhmm = _time.strftime("%H:%M", _time.localtime(reset))
    for got in (first, again):
        assert got["state"] == "unknown"
        assert got["feed_error"] == f"GitHub rate limit: retry after {hhmm} (box clock)"
    assert svc.check(run=run, hosted=False)["state"] == "unknown"
    assert len(gh.calls) == n


def test_the_backoff_ends_at_the_reset(monkeypatch):
    gh = _GH(lambda url, h: (403, {"X-RateLimit-Remaining": "0",
                                   "X-RateLimit-Reset": str(int(_time.time()) + 60)}, {}))
    monkeypatch.setattr(svc.httpx, "get", gh)
    assert svc.fetch_latest() is None
    svc._backoff["until"] = _time.time() - 1  # the reset has passed
    gh.answer = lambda url, h: (200, {}, _LATEST_BODY)
    assert svc.fetch_latest()["tag"] == "2026.11.28"


def test_a_403_with_budget_left_does_not_back_off(monkeypatch):
    gh = _GH(lambda url, h: (403, {"X-RateLimit-Remaining": "12"}, {}))
    monkeypatch.setattr(svc.httpx, "get", gh)
    assert svc.fetch_latest() is None
    assert svc.fetch_latest() is None
    assert len(gh.calls) == 2


def test_apply_after_a_successful_check_makes_no_api_call(monkeypatch):
    monkeypatch.setattr(svc, "fetch_tag", _real_fetch_tag)
    monkeypatch.setattr(svc, "running", lambda: {"version": "2026.11.27", "git_sha": "x"})
    monkeypatch.setattr(svc, "helper_present", lambda path=None: False)
    monkeypatch.setattr(svc, "native_present", lambda root=None: True)
    monkeypatch.setattr(svc.settings, "hosted_mode", False)

    def answer(url, h):
        if url == svc.FEED_URL:
            return 200, {}, _LATEST_BODY
        return 200, {}, {"tag_name": "2026.11.27", "body": "old"}
    gh = _GH(answer)
    monkeypatch.setattr(svc.httpx, "get", gh)
    assert svc.check_cached(refresh=True)["state"] == "available"
    before = len(gh.api_calls())
    started = []
    got = svc.apply("2026.11.28",
                    native_start=lambda tag, asset: started.append((tag, asset)) or
                    {"ok": True, "sha": "s"})
    assert got["ok"] is True and got["status"] == 202
    assert started == [("2026.11.28", _LATEST_BODY["assets"][0]["browser_download_url"])]
    assert len(gh.api_calls()) == before


# ── GRPH-1673: the advertised-tag cache is per worker process ────────────────────────────

def _native_box(monkeypatch, running="2026.11.27"):
    monkeypatch.setattr(svc, "fetch_tag", _real_fetch_tag)
    monkeypatch.setattr(svc, "running", lambda: {"version": running, "git_sha": "x"})
    monkeypatch.setattr(svc, "helper_present", lambda path=None: False)
    monkeypatch.setattr(svc, "native_present", lambda root=None: True)
    monkeypatch.setattr(svc.settings, "hosted_mode", False)


def _this_worker_last_saw(tag):
    """Seed THIS process's cache as if its feed last advertised `tag` — what a worker that
    ran an earlier Check holds while another worker's Check has seen a newer cut."""
    body = {**_LATEST_BODY, "tag_name": tag, "assets": []}
    with svc._lock:
        svc._by_tag[tag] = svc._parse_release(body)
        svc._advertised["tag"] = tag


def test_install_on_a_worker_holding_an_older_cut_asks_the_feed(monkeypatch):
    """Seen on ubuntu-srv: Check on one worker saw 2026.11.31, Install landed on a worker
    whose cache still said 2026.11.30 — the running version — and refused with "no
    advertised cut". Sabotage: drop the `rel.get("tag") != want` arm in _check_for_apply
    and this returns 409 again."""
    _native_box(monkeypatch, running="2026.11.27")
    _this_worker_last_saw("2026.11.27")
    gh = _GH(lambda url, h: (200, {}, _LATEST_BODY) if url == svc.FEED_URL
             else (200, {}, {"tag_name": "2026.11.27", "body": "old"}))
    monkeypatch.setattr(svc.httpx, "get", gh)
    started = []
    got = svc.apply("2026.11.28",
                    native_start=lambda tag, asset: started.append(tag) or {"ok": True, "sha": "s"})
    assert got["ok"] is True and got["status"] == 202, got
    assert started == ["2026.11.28"]
    assert svc.FEED_URL in [c[0] for c in gh.calls]


def test_a_tag_the_fresh_feed_does_not_advertise_is_still_refused(monkeypatch):
    _native_box(monkeypatch)
    _this_worker_last_saw("2026.11.27")
    monkeypatch.setattr(svc.httpx, "get", _GH(lambda url, h: (200, {}, _LATEST_BODY)))
    started = []
    got = svc.apply("2026.12.01",
                    native_start=lambda tag, asset: started.append(tag) or {"ok": True})
    assert got["ok"] is False and got["status"] == 409
    assert got["error"] == "tag is not the advertised cut"
    assert started == []


def test_a_cached_record_for_the_requested_tag_makes_no_call(monkeypatch):
    _native_box(monkeypatch)
    with svc._lock:
        svc._by_tag["2026.11.28"] = svc._parse_release(_LATEST_BODY)
        svc._advertised["tag"] = "2026.11.28"
    gh = _GH(lambda url, h: (200, {}, {"tag_name": "2026.11.27", "body": "old"}))
    monkeypatch.setattr(svc.httpx, "get", gh)
    got = svc.apply("2026.11.28", native_start=lambda tag, asset: {"ok": True, "sha": "s"})
    assert got["ok"] is True
    assert svc.FEED_URL not in [c[0] for c in gh.calls]


def test_a_feed_that_cannot_be_asked_is_not_nothing_to_install(monkeypatch):
    """Inside a rate-limit backoff the feed is not asked; the refusal must say so rather
    than claim there is no cut (503, retryable), and never start an install."""
    _native_box(monkeypatch)
    with svc._lock:
        svc._backoff["until"] = __import__("time").time() + 600
    monkeypatch.setattr(svc.httpx, "get", _GH(lambda url, h: (200, {}, _LATEST_BODY)))
    got = svc.apply("2026.11.28", native_start=lambda tag, asset: {"ok": True})
    assert got["ok"] is False and got["status"] == 503
    assert "could not confirm" in got["error"]


# --- GRPH-2624: the box's Stable / Beta choice -----------------------------------------

def _cut(tag, channel="stable"):
    return {"tag": tag, "url": f"https://example/{tag}", "channel": channel,
            "notes_body": "", "asset": ""}


def test_unset_channel_is_stable_and_offers_the_same_cut():
    feed = _cut("2026.10.1")
    run = {"version": "2026.09.1", "git_sha": "d596e57"}
    today = svc.check(fetch=lambda: feed, run=run, hosted=False)
    unset = svc.check(fetch=lambda: feed, run=run, hosted=False, channel=None)
    assert unset["channel"] == "stable"
    assert unset["state"] == "available"
    assert unset["latest"]["tag"] == today["latest"]["tag"] == "2026.10.1"
    assert unset["hold"] == ""


def test_beta_offers_the_newer_prerelease():
    stable = _cut("2026.12.49", "stable")
    beta = _cut("2026.12.50", "beta")
    got = svc.check(
        fetch=lambda: stable,
        fetch_releases=lambda: [beta, stable],
        run={"version": "2026.12.49", "git_sha": "abc"},
        hosted=False,
        channel="beta",
    )
    assert got["state"] == "available"
    assert got["channel"] == "beta"
    assert got["latest"]["tag"] == "2026.12.50"
    assert got["cuts"]["stable"]["tag"] == "2026.12.49"
    assert got["cuts"]["beta"]["tag"] == "2026.12.50"
    assert got["cuts_state"] == {"stable": "present", "beta": "present"}


def test_stable_does_not_offer_an_older_cut_and_names_the_next_one():
    """Sabotage: drop the `order is False and chosen == stable` arm in check(). This
    offers 2026.12.49, which is older than the version already running."""
    got = svc.check(
        fetch=lambda: _cut("2026.12.49", "stable"),
        fetch_releases=lambda: [_cut("2026.12.50", "beta")],
        run={"version": "2026.12.50", "git_sha": "abc"},
        hosted=False,
        channel="stable",
    )
    assert got["state"] == "current"
    assert got["latest"] is None
    assert got["hold"] == "next_stable"
    assert got["note"] == (
        "This box stays on 2026.12.50 and will take the next Stable release newer than it.")
    assert got["cuts"]["stable"]["tag"] == "2026.12.49"
    assert got["cuts"]["beta"]["tag"] == "2026.12.50"


def test_stable_offers_a_patch_of_the_cut_it_is_running():
    """Sabotage: drop the patch suffix before `newer_than` in check(). The base
    and `2026.12.49.1` then compare equal, Stable holds, and the patch is not offered."""
    assert svc.version_key("2026.12.49") == (2026, 12, 49, 0)
    assert svc.version_key("2026.12.49.1") == (2026, 12, 49, 1)
    assert svc.version_key("2026.12.50") == (2026, 12, 50, 0)
    assert svc.version_key("2026.12.49.0") is None
    assert svc.version_key("2026.12.49.1") > svc.version_key("2026.12.49")
    assert svc.version_key("2026.12.49.1") < svc.version_key("2026.12.50")
    got = svc.check(
        fetch=lambda: _cut("2026.12.49.1", "stable"),
        run={"version": "2026.12.49", "git_sha": "abc"},
        hosted=False,
        channel="stable",
    )
    assert got["state"] == "available"
    assert got["latest"]["tag"] == "2026.12.49.1"
    assert got["hold"] == ""


def test_beta_offers_whichever_of_the_patch_and_the_main_cut_is_newer():
    """The pool is the pre-releases plus the stable cut. Drop the stable cut
    from that pool and a box on Beta never sees the patch when it is newer."""
    newer_main = svc.check(
        fetch=lambda: _cut("2026.12.49.1", "stable"),
        fetch_releases=lambda: [_cut("2026.12.50", "beta")],
        run={"version": "2026.12.49", "git_sha": "abc"},
        hosted=False,
        channel="beta",
    )
    assert newer_main["state"] == "available"
    assert newer_main["latest"]["tag"] == "2026.12.50"
    older_main = svc.check(
        fetch=lambda: _cut("2026.12.49.1", "stable"),
        fetch_releases=lambda: [_cut("2026.12.49", "beta")],
        run={"version": "2026.12.49", "git_sha": "abc"},
        hosted=False,
        channel="beta",
    )
    assert older_main["state"] == "available"
    assert older_main["latest"]["tag"] == "2026.12.49.1"


def test_beta_does_not_offer_stable_when_the_list_was_not_read():
    got = svc.check(
        fetch=lambda: _cut("2026.12.60", "stable"),
        fetch_releases=lambda: None,
        run={"version": "2026.12.50", "git_sha": "abc"},
        channel="beta",
        hosted=False,
    )
    assert got["state"] == "unknown"
    assert got["latest"] is None
    assert got["channel"] == "beta"
    assert "not current" in got["feed_error"]
    assert got["cuts_state"]["beta"] == "unknown"


def test_a_release_without_a_channel_is_not_shown_as_the_newest_stable():
    got = svc.check(
        fetch=lambda: {"tag": "2026.10.1", "url": "https://example/x"},
        run={"version": "2026.09.1", "git_sha": "d"},
        channel="stable",
        fetch_releases=lambda: [],
    )
    assert got["state"] == "available"
    assert got["latest"]["tag"] == "2026.10.1"
    assert got["cuts"]["stable"] is None
    assert got["cuts_state"]["stable"] == "unknown"
    assert got["cuts_state"]["beta"] == "none"


def test_an_empty_release_list_is_no_beta_cut(monkeypatch):
    """[] was read. None was not. The real fetch must keep that split."""
    monkeypatch.setattr(svc, "fetch_release_list", _real_fetch_release_list)

    class _Resp:
        status_code = 200

        def json(self):
            return []

    monkeypatch.setattr(svc.httpx, "get", lambda *a, **k: _Resp())
    assert svc.fetch_release_list() == []


def test_rest_box_with_no_channel_reads_stable_and_offers_todays_cut(client, auth, monkeypatch):
    monkeypatch.setattr(svc, "fetch_latest", lambda: _cut("2026.10.1"))
    monkeypatch.setattr(svc, "fetch_release_list", lambda: [])
    monkeypatch.setattr(svc, "fetch_contract_api", lambda tag: None)
    monkeypatch.setattr(svc, "running", lambda: {"version": "2026.09.1", "git_sha": "d596e57"})
    body = client.get("/api/platform/update-check", headers=auth).json()
    assert body["channel"] == "stable"
    assert body["state"] == "available"
    assert body["latest"]["tag"] == "2026.10.1"


def test_THE_CALL_rest_beta_offers_the_prerelease_not_the_stable_feed(client, auth, monkeypatch):
    """The page consumes this JSON. Sabotage: drop `channel=` from update_check and the
    box set to Beta is offered 2026.12.49, the stable feed, instead of the pre-release."""
    monkeypatch.setattr(svc, "fetch_latest", lambda: _cut("2026.12.49", "stable"))
    monkeypatch.setattr(svc, "fetch_release_list", lambda: [_cut("2026.12.50", "beta")])
    monkeypatch.setattr(svc, "fetch_contract_api", lambda tag: None)
    monkeypatch.setattr(svc, "running", lambda: {"version": "2026.12.49", "git_sha": "abc"})
    saved = client.patch("/api/platform/update-channel", headers=auth, json={"channel": "beta"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["channel"] == "beta"
    body = client.get("/api/platform/update-check?refresh=true", headers=auth).json()
    assert body["channel"] == "beta"
    assert body["state"] == "available"
    assert body["latest"]["tag"] == "2026.12.50"
    assert body["cuts"]["stable"]["tag"] == "2026.12.49"
    assert body["cuts"]["beta"]["tag"] == "2026.12.50"
    assert body["running"]["channel"] == "stable"


def test_rest_switching_to_stable_never_offers_the_older_cut(client, auth, monkeypatch):
    monkeypatch.setattr(svc, "fetch_latest", lambda: _cut("2026.12.49", "stable"))
    monkeypatch.setattr(svc, "fetch_release_list", lambda: [_cut("2026.12.50", "beta")])
    monkeypatch.setattr(svc, "running", lambda: {"version": "2026.12.50", "git_sha": "abc"})
    assert client.patch("/api/platform/update-channel", headers=auth,
                        json={"channel": "beta"}).status_code == 200
    assert client.patch("/api/platform/update-channel", headers=auth,
                        json={"channel": "stable"}).status_code == 200
    body = client.get("/api/platform/update-check?refresh=true", headers=auth).json()
    assert body["channel"] == "stable"
    assert body["state"] == "current"
    assert body["latest"] is None
    assert body["hold"] == "next_stable"
    assert "next Stable release newer" in body["note"]
    assert body["cuts"]["stable"]["tag"] == "2026.12.49"


def test_rest_beta_unread_list_is_unknown_not_the_stable_cut(client, auth, monkeypatch):
    monkeypatch.setattr(svc, "fetch_latest", lambda: _cut("2026.12.60", "stable"))
    monkeypatch.setattr(svc, "fetch_release_list", lambda: None)
    monkeypatch.setattr(svc, "running", lambda: {"version": "2026.12.50", "git_sha": "abc"})
    client.patch("/api/platform/update-channel", headers=auth, json={"channel": "beta"})
    body = client.get("/api/platform/update-check?refresh=true", headers=auth).json()
    assert body["state"] == "unknown"
    assert body["latest"] is None


def test_rest_rejects_a_channel_that_is_not_stable_or_beta(client, auth):
    r = client.patch("/api/platform/update-channel", headers=auth, json={"channel": "nightly"})
    assert r.status_code == 422


def test_a_later_stable_feed_read_does_not_install_that_tag_on_beta(monkeypatch):
    """The Stable feed is not the cut Beta offered. Remembering its tag as the
    advertised install, and leaving the channel alone, let Install of that tag
    succeed. Sabotage: write `_advertised["tag"]` from `_remember` on FEED_URL."""
    _native_box(monkeypatch, running="2026.12.40")
    monkeypatch.setattr(svc, "fetch_release_list", _real_fetch_release_list)
    monkeypatch.setattr(svc, "fetch_tag", _real_fetch_tag)
    stable_body = {
        **_LATEST_BODY,
        "tag_name": "2026.12.49",
        "prerelease": False,
        "draft": False,
        "html_url": "https://github.com/asc-me/graphban/releases/tag/2026.12.49",
        "assets": [{
            "name": "graphban-2026.12.49.tar.gz",
            "browser_download_url": "https://example/2026.12.49.tar.gz",
        }],
    }
    beta_body = {
        **_LATEST_BODY,
        "tag_name": "2026.12.50",
        "prerelease": True,
        "draft": False,
        "html_url": "https://github.com/asc-me/graphban/releases/tag/2026.12.50",
        "assets": [{
            "name": "graphban-2026.12.50.tar.gz",
            "browser_download_url": "https://example/2026.12.50.tar.gz",
        }],
    }
    running_body = {
        **_LATEST_BODY,
        "tag_name": "2026.12.40",
        "prerelease": False,
        "draft": False,
    }

    def answer(url, h):
        if url == svc.FEED_URL:
            return 200, {}, stable_body
        if url == svc.RELEASES_URL:
            return 200, {}, [beta_body, stable_body]
        return 200, {}, running_body

    monkeypatch.setattr(svc.httpx, "get", _GH(answer))
    offered = svc.check(
        fetch=lambda: stable_body,
        fetch_releases=lambda: [beta_body, stable_body],
        channel="beta",
    )
    assert offered["latest"]["tag"] == "2026.12.50"
    assert svc.fetch_latest()["tag"] == "2026.12.49"
    started = []
    got = svc.apply(
        "2026.12.49",
        channel="beta",
        native_start=lambda tag, asset: started.append(tag) or {"ok": True, "sha": "s"},
    )
    assert got["ok"] is False and got["status"] == 409, got
    assert started == []

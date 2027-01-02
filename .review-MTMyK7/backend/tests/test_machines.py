"""Machine reports from `gban setup` / `gban doctor` (GRPH-1442): what counts as proof for step ③."""
import pytest


def _report(client, auth, machine_id="m-1", label="laptop", project="core", lines=None, **extra):
    body = {"machine_id": machine_id, "label": label, "os": "darwin", "gban_version": "0.1.0",
            "project": project, "lines": lines if lines is not None else
            [{"status": "PASS", "name": "server", "detail": "ok"}], **extra}
    return client.post("/api/machines/report", json=body, headers=auth)


def _step3(client, auth, project="core"):
    steps = client.get(f"/api/projects/{project}/setup", headers=auth).json()["steps"]
    return next(s for s in steps if s["step"] == 5)


def test_never_reported_is_pending_and_lists_nothing(client, auth):
    assert client.get("/api/machines", headers=auth).json() == []
    assert _step3(client, auth)["status"] == "pending"


def test_an_all_pass_report_turns_step_three_done(client, auth):
    assert _report(client, auth).status_code == 200
    s = _step3(client, auth)
    assert s["status"] == "done" and s["proof"] == "machine_report" and s["machine"] == "laptop"


def test_one_fail_line_does_not_prove_and_is_listed_as_failed(client, auth):
    r = _report(client, auth, lines=[{"status": "PASS", "name": "server"},
                                     {"status": "FAIL", "name": "gbfleet", "detail": "missing"},
                                     {"status": "UNKNOWN", "name": "x"}])
    assert r.json()["state"] == "failed" and r.json()["fail_count"] == 1
    s = _step3(client, auth)
    assert s["status"] == "pending"
    assert s["reported"]["fails"] == 1 and s["reported"]["failing"][0]["name"] == "gbfleet"
    assert client.get("/api/machines", headers=auth).json()[0]["state"] == "failed"


def test_a_later_clean_report_replaces_the_failure(client, auth):
    _report(client, auth, lines=[{"status": "FAIL", "name": "a"}])
    _report(client, auth)
    assert _step3(client, auth)["status"] == "done"


def test_unknown_is_not_a_pass_so_it_never_proves(client, auth):
    """§6: step ③ needs ALL-PASS. An UNKNOWN is a check that could not run — never a pass."""
    r = _report(client, auth, lines=[{"status": "PASS", "name": "server"},
                                     {"status": "UNKNOWN", "name": "gbfleet", "detail": "not found"}])
    assert r.json()["state"] == "unknown" and r.json()["fail_count"] == 0
    s = _step3(client, auth)
    assert s["status"] == "pending"
    assert s["reported"]["unknowns"] == 1 and s["reported"]["failing"][0]["name"] == "gbfleet"


def test_an_empty_report_proves_nothing_and_a_bad_status_is_refused(client, auth):
    assert _report(client, auth, lines=[]).json()["state"] == "unknown"
    assert _step3(client, auth)["status"] == "pending"
    assert _report(client, auth, lines=[{"status": "MAYBE", "name": "a"}]).status_code == 422


def _harness_test_report(client, auth, **extra):
    """What `gban harness test` posts: no doctor lines, and the flag that says so."""
    return _report(client, auth, lines=[], harness_only=True, harnesses=[{
        "name": "claude", "installed": True, "version": "1", "state": "available",
        "detail": "pong", "tested_at": "2026-12-23T00:00:00+00:00"}], **extra)


def test_a_clean_machine_stays_clean_after_a_harness_test_is_published(client, auth):
    """Empty lines without the flag are `unknown`. A harness test must not do that."""
    assert _report(client, auth).json()["state"] == "clean"
    assert _step3(client, auth)["status"] == "done"
    second = _harness_test_report(client, auth)
    assert second.status_code == 200
    body = second.json()
    assert body["state"] == "clean" and body["fail_count"] == 0
    project = body["projects"]["core"]
    assert project["state"] == "clean" and project["fails"] == 0 and project["failing"] == []
    assert _step3(client, auth)["status"] == "done"
    row = next(h for h in body["harness_states"] if h["name"] == "claude")
    # `detail` on the offer lens is "not this host" from the test client. The dated
    # test is what the report stored.
    assert row["test_state"] == "available" and row["tested_at"]


def test_fail_lines_stay_listed_after_a_harness_test_is_published(client, auth):
    _report(client, auth, lines=[{"status": "FAIL", "name": "gbfleet", "detail": "missing"}])
    body = _harness_test_report(client, auth).json()
    assert body["state"] == "failed" and body["fail_count"] == 1
    assert body["projects"]["core"]["failing"][0]["name"] == "gbfleet"
    assert _step3(client, auth)["status"] == "pending"


def test_a_harness_test_with_no_doctor_is_not_a_clean_proof(client, auth):
    """The machine column defaults to `clean`. A first harness test is not that."""
    body = _harness_test_report(client, auth).json()
    assert body["state"] == "unknown" and body["fail_count"] == 0
    assert body["projects"]["core"]["state"] == "unknown"
    assert _step3(client, auth)["status"] == "pending"


def test_the_step_lists_each_machine_separately_and_one_clean_is_enough(client, auth):
    _report(client, auth, machine_id="a", label="ubuntu", lines=[{"status": "FAIL", "name": "x"}])
    _report(client, auth, machine_id="b", label="alex-mbp")
    s = _step3(client, auth)
    assert s["status"] == "done" and s["machine"] == "alex-mbp"
    assert {(m["machine"], m["state"]) for m in s["machines"]} == {("ubuntu", "failed"),
                                                                    ("alex-mbp", "clean")}


def test_a_report_for_another_project_does_not_prove_this_one(client, auth):
    _report(client, auth, project="")
    s = _step3(client, auth)
    assert s["status"] == "pending" and s["machines"] == []


def test_same_label_two_machine_ids_stay_separate_and_wiping_makes_a_new_one(client, auth):
    _report(client, auth, machine_id="a", label="laptop")
    _report(client, auth, machine_id="b", label="laptop")
    _report(client, auth, machine_id="a", label="laptop")  # same id: updates, not a third
    assert len(client.get("/api/machines", headers=auth).json()) == 2


def test_remove_deletes_and_another_user_cannot(client, auth):
    row = _report(client, auth).json()
    assert client.delete(f"/api/machines/{row['id']}", headers=auth).status_code == 204
    assert client.get("/api/machines", headers=auth).json() == []
    assert client.delete(f"/api/machines/{row['id']}", headers=auth).status_code == 404


def test_report_for_a_project_you_cannot_read_is_refused(client, auth):
    r = _report(client, auth, project="no-such-project")
    assert r.status_code in (403, 404)
    assert client.get("/api/machines", headers=auth).json() == []


def test_unauthenticated_report_is_refused(client):
    r = client.post("/api/machines/report", json={"machine_id": "x", "lines": []})
    assert r.status_code in (401, 403)



def test_a_latest_fail_report_outranks_a_used_quickstart_key(client, auth):
    """GRPH-1548: a FAIL line from the latest report keeps step ③ pending even with a used key."""
    from tests.test_connect_step import _call, _mint
    key = _mint(client, auth, "core")
    assert _call(client, key["plaintext"]).status_code == 200
    assert _step3(client, auth)["proof"] == "first_call"
    _report(client, auth, lines=[{"status": "FAIL", "name": "config written"}])
    s = _step3(client, auth)
    assert s["status"] == "pending"
    assert s["reported"]["failing"][0]["name"] == "config written"
    _report(client, auth)  # a clean latest report: step 3 is done again
    assert _step3(client, auth)["status"] == "done"


# --- Harness detection (GRPH-P106 Detection, GRPH-2040) ---------------------------------------

def _h(name, state="available", installed=True, version="1.0"):
    return {"name": name, "installed": installed, "version": version, "state": state, "detail": ""}


@pytest.fixture()
def same_host(monkeypatch):
    from app.services import machines as svc
    monkeypatch.setattr(svc, "is_same_host", lambda request: True)


def _offer(client, auth):
    r = client.get("/api/machines/harnesses", headers=auth)
    assert r.status_code == 200
    return {h["name"]: h for h in r.json()}


def test_installed_but_not_signed_in_shows_as_that_and_cannot_be_chosen(client, auth, same_host):
    """Acceptance: a harness installed but not signed in shows as not signed in and cannot be
    chosen. Sabotage: report it `available` and the offer flips — the state comes from the probe."""
    r = _report(client, auth, harnesses=[_h("claude", "not_signed_in"), _h("grok")])
    assert r.status_code == 200
    offer = _offer(client, auth)
    assert offer["claude"]["state"] == "not_signed_in" and offer["claude"]["available"] is False
    assert offer["grok"]["state"] == "available" and offer["grok"]["available"] is True
    states = {h["name"]: h["state"] for h in r.json()["harness_states"]}
    assert states == {"claude": "not_signed_in", "grok": "available"}


def test_bridge_down_reads_bridge_not_running_with_the_start_command(client, auth, same_host):
    _report(client, auth, harnesses=[_h("claude", "not_signed_in")])
    _report(client, auth, harnesses=[_h("claude", "bridge_not_running")])  # the bridge stopped
    c = _offer(client, auth)["claude"]
    assert c["state"] == "bridge_not_running" and c["command"] == "gban harness serve"
    assert c["available"] is False  # never the remembered "not signed in"


def test_a_machine_that_is_not_the_servers_host_offers_nothing(client, auth, monkeypatch):
    from app.services import machines as svc
    monkeypatch.setattr(svc, "is_same_host", lambda request: False)
    r = _report(client, auth, harnesses=[_h("claude"), _h("grok")])
    assert _offer(client, auth) == {}
    assert {h["state"] for h in r.json()["harness_states"]} == {"not_this_host"}


def test_codex_is_reported_but_never_offered_and_uninstalled_is_not_listed(client, auth, same_host):
    r = _report(client, auth, harnesses=[_h("codex", "not_probed"),
                                         _h("grok", "not_probed", installed=False, version="")])
    assert r.json()["harnesses"] == ["codex"]  # Settings → Machines lists what is installed
    states = {h["name"]: h["state"] for h in r.json()["harness_states"]}
    assert states == {"codex": "not_offered", "grok": "not_installed"}
    assert _offer(client, auth) == {}


def test_a_bare_name_from_an_older_cli_is_installed_but_unprobed(client, auth, same_host):
    r = _report(client, auth, harnesses=["claude"])
    assert r.status_code == 200 and r.json()["harnesses"] == ["claude"]
    assert _offer(client, auth)["claude"]["state"] == "bridge_not_running"


def test_an_unknown_probe_state_is_refused(client, auth):
    assert _report(client, auth, harnesses=[_h("claude", "signed_in_maybe")]).status_code == 422


def test_a_roster_report_keeps_not_installed_and_says_which_list(client, auth):
    """GRPH-2760: the stored report carries every roster row and which copy it came from.
    Settings → Machines still lists only what is installed."""
    install = ("curl -fsSL https://qwen-code-assets.oss-cn-hangzhou.aliyuncs.com/"
               "installation/install-qwen-standalone.sh | bash")
    harnesses = [
        {"name": "claude", "installed": True, "version": "2.1.0", "state": "available",
         "detail": "", "display_name": "Claude Code", "vendor": "Anthropic",
         "install": "curl claude", "sign_in": "run `claude` and type `/login`"},
        {"name": "qwen-code", "installed": False, "version": "", "state": "not_installed",
         "detail": "", "display_name": "Qwen Code", "vendor": "Alibaba",
         "install": install, "sign_in": "run `qwen`, then `/auth`"},
    ]
    note = "list from gbfleet 9.9.9"
    r = _report(client, auth, harnesses=harnesses,
                roster={"source": "gbfleet", "version": "9.9.9", "note": note})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["harnesses"] == ["claude"]
    assert body["roster"] == {"source": "gbfleet", "version": "9.9.9", "note": note}
    rows = {h["name"]: h for h in body["harness_states"]}
    assert rows["qwen-code"]["state"] == "not_installed"
    assert rows["qwen-code"]["installed"] is False
    assert rows["qwen-code"]["install"] == install
    assert rows["qwen-code"]["display_name"] == "Qwen Code"
    assert _offer(client, auth) == {}  # not installed, and not the server's own host


def _ago(**delta):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


def test_an_installed_harness_with_no_test_reports_not_tested(client, auth):
    """GRPH-2761: installed is not `available`. A probe word with no time is not a test
    either — stamping 'now' on the server would make a late result look fresh.

    Sabotage: return `available` for an installed harness that has no dated test."""
    r = _report(client, auth, harnesses=[
        _h("qwen-code", "not_tested"),
        _h("codex", "not_probed"),  # an older report's word for the same absence
        {"name": "agy", "installed": True, "version": "1.0", "state": "available", "detail": ""},
        _h("dsh", "not_installed", installed=False, version=""),
    ])
    assert r.status_code == 200, r.text
    rows = {h["name"]: h for h in r.json()["harness_states"]}
    for name in ("qwen-code", "codex", "agy"):
        assert rows[name]["test_state"] == "not_tested", rows[name]
        assert rows[name]["test_state"] != "available"
        assert rows[name]["tested_at"] is None
        assert rows[name]["freshness"] == "not_tested"
    assert rows["dsh"]["test_state"] == "not_installed"
    assert rows["codex"]["state"] == "not_offered"  # the AI-provider lens is unchanged
    again = client.get("/api/machines", headers=auth).json()[0]
    stored = {h["name"]: h for h in again["harness_states"]}
    assert stored["qwen-code"]["test_state"] == "not_tested"
    assert stored["agy"]["test_state"] == "not_tested"


def test_the_last_test_is_stored_and_a_later_error_keeps_the_previous_good_time(client, auth, same_host):
    """The state and the time travel through the machines API, and the latest test wins.
    An older result posted afterwards does not replace it. The offer still reads the probe."""
    first = _ago(hours=2)
    r = _report(client, auth, harnesses=[_h("claude", "available") | {"tested_at": first},
                                         _h("grok", "not_signed_in") | {"tested_at": first}])
    assert r.status_code == 200, r.text
    claude = {h["name"]: h for h in r.json()["harness_states"]}["claude"]
    good = claude["tested_at"]
    assert claude["test_state"] == "available" and claude["freshness"] == "current"
    assert good == claude["last_available_at"] and good
    assert claude["state"] == "available"
    offer = _offer(client, auth)
    assert offer["claude"]["available"] is True and offer["grok"]["state"] == "not_signed_in"

    later = _ago(minutes=5)
    r = _report(client, auth, harnesses=[_h("claude", "error") | {"tested_at": later, "detail": "boom"}])
    stored = {h["name"]: h for h in client.get("/api/machines", headers=auth).json()[0]["harness_states"]}
    claude = stored["claude"]
    assert claude["test_state"] == "error" and claude["freshness"] == "current"
    assert claude["last_available_at"] == good and claude["tested_at"] != good

    older = _ago(hours=3)
    r = _report(client, auth, harnesses=[_h("claude", "not_signed_in") | {"tested_at": older}])
    claude = {h["name"]: h for h in r.json()["harness_states"]}["claude"]
    assert claude["test_state"] == "error"  # the later test still wins
    assert claude["last_available_at"] == good


def test_a_day_old_test_is_not_tested_recently_and_a_quiet_report_keeps_it(client, auth):
    """After 24 hours the state stays what the test said, and freshness says not to trust it.
    A later report that did not test does not wipe it and does not make it fresh."""
    old = _ago(hours=24)
    r = _report(client, auth, harnesses=[_h("qwen-code", "available") | {"tested_at": old}])
    row = {h["name"]: h for h in r.json()["harness_states"]}["qwen-code"]
    assert row["test_state"] == "available" and row["freshness"] == "not_tested_recently"
    assert row["tested_at"] is not None

    r = _report(client, auth, harnesses=[_h("qwen-code", "not_tested")])
    row = {h["name"]: h for h in r.json()["harness_states"]}["qwen-code"]
    assert row["test_state"] == "available" and row["freshness"] == "not_tested_recently"
    fresh = _ago(minutes=1)
    r = _report(client, auth, harnesses=[_h("qwen-code", "available") | {"tested_at": fresh}])
    row = {h["name"]: h for h in r.json()["harness_states"]}["qwen-code"]
    assert row["freshness"] == "current" and row["test_state"] == "available"


def test_eleven_harness_rows_are_all_kept(client, auth):
    """The old cap of 10 would drop the last roster entry and report a shorter list."""
    harnesses = [_h(f"h{i}", "not_installed", installed=False, version="") for i in range(11)]
    r = _report(client, auth, harnesses=harnesses)
    assert r.status_code == 200, r.text
    assert [h["name"] for h in r.json()["harness_states"]] == [f"h{i}" for i in range(11)]
    assert r.json()["harnesses"] == []


def test_same_host_is_loopback_or_the_container_gateway(monkeypatch):
    from types import SimpleNamespace

    from app.services import machines as svc
    monkeypatch.setattr(svc, "_host_addresses", lambda: {"172.18.0.1"})
    req = lambda host: SimpleNamespace(client=SimpleNamespace(host=host), headers={})  # noqa: E731
    assert svc.is_same_host(req("127.0.0.1")) and svc.is_same_host(req("172.18.0.1"))
    assert not svc.is_same_host(req("192.168.1.20")) and not svc.is_same_host(req("testclient"))


def _stub_docker_names(monkeypatch, svc, names: dict[str, list[str]]):
    """No /proc/net/route, and getaddrinfo answering only for `names` (GRPH-2074)."""
    import socket

    def no_route(*a, **k):
        raise OSError("no /proc/net/route")

    def fake_getaddrinfo(host, port, *a, **k):
        if host not in names:
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in names[host]]

    monkeypatch.setattr(svc, "open", no_route, raising=False)
    monkeypatch.setattr(svc.socket, "getaddrinfo", fake_getaddrinfo)


def test_docker_desktop_gateway_is_same_host(monkeypatch):
    """Docker Desktop for Mac: a host connection to a published port arrives from
    gateway.docker.internal (192.168.65.1), not host.docker.internal (GRPH-2074)."""
    from types import SimpleNamespace

    from app.services import machines as svc
    _stub_docker_names(monkeypatch, svc, {"gateway.docker.internal": ["192.168.65.1"],
                                          "host.docker.internal": ["192.168.65.254"]})
    req = lambda host: SimpleNamespace(client=SimpleNamespace(host=host), headers={})  # noqa: E731
    assert svc.is_same_host(req("192.168.65.1"))
    assert not svc.is_same_host(req("192.168.1.20"))  # a LAN peer is still another machine


def test_unresolvable_gateway_name_changes_nothing(monkeypatch):
    """Linux Docker: gateway.docker.internal does not resolve, so the set is what it was."""
    from app.services import machines as svc
    _stub_docker_names(monkeypatch, svc, {"host.docker.internal": ["192.168.65.254"]})
    assert svc._host_addresses() == {"192.168.65.254"}


def test_an_api_key_cannot_check_a_machine_in_only_a_logged_in_person_can(client, auth):
    """GRPH-2547: the planner key `gbfleet` holds is a different credential; the machine row is
    written by `gban doctor` / `gban setup` as a logged-in person, never by a project key."""
    key = client.post("/api/api-keys", json={"name": "planner", "project_id": "core",
                                             "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    r = _report(client, {"Authorization": f"Bearer {key}"})
    assert r.status_code == 401, r.text
    assert client.get("/api/machines", headers=auth).json() == []
    assert _report(client, auth).status_code == 200


# --- Web Test (GRPH-2763) -------------------------------------------------------------------


def _seconds(value) -> float:
    return value.total_seconds() if hasattr(value, "total_seconds") else float(value)


def _claude_report(client, auth, **extra):
    harness = {"name": "claude", "installed": True, "version": "1", "state": "available",
               "detail": "pong", "tested_at": "2026-12-23T01:02:03Z",
               "display_name": "Claude Code"}
    return _report(client, auth, harnesses=[harness], **extra).json()


def test_the_web_test_stores_the_reply_and_both_times(client, auth, same_host, monkeypatch):
    from app.services import machines as svc

    reported = _claude_report(client, auth, bridge_token="sekret")
    assert reported["bridge_reachable"] is True

    def fake(token, name):
        assert token == "sekret" and name == "claude"
        return {"state": "available", "reply": "pong from the bridge",
                "detail": "pong from the bridge", "tested_at": "2026-12-23T01:02:03Z",
                "seconds": 0.4}

    monkeypatch.setattr(svc, "_call_bridge", fake)
    r = client.post(f"/api/machines/{reported['id']}/harnesses/claude/test", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reachable"] is True
    assert body["reply"] == "pong from the bridge"
    assert body["tested_at"].startswith("2026-12-23T01:02:03")
    assert body["received_at"] and not body["received_at"].startswith("2026-12-23T01:02:03")
    assert body["command"] == "gban harness test claude"
    listed = client.get("/api/machines", headers=auth).json()[0]
    row = next(h for h in listed["harness_states"] if h["name"] == "claude")
    assert row["reply"] == "pong from the bridge"
    assert row["test_state"] == "available"
    assert row["tested_at"].startswith("2026-12-23T01:02:03")
    assert row["received_at"]


def test_a_report_detail_is_the_reply_when_the_offer_lens_replaces_detail(client, auth, same_host):
    """The CLI sends the text as detail, not reply. Codex is not an offered provider, so
    the offer lens replaces detail. The row's reply is still the test."""
    body = _report(client, auth, harnesses=[{
        "name": "codex", "installed": True, "version": "1", "state": "available",
        "detail": "pong", "tested_at": "2026-12-23T01:02:03Z",
    }]).json()
    row = next(h for h in body["harness_states"] if h["name"] == "codex")
    assert row["state"] == "not_offered"
    assert row["detail"] == "not offered as an AI provider"
    assert row["reply"] == "pong"
    assert row["test_state"] == "available"


def test_a_refused_bridge_returns_at_once_and_keeps_the_last_result(
        client, auth, same_host, monkeypatch):
    import httpx

    from app.services import machines as svc

    reported = _claude_report(client, auth, bridge_token="sekret")
    seen = {}

    def post(url, headers=None, timeout=None):
        seen["url"] = url
        seen["timeout"] = timeout
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "post", post)
    r = client.post(f"/api/machines/{reported['id']}/harnesses/claude/test", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reachable"] is False
    assert "connection refused" in body["detail"]
    assert body["command"] == "gban harness test claude"
    assert body["tested_at"] is None
    assert _seconds(seen["timeout"].connect) == svc.WEB_TEST_CONNECT_TIMEOUT
    assert _seconds(seen["timeout"].read) == svc.WEB_TEST_TIMEOUT
    assert seen["url"].endswith("/v1/harnesses/claude/test")
    row = next(h for h in client.get("/api/machines", headers=auth).json()[0]["harness_states"]
               if h["name"] == "claude")
    assert row["reply"] == "pong"
    assert row["tested_at"].startswith("2026-12-23T01:02:03")


def test_silence_is_stored_as_no_reply_from_the_machine(client, auth, same_host, monkeypatch):
    from app.services import machines as svc

    reported = _claude_report(client, auth, bridge_token="sekret")

    def fake(token, name):
        raise svc.BridgeSilent("timed out")

    monkeypatch.setattr(svc, "_call_bridge", fake)
    body = client.post(f"/api/machines/{reported['id']}/harnesses/claude/test", headers=auth).json()
    assert body["reachable"] is True
    assert body["state"] == "error"
    assert body["detail"] == "no reply from the machine"
    assert body["reply"] == "no reply from the machine"
    row = next(h for h in client.get("/api/machines", headers=auth).json()[0]["harness_states"]
               if h["name"] == "claude")
    assert row["test_state"] == "error"
    assert row["reply"] == "no reply from the machine"
    # The probe that offered this harness stays. A timed-out test is not a report
    # that the bridge can no longer answer for the box's own AI.
    assert row["state"] == "available"
    assert row["available"] is True
    assert row["detail"] == "pong"


def test_a_machine_the_box_cannot_reach_names_the_command_and_does_not_call(
        client, auth, monkeypatch):
    from app.services import machines as svc

    reported = _claude_report(client, auth, bridge_token="sekret")
    assert reported["bridge_reachable"] is False

    def boom(token, name):
        raise AssertionError("called the bridge")

    monkeypatch.setattr(svc, "_call_bridge", boom)
    body = client.post(f"/api/machines/{reported['id']}/harnesses/claude/test", headers=auth).json()
    assert body["reachable"] is False
    assert body["command"] == "gban harness test claude"
    row = next(h for h in client.get("/api/machines", headers=auth).json()[0]["harness_states"]
               if h["name"] == "claude")
    assert row["reply"] == "pong"


def test_a_same_host_machine_with_no_token_is_not_reachable(client, auth, same_host, monkeypatch):
    from app.services import machines as svc

    reported = _claude_report(client, auth)
    assert reported["bridge_reachable"] is False
    def boom(token, name):
        raise AssertionError("called the bridge")

    monkeypatch.setattr(svc, "_call_bridge", boom)
    body = client.post(f"/api/machines/{reported['id']}/harnesses/claude/test", headers=auth).json()
    assert body["reachable"] is False
    assert body["command"] == "gban harness test claude"


def test_an_unknown_harness_or_machine_is_not_found(client, auth, same_host):
    reported = _claude_report(client, auth, bridge_token="sekret")
    assert client.post(f"/api/machines/{reported['id']}/harnesses/nope/test",
                       headers=auth).status_code == 404
    assert client.post("/api/machines/mch_missing/harnesses/claude/test",
                       headers=auth).status_code == 404

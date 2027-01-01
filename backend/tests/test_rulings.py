"""The arbiter's recommendation record (GRPH-3107, GRPH-P153 "Recommendation record")."""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.models import Agent, Item, MemoryShard, Ruling, utcnow
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import rulings
from app.services import waits


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _pair(db, *, holder="GRPH-A1", options=("redis", "postgres")):
    original = items_svc.create_item(db, project_id="core", title="feature", status="in_progress")
    original.claimed_by, original.claimed_at = holder, utcnow()
    wait = items_svc.create_item(db, project_id="core", title="which store?", status="blocked",
                                 question="Which store?", options=list(options))
    links_svc.create_link(db, a=original.id, b=wait.id, type_="dependency", project_id="core")
    items_svc.update_item(db, original.id, status="blocked")
    db.refresh(original)
    return original, wait


def _shard(db, sid="m_store"):
    db.add(MemoryShard(id=sid, project_id="core", text="we run postgres everywhere",
                       status="published"))
    db.commit()
    return sid


def test_a_recommendation_records_every_field_and_the_model(db):
    _, wait = _pair(db)
    db.add(Agent(id="GRPH-A9", project_id="core", number=9,
                 capabilities={"vendor": "anthropic", "model": "opus"}))
    db.commit()
    sid = _shard(db)
    out = rulings.recommend(
        db, wait.key, agent="GRPH-A9", option="postgres", reason="one store to run",
        would_change="a cache-only workload",
        sources=[{"kind": "memory", "ref": sid, "quote": "postgres everywhere"}])
    r = out["ruling"]
    assert (r["kind"], r["option"], r["reason"], r["would_change"]) == (
        "recommend", "postgres", "one store to run", "a cache-only workload")
    assert r["sources"] == [{"kind": "memory", "ref": sid, "quote": "postgres everywhere"}]
    assert (r["agent_id"], r["model"]) == ("GRPH-A9", "opus")
    assert r["question"] == "Which store?" and r["options"] == ["redis", "postgres"]
    assert r["question_version"] == rulings.question_version(wait)
    assert r["out_of_date"] is False and r["nothing_recorded"] == ""


def test_a_source_that_does_not_resolve_is_refused(db):
    _, wait = _pair(db)
    for bad in ({"kind": "memory", "ref": "m_nope"}, {"kind": "prd", "ref": "PRD-999"},
                {"kind": "decision", "ref": wait.key}, {"kind": "rumour", "ref": "x"}):
        with pytest.raises(rulings.SourceRefused):
            rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="r",
                              sources=[bad])
    assert db.query(Ruling).count() == 0


def test_no_source_is_refused_unless_it_says_nothing_recorded_decides(db):
    _, wait = _pair(db)
    with pytest.raises(rulings.SourceRefused, match="nothing recorded"):
        rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="fast")
    assert db.query(Ruling).count() == 0
    out = rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="fast",
                            nothing_recorded=True)
    assert out["ruling"]["nothing_recorded"] == rulings.NOTHING_RECORDED
    assert out["ruling"]["sources"] == []


def test_a_second_recommendation_on_the_same_version_is_refused(db):
    _, wait = _pair(db)
    rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="r",
                      nothing_recorded=True)
    with pytest.raises(rulings.AlreadyRecommended):
        rulings.recommend(db, wait.id, agent="GRPH-A3", option="postgres", reason="r",
                          sources=[{"kind": "session", "quote": "said postgres"}])
    with pytest.raises(rulings.AlreadyRecommended):
        rulings.recommend(db, wait.id, agent="GRPH-A3", kind="decline", reason="a person's")
    assert db.query(Ruling).count() == 1


def test_recording_changes_nothing_else(db):
    original, wait = _pair(db)
    before = (wait.status, dict(wait.decision), list(wait.tags), wait.claimed_by,
              original.status, original.claimed_by)
    rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="r",
                      nothing_recorded=True)
    db.expire_all()
    wait, original = db.get(type(wait), wait.id), db.get(type(original), original.id)
    assert (wait.status, dict(wait.decision), list(wait.tags), wait.claimed_by,
            original.status, original.claimed_by) == before
    assert wait.status == "blocked" and "answer" not in wait.decision
    assert original.status == "blocked"
    assert waits.question_state(db, wait) is not None
    assert wait in waits.open_decision_waits(db, "core")


def test_changed_options_make_the_earlier_one_out_of_date_and_free_a_new_one(db):
    _, wait = _pair(db)
    rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="r",
                      nothing_recorded=True)
    waits.set_decision(wait, "Which store?", ["redis", "postgres", "sqlite"])
    db.commit()
    [old] = rulings.for_item(db, wait)
    assert old["out_of_date"] is True
    out = rulings.recommend(db, wait.id, agent="GRPH-A3", option="sqlite", reason="tiny",
                            nothing_recorded=True)
    assert out["ruling"]["out_of_date"] is False
    assert [r["out_of_date"] for r in out["rulings"]] == [True, False]


def test_decline_is_recorded_the_same_way_and_needs_a_reason(db):
    _, wait = _pair(db)
    with pytest.raises(rulings.RulingRefused, match="reason"):
        rulings.recommend(db, wait.id, agent="GRPH-A2", kind="decline")
    with pytest.raises(rulings.RulingRefused):
        rulings.recommend(db, wait.id, agent="GRPH-A2", kind="decline", option="redis",
                          reason="r")
    out = rulings.recommend(db, wait.id, agent="GRPH-A2", kind="decline",
                            reason="spending money is the owner's call")
    assert out["ruling"]["kind"] == "decline" and out["ruling"]["option"] == ""
    assert db.get(type(wait), wait.id).status == "blocked"


def test_unknown_option_answered_wait_and_non_wait_are_refused(db):
    _, wait = _pair(db)
    with pytest.raises(rulings.RulingRefused, match="not one of the options"):
        rulings.recommend(db, wait.id, agent="GRPH-A2", option="mysql", reason="r",
                          nothing_recorded=True)
    plain = items_svc.create_item(db, project_id="core", title="plain")
    with pytest.raises(rulings.RulingRefused, match="not a decision wait"):
        rulings.recommend(db, plain.id, agent="GRPH-A2", text="x", reason="r",
                          nothing_recorded=True)
    waits.answer_wait(db, wait.id, choice="redis")
    with pytest.raises(rulings.RulingRefused, match="already answered"):
        rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="r",
                          nothing_recorded=True)


def _mcp(client, auth, tool, args):
    key = client.post("/api/api-keys", json={"name": "arbiter", "project_id": "core",
                                             "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()


def test_mcp_recommend_ruling_records_and_names_its_rules(client, auth, db):
    original, wait = _pair(db)
    res = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "redis", "reason": "r", "agent_id": "GRPH-A2",
        "sources": [{"kind": "session", "quote": "the user said redis"}]})["result"]
    assert not res.get("isError"), res
    assert res["structuredContent"]["ruling"]["agent_id"] == "GRPH-A2"
    again = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "postgres", "reason": "r", "nothing_recorded": True})
    assert "ruling.one_per_version" in str(again)
    _, other = _pair(db)
    bad = _mcp(client, auth, "recommend_ruling", {
        "wait": other.key, "option": "redis", "reason": "r",
        "sources": [{"kind": "memory", "ref": "m_nope"}]})
    assert "ruling.sources_resolve" in str(bad)
    details = _mcp(client, auth, "get_item_details", {"id": wait.key})["result"]
    [shown] = details["structuredContent"]["rulings"]
    assert shown["option"] == "redis" and shown["out_of_date"] is False
    db.refresh(original)
    assert original.status == "blocked"


# ---- starting the arbiter (GRPH-3110, P153 "Starting the arbiter") ---------------------------


def _key(client, auth, scopes=("read", "write")):
    return client.post("/api/api-keys", json={"name": "watcher", "project_id": "core",
                                             "scopes": list(scopes)},
                       headers=auth).json()["plaintext"]


def _member(client, db, uid="u_arb_member"):
    from app.models import Membership, User
    from app.security.passwords import hash_password

    db.add(User(id=uid, name=uid, handle=uid, email=f"{uid}@example.com", initials="X",
                password_hash=hash_password("graphban")))
    db.flush()
    db.add(Membership(user_id=uid, project_id="core", role="member", access="write"))
    db.commit()
    t = client.post("/api/auth/login", json={"email": f"{uid}@example.com",
                                             "password": "graphban"}).json()["access_token"]
    return {"Authorization": f"Bearer {t}"}


def _arbiter_on(client, auth, on=True):
    r = client.put("/api/projects/core/arbiter", json={"on": on}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_an_api_key_cannot_turn_the_arbiter_on(client, auth, db):
    """Acceptance: An API key's attempt to turn the arbiter on is refused."""
    from app.models import Project

    key = _key(client, auth)
    for headers in ({"X-API-Key": key}, {"Authorization": f"Bearer {key}"}):
        r = client.put("/api/projects/core/arbiter", json={"on": True}, headers=headers)
        assert r.status_code == 403, r.text
        assert "project.arbiter_person_only" in r.text
    db.expire_all()
    assert db.get(Project, "core").arbiter_mode == "follow"


def test_the_arbiter_is_off_until_an_owner_or_admin_turns_it_on(client, auth, db):
    assert client.get("/api/projects/core/arbiter", headers=auth).json()["on"] is False
    member = _member(client, db)
    r = client.put("/api/projects/core/arbiter", json={"on": True}, headers=member)
    assert r.status_code == 403 and "project.arbiter_person_only" in r.text
    seen = client.get("/api/projects/core/arbiter", headers=member).json()
    assert (seen["on"], seen["can_change"]) == (False, False)
    out = _arbiter_on(client, auth)
    assert (out["on"], out["can_change"]) == (True, True)
    assert _arbiter_on(client, auth, False)["on"] is False


def test_the_watcher_reads_the_switch_and_only_handed_questions(client, auth, db):
    """Acceptance: The watcher starts no child for a question that has not been handed to a
    person — the server lists only handed, unrecommended questions, and none while off."""
    key = {"X-API-Key": _key(client, auth)}
    _, handed = _pair(db)
    _, fresh = _pair(db)
    waits.hand_to_person(db, handed)
    off = client.get("/api/projects/core/arbiter", headers=key).json()
    assert (off["on"], off["wanted"], off["can_change"]) == (False, [], False)
    _arbiter_on(client, auth)
    on = client.get("/api/projects/core/arbiter", headers=key).json()
    assert [w["id"] for w in on["wanted"]] == [handed.key]
    assert fresh.key not in str(on["wanted"])
    rulings.recommend(db, handed.key, agent="GRPH-A9", option="redis", reason="r",
                      nothing_recorded=True)
    assert client.get("/api/projects/core/arbiter", headers=key).json()["wanted"] == []


def test_the_alert_is_written_at_the_same_point_with_the_arbiter_on(client, auth, db):
    """Acceptance: The person's alert is written at the same point with the arbiter on as with
    it off — the hand-off writes it in its own commit and reads no arbiter setting."""
    from app.models import Alert

    counts = []
    for on in (False, True):
        _arbiter_on(client, auth, on)
        _, wait = _pair(db)
        before = db.query(Alert).filter(Alert.item_id == wait.id).count()
        out = waits.hand_to_person(db, wait)
        db.refresh(wait)
        after = db.query(Alert).filter(Alert.item_id == wait.id).count()
        assert before == 0 and out["handed"] is True and wait.decision["needs_person_at"]
        counts.append(after)
    assert counts[0] == counts[1] and counts[0] >= 1


def test_each_try_is_recorded_with_its_model_and_how_it_ended(client, auth, db):
    """Acceptance: A child that runs for 15 minutes is stopped, and that try is recorded with
    its model and how it ended (the server half: the record)."""
    key = {"X-API-Key": _key(client, auth)}
    _, wait = _pair(db)
    wait.decision = {**wait.decision, "asked_by": "GRPH-A7", "asker_model": "opus"}
    db.add(Agent(id="GRPH-A7", project_id="core", number=7, capabilities={"model": "opus"}))
    db.commit()
    waits.hand_to_person(db, wait)
    r = client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "timed_out",
        "detail": "stopped at its 15 min time limit"})
    assert r.status_code == 201, r.text
    t = r.json()["try"]
    assert (t["n"], t["model"], t["asker_model"], t["same_model"], t["ended"]) == (
        1, "opus", "opus", True, "timed_out")
    assert r.json()["left_to_person"] is None
    db.refresh(wait)
    assert wait.decision["arbiter_tries"][0]["detail"] == "stopped at its 15 min time limit"
    # Whether it recommended is read from the rulings table, never taken on the watcher's word.
    lie = client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "recommended"})
    assert lie.status_code == 422
    exited = client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "exited"}).json()
    assert (exited["try"]["ended"], exited["try"]["recommended"]) == ("no_recommendation", False)
    assert "left to the person" in exited["left_to_person"]["reason"]


def test_after_two_tries_without_a_recommendation_no_third_and_why(client, auth, db):
    """Acceptance: After two children end without a recommendation, no third is started and
    the reason is recorded."""
    key = {"X-API-Key": _key(client, auth)}
    _arbiter_on(client, auth)
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    for ended in ("exited", "timed_out"):
        out = client.post("/api/projects/core/arbiter/tries", headers=key, json={
            "wait": wait.key, "model": "sonnet", "ended": ended}).json()
    assert out["try"]["n"] == 2
    assert "left to the person" in out["left_to_person"]["reason"]
    assert client.get("/api/projects/core/arbiter", headers=key).json()["wanted"] == []
    db.refresh(wait)
    assert wait.decision["arbiter_left_to_person"]["reason"] == out["left_to_person"]["reason"]
    # The question edited is a new version: the arbiter may try again on it.
    wait.decision = {**wait.decision, "question": "Which store, now?"}
    db.commit()
    again = client.get("/api/projects/core/arbiter", headers=key).json()["wanted"]
    assert [w["id"] for w in again] == [wait.key] and again[0]["tries"] == []


def test_a_key_outside_the_project_cannot_read_or_record(client, auth, db):
    other = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "w", "project_id": other,
                                             "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    _, wait = _pair(db)
    assert client.get("/api/projects/core/arbiter",
                      headers={"X-API-Key": key}).status_code == 404
    assert client.post("/api/projects/core/arbiter/tries", headers={"X-API-Key": key},
                       json={"wait": wait.key, "ended": "timed_out"}).status_code == 404


def _rpc(client, key, tool, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_the_whole_start_through_gbfleet_with_the_real_refusals(client, auth, db, tmp_path,
                                                               monkeypatch):
    """The `ruling-wanted` watcher's start, through the real gbfleet client and watcher against
    this app (planner note, GRPH-3110): the watcher's own key reads the switch, mints the seat
    and the key limited to the question, and records the try; the child's key registers and
    recommends, and is refused on everything `gbfleet up` would need — so the child is a bare
    run and the watcher's key never reaches it.

    Acceptance: The child's environment holds the key limited to its question and not the
    watcher's key."""
    import json as _json
    import os
    import sys
    from pathlib import Path

    import httpx

    src = Path(__file__).resolve().parents[2] / "fleet" / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from gbfleet import watcher
    from gbfleet.client import Graphban

    if watcher._start_token(os.getpid()) is None:  # a runner with no `ps` and no /proc
        monkeypatch.setattr(watcher, "_start_token",
                            lambda pid: f"fake-{pid}" if watcher._alive(pid) else None)
    paths: list[str] = []

    class _Bridge(httpx.BaseTransport):
        def handle_request(self, request):
            paths.append(request.url.path)
            headers = {k: v for k, v in request.headers.items()
                       if k.lower() not in {"host", "content-length"}}
            sent = client.request(request.method, request.url.path, content=request.content,
                                  headers=headers)
            return httpx.Response(sent.status_code, content=sent.content, headers={
                "content-type": sent.headers.get("content-type", "application/json")})

    watcher_key = client.post("/api/api-keys", json={
        "name": "watcher", "project_id": "core", "scopes": ["read", "write", "gate"]},
        headers=auth).json()["plaintext"]
    asker = _rpc(client, watcher_key, "register_agent",
                 {"label": "asker", "role_hint": "worker", "branch": "gb/x",
                  "capabilities": {"vendor": "anthropic", "model": "opus"}})[
        "structuredContent"]["agent_id"]
    wait_id = _rpc(client, watcher_key, "create_item", {
        "title": "Which store?", "agent_id": asker, "issue": "an issue", "question": "Which store?",
        "options": ["redis", "postgres"]})["structuredContent"]["id"]
    from app.models import Item
    wait = db.get(Item, wait_id) or db.query(Item).filter(Item.key == wait_id).one()
    waits.hand_to_person(db, wait)
    _arbiter_on(client, auth)

    gb = Graphban(base_url="http://testserver", api_key=watcher_key,
                  allowed=watcher.WATCHER_TOOLS, project_id="core", transport=_Bridge())
    view = watcher.ArbiterServerView(gb, project="core")
    minter = watcher.Minter(gb, label="gbfleet until --on ruling-wanted")
    keys: list[str] = []

    def start(wait_ref, n, version):
        code, seat_id = minter.arbiter_seat(wait_ref)
        key = gb.mint_arbiter_key(seat=seat_id, question=wait_ref,
                                  wave=f"{watcher.wave_tag(watcher.RULING_WANTED)}{wait_ref}")
        keys.append(key)
        # The child's own calls, on the question's key only.
        me = _rpc(client, key, "register_agent", {
            "label": "arbiter", "enrolment_code": code,
            "capabilities": {"vendor": "anthropic", "model": "opus"}})["structuredContent"][
            "agent_id"]
        rec = _rpc(client, key, "recommend_ruling", {
            "wait": wait_ref, "agent_id": me, "option": "postgres",
            "reason": "one store to run", "nothing_recorded": True})
        assert not rec.get("isError"), rec
        for tool in ("fleet_status", "propose_allocation"):
            assert "keys.arbiter_limited" in str(_rpc(client, key, tool, {}))
        for method, path in (("GET", "/api/projects/core/arbiter"),
                             ("POST", "/api/projects/core/arbiter/tries"),
                             ("POST", "/api/fleet/observations"),
                             ("POST", "/api/fleet/attempts")):
            r = client.request(method, path, json={"wait": wait_ref, "ended": "exited"},
                               headers={"X-API-Key": key})
            assert r.status_code == 403 and "keys.arbiter_limited" in r.text, (path, r.text)
        dump = tmp_path / "env.json"
        return watcher.spawn_arbiter(
            [sys.executable, "-c", "import json, os, sys; json.dump({'env': dict(os.environ), "
             f"'argv': sys.argv}}, open({str(dump)!r}, 'w'))"],
            tmp_path, wait_ref, code=code, seat_id="", key=key, server="http://testserver",
            watcher_key=watcher_key, model="opus", n=n, question_version=version)

    procs = []
    out = watcher.cycle_rulings(view, directory=tmp_path, log=lambda s: None,
                                start=lambda w, n, v, **_: procs.append(start(w, n, v)))
    assert out == [wait.key] and len(keys) == 1 and keys[0] != watcher_key
    procs[0].wait(timeout=20)
    seen = _json.loads((tmp_path / "env.json").read_text())
    assert seen["env"]["GRAPHBAN_API_KEY"] == keys[0]
    assert not [k for k, v in seen["env"].items() if watcher_key in v]
    assert not [a for a in seen["argv"] if watcher_key in a]
    # The next cycle records the try with the watcher's key; the server reads it recommended,
    # and nothing more is wanted.
    assert watcher.cycle_rulings(view, directory=tmp_path, log=lambda s: None,
                                 start=lambda w, n, v, **_: pytest.fail("no second child")) == []
    db.refresh(wait)
    [tried] = wait.decision["arbiter_tries"]
    assert (tried["ended"], tried["model"], tried["asker_model"], tried["same_model"]) == (
        "recommended", "opus", "opus", True)
    assert tried["question_version"] == rulings.question_version(wait)
    assert set(paths) <= {"/api/mcp", "/api/projects/core/arbiter",
                          "/api/projects/core/arbiter/tries", "/api/fleet/keys"}, paths


# ---- bounce of GRPH-3110: a try never erases an answer, and counts on its own version ---------


def test_a_try_recorded_after_an_answer_from_another_session_keeps_the_answer(client, auth, db):
    """record_try re-reads the wait under a lock: an answer a second session committed after
    this session read the wait is kept, and the question does not end up done with no answer."""
    from app.models import Item

    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    assert "answer" not in wait.decision  # this session now holds the unanswered decision
    other = SessionLocal()
    try:
        waits.answer_wait(other, wait.key, choice="postgres")
    finally:
        other.close()
    rulings.record_try(db, "core", wait.key, model="opus", ended="timed_out")
    fresh = SessionLocal()
    try:
        row = fresh.get(Item, wait.id)
        assert row.decision["answer"]["choice"] == "postgres"
        assert [t["ended"] for t in row.decision["arbiter_tries"]] == ["timed_out"]
    finally:
        fresh.close()


def test_an_answer_recorded_after_a_try_from_another_session_keeps_the_try(client, auth, db):
    """answer_wait writes from the row it re-reads under a lock, not from its earlier read: a
    try a second session recorded meanwhile is kept beside the answer."""
    from app.models import Item

    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    assert "arbiter_tries" not in wait.decision
    other = SessionLocal()
    try:
        rulings.record_try(other, "core", wait.key, model="opus", ended="timed_out")
    finally:
        other.close()
    waits.answer_wait(db, wait.key, choice="redis")
    fresh = SessionLocal()
    try:
        row = fresh.get(Item, wait.id)
        assert row.decision["answer"]["choice"] == "redis"
        assert [t["ended"] for t in row.decision["arbiter_tries"]] == ["timed_out"]
    finally:
        fresh.close()


def test_an_answer_already_recorded_by_another_session_refuses_a_second(client, auth, db):
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    assert "answer" not in wait.decision
    other = SessionLocal()
    try:
        waits.answer_wait(other, wait.key, choice="postgres")
    finally:
        other.close()
    with pytest.raises(waits.ActionRefused):
        waits.answer_wait(db, wait.key, choice="redis")


def test_a_try_counts_on_the_version_the_child_ran_on(client, auth, db):
    """The question edited while the child ran: the try counts on the version it was started
    for, so the new version keeps both its tries, and a recommendation made on the old one is
    recorded as `recommended`, not `no_recommendation`."""
    key = {"X-API-Key": _key(client, auth)}
    _arbiter_on(client, auth)
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    first = client.get("/api/projects/core/arbiter", headers=key).json()["wanted"][0]
    old = first["question_version"]
    db.add(Agent(id="GRPH-A9", project_id="core", number=9, capabilities={"model": "opus"}))
    db.commit()
    rulings.recommend(db, wait.key, agent="GRPH-A9", option="postgres", reason="one store",
                      nothing_recorded=True)
    db.refresh(wait)
    wait.decision = {**wait.decision, "question": "Which store, now?"}
    db.commit()
    out = client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "exited",
        "question_version": old}).json()
    assert (out["try"]["question_version"], out["try"]["ended"]) == (old, "recommended")
    again = client.get("/api/projects/core/arbiter", headers=key).json()["wanted"]
    assert [w["id"] for w in again] == [wait.key] and again[0]["tries"] == []
    assert again[0]["question_version"] != old


def test_two_empty_tries_on_an_old_version_leave_only_that_version_to_the_person(
        client, auth, db):
    key = {"X-API-Key": _key(client, auth)}
    _arbiter_on(client, auth)
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    old = client.get("/api/projects/core/arbiter", headers=key).json()["wanted"][0][
        "question_version"]
    client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "timed_out", "question_version": old})
    db.refresh(wait)
    wait.decision = {**wait.decision, "options": ["redis", "postgres", "sqlite"]}
    db.commit()
    out = client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "exited", "question_version": old}).json()
    assert out["try"]["n"] == 2
    assert out["left_to_person"]["question_version"] == old
    again = client.get("/api/projects/core/arbiter", headers=key).json()["wanted"]
    assert [w["id"] for w in again] == [wait.key] and again[0]["tries"] == []


def test_the_default_arbiter_grant_is_exactly_the_arbiter_keys_tools():
    """The default child is granted the Graphban tools its key may call, no more and no fewer
    (bounce of GRPH-3110: a headless child with no grant is refused every call)."""
    import sys
    from pathlib import Path

    from app.security import authz

    src = Path(__file__).resolve().parents[2] / "fleet" / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from gbfleet import watcher

    assert set(watcher.ARBITER_GRAPHBAN_TOOLS) == set(authz.ARBITER_KEY_TOOLS)


# ---- the person's answer (GRPH-3111, P153 "The person's answer") ------------------------------


def _rec(db, wait, *, option="postgres", answer_first=False, monkeypatch=None, **kw):
    if monkeypatch is not None:
        monkeypatch.setattr(rulings, "_draw_answer_first", lambda: answer_first)
    return rulings.recommend(db, wait.id, agent="GRPH-A9", option=option,
                             reason="one store to run", nothing_recorded=True, **kw)["ruling"]


def _answer(client, auth, wait, **body):
    return client.post(f"/api/items/{wait.key}/answer", json=body, headers=auth)


def test_accepting_records_the_recommended_answer_as_the_persons_own_and_releases_the_item(
        client, auth, db):
    """Accepting records the recommended answer as the person's answer, names the recommendation, and releases the item that waited."""
    original, wait = _pair(db)
    r = _rec(db, wait)
    res = _answer(client, auth, wait, accept_ruling=r["id"], question_version=r["question_version"])
    assert res.status_code == 200, res.text
    db.expire_all()
    wait = db.get(Item, wait.id)
    answer = wait.decision["answer"]
    assert answer["choice"] == "postgres" and "agent" not in answer["by"]
    assert answer["by"]["user"]
    assert answer["recommendation"] == {"id": r["id"], "question_version": r["question_version"]}
    assert wait.status == "done"
    assert db.get(Item, original.id).status != "blocked"
    row = db.get(Ruling, r["id"])
    assert row.outcome == "accepted" and row.settled_at is not None


def test_an_api_keys_attempt_to_accept_is_refused(client, auth, db):
    """An API key's attempt to accept a recommendation is refused."""
    _, wait = _pair(db)
    r = _rec(db, wait)
    key = _key(client, auth)
    res = client.post(f"/api/items/{wait.key}/answer", json={"accept_ruling": r["id"]},
                      headers={"X-API-Key": key})
    assert res.status_code in (401, 403), res.text
    with pytest.raises(rulings.AcceptNeedsPerson):
        waits.answer_wait(db, wait.key, agent="GRPH-A5", accept_ruling=r["id"],
                          source={"kind": "session", "quote": "accept it"})
    db.expire_all()
    assert db.get(Item, wait.id).status == "blocked" and db.get(Ruling, r["id"]).outcome == ""


def test_a_different_answer_is_recorded_and_the_outcome_is_answered_differently(client, auth, db):
    """A different answer is recorded, and the recommendation's outcome is stored as answered differently."""
    _, wait = _pair(db)
    r = _rec(db, wait)
    res = _answer(client, auth, wait, option="redis")
    assert res.status_code == 200, res.text
    db.expire_all()
    assert db.get(Item, wait.id).decision["answer"]["choice"] == "redis"
    assert db.get(Ruling, r["id"]).outcome == "answered_differently"


def test_an_answer_an_agent_passes_on_from_a_session_is_stored_as_passed_on(client, auth, db):
    """An answer that an agent passes on from a session is stored as passed on."""
    _, wait = _pair(db)
    r = _rec(db, wait)
    waits.answer_wait(db, wait.key, choice="postgres", agent="GRPH-A5",
                      source={"kind": "session", "quote": "the owner said postgres"})
    assert db.get(Ruling, r["id"]).outcome == "passed_on"
    assert db.get(Ruling, r["id"]).outcome not in ("accepted", "answered_differently")


def test_accept_is_refused_when_the_question_changed_after_the_page_loaded(client, auth, db):
    """When the question changes after the page loads, Accept is refused and the page shows the new version."""
    _, wait = _pair(db)
    r = _rec(db, wait)
    waits.set_decision(wait, "Which store, really?", ["redis", "postgres", "sqlite"])
    db.commit()
    res = _answer(client, auth, wait, accept_ruling=r["id"], question_version=r["question_version"])
    assert res.status_code == 409, res.text
    new = rulings.question_version(db.get(Item, wait.id))
    assert new != r["question_version"]
    assert res.json()["rule_id"] == "ruling.accept_current_version"
    db.expire_all()
    assert db.get(Item, wait.id).status == "blocked" and db.get(Ruling, r["id"]).outcome == ""
    # The page on the new version: the fresh recommendation is acceptable, the old page's is not.
    fresh = _rec(db, wait, option="sqlite")
    stale = _answer(client, auth, wait, accept_ruling=fresh["id"],
                    question_version=r["question_version"])
    assert stale.status_code == 409
    ok = _answer(client, auth, wait, accept_ruling=fresh["id"], question_version=new)
    assert ok.status_code == 200, ok.text


def test_an_answer_first_recommendation_is_read_by_nobody_until_the_person_answers(
        client, auth, db, monkeypatch):
    """For a question chosen to be answered first, no read returns the recommendation's text before the person answers, and the page shows it afterwards."""
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: True)
    out = rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="SECRETREASON",
                            nothing_recorded=True)
    assert out["ruling"]["answer_first"] is True and out["ruling"].get("hidden") is True
    seen = [out, _mcp(client, auth, "get_item_details", {"id": wait.key}),
            client.get("/api/projects/core/triage", headers=auth).json(),
            rulings.for_item(db, db.get(Item, wait.id))]
    for read in seen:
        blob = str(read)
        assert "SECRETREASON" not in blob and "'option': 'postgres'" not in blob, blob
    feed = [r for r in seen[2]["rows"] if r["id"] == wait.key][0]["decision"]
    assert feed["rulings"][0]["hidden"] is True
    # The arbiter's own second call is refused, and reveals nothing either.
    again = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "redis", "reason": "r", "nothing_recorded": True,
        "agent_id": "GRPH-A8"})["result"]
    assert "SECRETREASON" not in str(again)
    # A hidden recommendation cannot be accepted unread.
    assert _answer(client, auth, wait, accept_ruling=out["ruling"]["id"]).status_code == 422
    assert _answer(client, auth, wait, option="redis").status_code == 200
    db.expire_all()
    shown = rulings.for_item(db, db.get(Item, wait.id))[0]
    assert shown["reason"] == "SECRETREASON"
    assert shown["outcome"] == "answered_differently" and shown["hidden"] is False
    feed = client.get("/api/projects/core/triage", headers=auth).json()["rows"]
    done = [r for r in feed if r["kind"] == "answered" and r["id"] == wait.key][0]
    assert done["rulings"][0]["option"] == "postgres"


def test_answer_first_asks_whether_the_answers_say_the_same_when_not_both_options(
        client, auth, db, monkeypatch):
    """When the two answers are not both one of the question's options, the page asks the person whether they say the same."""
    _, wait = _pair(db)
    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: True)
    r = rulings.recommend(db, wait.id, agent="GRPH-A9", text="use the boring database",
                          reason="r", nothing_recorded=True)["ruling"]
    res = _answer(client, auth, wait, option="postgres")
    assert res.status_code == 422 and "say whether they mean the same" in res.text
    db.expire_all()
    assert db.get(Item, wait.id).status == "blocked" and "answer" not in db.get(Item, wait.id).decision
    assert db.get(Ruling, r["id"]).outcome == ""
    ok = _answer(client, auth, wait, option="postgres", says_same=True)
    assert ok.status_code == 200, ok.text
    db.expire_all()
    assert db.get(Ruling, r["id"]).outcome == "accepted"


def _free_text_wait(db):
    original = items_svc.create_item(db, project_id="core", title="feature", status="in_progress")
    original.claimed_by, original.claimed_at = "GRPH-A1", utcnow()
    wait = items_svc.create_item(db, project_id="core", title="how?", status="blocked",
                                 question="How should we do it?")
    links_svc.create_link(db, a=original.id, b=wait.id, type_="dependency", project_id="core")
    items_svc.update_item(db, original.id, status="blocked")
    return wait


@pytest.mark.parametrize("answer_first", [False, True])
def test_the_same_free_text_as_an_ordinary_answer_is_an_agreement(
        client, auth, db, monkeypatch, answer_first):
    """Answering a free-text question with exactly the recommended text counts as accepted."""
    wait = _free_text_wait(db)
    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: answer_first)
    r = rulings.recommend(db, wait.id, agent="GRPH-A9", text="use the boring database",
                          reason="r", nothing_recorded=True)["ruling"]
    res = _answer(client, auth, wait, text="use the boring database")
    assert res.status_code == 200, res.text
    db.expire_all()
    assert db.get(Ruling, r["id"]).outcome == "accepted"


def test_different_free_text_is_answered_differently(client, auth, db, monkeypatch):
    """Answering a free-text question with other text counts as answered differently."""
    wait = _free_text_wait(db)
    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: False)
    r = rulings.recommend(db, wait.id, agent="GRPH-A9", text="use the boring database",
                          reason="r", nothing_recorded=True)["ruling"]
    res = _answer(client, auth, wait, text="use something exciting")
    assert res.status_code == 200, res.text
    db.expire_all()
    assert db.get(Ruling, r["id"]).outcome == "answered_differently"


def test_answer_first_compares_two_option_answers_itself(client, auth, db, monkeypatch):
    _, wait = _pair(db)
    r = _rec(db, wait, answer_first=True, monkeypatch=monkeypatch)
    assert _answer(client, auth, wait, option="postgres").status_code == 200
    db.expire_all()
    assert db.get(Ruling, r["id"]).outcome == "accepted"


def test_the_page_says_when_the_arbiter_and_the_asker_used_the_same_model(client, auth, db):
    """The page says when the arbiter and the agent that asked used the same model."""
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    db.add(Agent(id="GRPH-A1", project_id="core", number=1, capabilities={"model": "opus"}))
    wait.decision = {**wait.decision, "asked_by": "GRPH-A1", "asker_model": "opus"}
    db.commit()
    rulings.record_try(db, "core", wait.key, model="opus", ended="timed_out")
    rulings.record_try(db, "core", wait.key, model="opus", ended="timed_out")
    row = [r for r in client.get("/api/projects/core/triage", headers=auth).json()["rows"]
           if r["id"] == wait.key][0]["decision"]
    assert [t["same_model"] for t in row["arbiter_tries"]] == [True, True]
    assert row["arbiter_left_to_person"]["question_version"] == row["question_version"]
    # An edit makes the earlier tries and the reason belong to another version: not shown.
    waits.set_decision(db.get(Item, wait.id), "Which store, really?", ["redis", "postgres"])
    db.commit()
    row = [r for r in client.get("/api/projects/core/triage", headers=auth).json()["rows"]
           if r["id"] == wait.key][0]["decision"]
    assert row["arbiter_tries"] == [] and row["arbiter_left_to_person"] is None


# ---- rework of GRPH-3111 -----------------------------------------------------------------------


def test_undoing_an_answer_unsettles_its_recommendation_and_a_new_answer_settles_it_again(
        client, auth, db):
    """Accept, undo, answer again: the outcome follows the answer that stands."""
    _, wait = _pair(db)
    r = _rec(db, wait)
    assert _answer(client, auth, wait, accept_ruling=r["id"]).status_code == 200
    assert db.get(Ruling, r["id"]).outcome == "accepted"
    undo = client.post(f"/api/items/{wait.key}/undo", headers=auth)
    assert undo.status_code == 200, undo.text
    db.expire_all()
    row = db.get(Ruling, r["id"])
    assert row.outcome == "" and row.settled_at is None
    assert _answer(client, auth, wait, option="redis").status_code == 200
    db.expire_all()
    assert db.get(Ruling, r["id"]).outcome == "answered_differently"


def test_undoing_an_answer_first_answer_shows_the_text_and_does_not_count_the_next_as_unseen(
        client, auth, db, monkeypatch):
    _, wait = _pair(db)
    r = _rec(db, wait, answer_first=True, monkeypatch=monkeypatch)
    assert _answer(client, auth, wait, option="redis").status_code == 200
    assert client.post(f"/api/items/{wait.key}/undo", headers=auth).status_code == 200
    db.expire_all()
    row = db.get(Ruling, r["id"])
    assert (row.outcome, row.answer_first) == ("", False)
    shown = rulings.for_item(db, db.get(Item, wait.id))[0]
    assert shown["hidden"] is False and shown["option"] == "postgres"


def test_undoing_another_blocker_action_changes_no_ruling_and_other_versions_stay(
        client, auth, db):
    _, wait = _pair(db)
    old = _rec(db, wait)
    waits.set_decision(wait, "Which store, really?", ["mysql", "sqlite"])
    db.commit()
    new = _rec(db, wait, option="mysql")
    assert _answer(client, auth, wait, option="sqlite").status_code == 200
    db.expire_all()
    assert db.get(Ruling, old["id"]).outcome == ""
    assert db.get(Ruling, new["id"]).outcome == "answered_differently"
    client.post(f"/api/items/{wait.key}/undo", headers=auth)
    db.expire_all()
    assert db.get(Ruling, old["id"]).outcome == ""
    assert db.get(Ruling, new["id"]).outcome == ""


def test_an_answered_row_carries_only_the_recommendation_on_the_answered_version(
        client, auth, db):
    _, wait = _pair(db)
    _rec(db, wait, option="redis")
    waits.set_decision(wait, "Which store?", ["mysql", "sqlite"])
    db.commit()
    assert _answer(client, auth, wait, option="mysql").status_code == 200
    rows = client.get("/api/projects/core/triage", headers=auth).json()["rows"]
    done = [r for r in rows if r["kind"] == "answered" and r["id"] == wait.key][0]
    assert done["rulings"] == []


# ---- the app's purpose (GRPH-3156) -----------------------------------------------------------


def _preamble(db, body="## Purpose\nA tracker for agent fleets.", project="core"):
    from app.services import design_sets

    return design_sets.put_preamble(db, project, body, None, created_by="user:test")[
        "preamble_version"]


def test_a_recommendation_stores_the_preamble_version_in_force_and_keeps_it(db):
    """A recommendation stores the version of the preamble in force when it was made, and keeps it after the preamble changes."""
    _, none_wait = _pair(db)
    assert _rec(db, none_wait)["preamble_version"] == 0
    v1 = _preamble(db)
    _, wait = _pair(db)
    r = _rec(db, wait)
    assert r["preamble_version"] == v1 and r["no_preamble"] == "" and r["purpose_conflict"] == ""
    v2 = _preamble(db, "## Purpose\nSomething else entirely.")
    assert v2 != v1
    db.expire_all()
    [kept] = rulings.for_item(db, db.get(Item, wait.id))
    assert kept["preamble_version"] == v1
    [none_kept] = rulings.for_item(db, db.get(Item, none_wait.id))
    assert none_kept["preamble_version"] == 0 and none_kept["no_preamble"] == rulings.NO_PREAMBLE


def test_a_purpose_conflict_is_stored_and_refused_without_a_preamble_or_on_a_decline(db):
    """A `purpose_conflict` is stored with the recommendation, and is refused by a named rule when the project has no preamble or the kind is decline."""
    _, wait = _pair(db)
    with pytest.raises(rulings.PurposeConflictRefused, match="no preamble"):
        _rec(db, wait, purpose_conflict="pulls against the app")
    _preamble(db)
    with pytest.raises(rulings.PurposeConflictRefused, match="decline"):
        rulings.recommend(db, wait.id, agent="GRPH-A9", kind="decline", reason="person's",
                          purpose_conflict="pulls against the app")
    r = _rec(db, wait, purpose_conflict="  It widens scope past what the app is for.  ")
    assert r["purpose_conflict"] == "It widens scope past what the app is for."
    assert db.get(Ruling, r["id"]).purpose_conflict == r["purpose_conflict"]


def test_the_preamble_is_refused_as_a_source_kind(db):
    """The preamble is refused as a source kind."""
    _preamble(db)
    _, wait = _pair(db)
    assert "preamble" not in waits.SOURCE_KINDS
    with pytest.raises(rulings.SourceRefused):
        rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                          sources=[{"kind": "preamble", "ref": "1", "quote": "a tracker"}])


def test_a_ruling_made_before_this_change_says_neither(db):
    _, wait = _pair(db)
    row = db.get(Ruling, _rec(db, wait)["id"])
    row.preamble_version = None
    db.commit()
    [shown] = rulings.for_item(db, db.get(Item, wait.id))
    assert shown["preamble_version"] is None
    assert shown["no_preamble"] == "" and shown["purpose_conflict"] == ""


def test_an_answer_first_conflict_is_read_by_nobody_until_the_person_answers(
        client, auth, db, monkeypatch):
    """On a question to be answered first, no reply and no page shows the conflict before the person has answered."""
    _preamble(db)
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    out = _rec(db, wait, answer_first=True, monkeypatch=monkeypatch,
               purpose_conflict="SECRETCONFLICT")
    seen = [out, _mcp(client, auth, "get_item_details", {"id": wait.key}),
            client.get("/api/projects/core/triage", headers=auth).json(),
            rulings.for_item(db, db.get(Item, wait.id))]
    for read in seen:
        assert "SECRETCONFLICT" not in str(read)
        assert "purpose_conflict" not in str(read)
    assert _answer(client, auth, wait, option="redis").status_code == 200
    db.expire_all()
    assert rulings.for_item(db, db.get(Item, wait.id))[0]["purpose_conflict"] == "SECRETCONFLICT"


def test_mcp_purpose_conflict_names_its_rule(client, auth, db):
    _, wait = _pair(db)
    bad = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "redis", "reason": "r", "nothing_recorded": True,
        "purpose_conflict": "against it"})
    assert "ruling.purpose_conflict_needs_preamble" in str(bad)
    _preamble(db)
    ok = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "redis", "reason": "r", "nothing_recorded": True,
        "purpose_conflict": "against it"})["result"]
    assert not ok.get("isError"), ok
    assert ok["structuredContent"]["ruling"]["purpose_conflict"] == "against it"


# ---- industry standards (GRPH-3200) ----------------------------------------------------------

STD = {"title": "OWASP Password Storage Cheat Sheet",
       "url": "https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html",
       "applies": "It recommends a slow salted hash, which only the postgres option keeps."}


def _standards_on(db, on=True):
    from app.models import Project

    db.get(Project, "core").arbiter_standards = on
    db.commit()


def test_the_standards_switch_is_off_by_default_and_a_key_cannot_change_it(client, auth, db):
    """An API key is refused when it tries to change the switch, and a project owner or admin can change it from the Triage page."""
    from app.models import Project

    seen = client.get("/api/projects/core/arbiter", headers=auth).json()
    assert seen["standards"] is False
    key = _key(client, auth)
    for headers in ({"X-API-Key": key}, {"Authorization": f"Bearer {key}"}):
        r = client.put("/api/projects/core/arbiter", json={"standards": True}, headers=headers)
        assert r.status_code == 403 and "project.arbiter_person_only" in r.text
    member = _member(client, db, uid="u_std_member")
    r = client.put("/api/projects/core/arbiter", json={"standards": True}, headers=member)
    assert r.status_code == 403 and "project.arbiter_person_only" in r.text
    db.expire_all()
    assert db.get(Project, "core").arbiter_standards is False
    r = client.put("/api/projects/core/arbiter", json={"standards": True}, headers=auth)
    assert r.status_code == 200, r.text
    assert (r.json()["standards"], r.json()["on"]) == (True, False)  # `on` left as it was
    assert client.get("/api/projects/core/arbiter",
                      headers={"X-API-Key": key}).json()["standards"] is True
    assert client.put("/api/projects/core/arbiter", json={}, headers=auth).status_code == 422
    off = client.put("/api/projects/core/arbiter", json={"standards": False}, headers=auth)
    assert off.json()["standards"] is False


def test_a_recommendation_with_standards_stores_and_shows_them(client, auth, db, monkeypatch):
    """A recommendation with `standards` stores them, and the Triage page shows each title, link and line; one with `standards_searched` and no standards shows that no clear standard was found."""
    _standards_on(db)
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    r = _rec(db, wait, answer_first=False, monkeypatch=monkeypatch, standards=[STD])
    assert r["standards"] == [STD] and r["standards_searched"] is True
    assert r["standards_note"] == rulings.STANDARDS_NOTE and r["no_standard_found"] == ""
    assert r["nothing_recorded"] == rulings.NOTHING_RECORDED  # still nothing recorded
    feed = client.get("/api/projects/core/triage", headers=auth).json()["rows"]
    [row] = [x for x in feed if x["id"] == wait.key]
    assert row["decision"]["rulings"][0]["standards"] == [STD]
    _, other = _pair(db)
    none = _rec(db, other, monkeypatch=monkeypatch, standards_searched=True)
    assert (none["standards"], none["standards_searched"]) == ([], True)
    assert none["no_standard_found"] == rulings.NO_STANDARD_FOUND
    _, third = _pair(db)
    plain = _rec(db, third, monkeypatch=monkeypatch)
    assert (plain["standards_searched"], plain["no_standard_found"]) == (False, "")


@pytest.mark.parametrize("bad", [
    [{**STD, "url": "http://owasp.org/x"}],
    [{**STD, "url": "javascript:alert(1)"}],
    [{**STD, "url": "https:///nohost"}],
    [{**STD, "applies": ""}],
    [{**STD, "title": "t" * (rulings.STANDARD_TITLE_MAX + 1)}],
    [STD] * (rulings.MAX_STANDARDS + 1),
    "https://owasp.org",
])
def test_a_malformed_standard_is_refused_and_nothing_stored(db, bad):
    """`standards` with a URL that is not https, or sent while the switch is off, is refused by a named rule and nothing is stored."""
    _standards_on(db)
    _, wait = _pair(db)
    with pytest.raises(rulings.StandardsRefused):
        rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                          nothing_recorded=True, standards=bad)
    assert db.query(Ruling).filter(Ruling.item_id == wait.id).count() == 0


def test_standards_sent_while_the_switch_is_off_are_refused_by_name(client, auth, db):
    """`standards` with a URL that is not https, or sent while the switch is off, is refused by a named rule and nothing is stored."""
    _, wait = _pair(db)
    for extra in ({"standards": [STD]}, {"standards_searched": True},
                  {"standards": [{**STD, "url": "http://x.org"}]}):
        bad = _mcp(client, auth, "recommend_ruling", {
            "wait": wait.key, "option": "redis", "reason": "r", "nothing_recorded": True,
            **extra})
        assert "ruling.standards_need_switch" in str(bad), bad
    assert db.query(Ruling).filter(Ruling.item_id == wait.id).count() == 0
    _standards_on(db)
    bad = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "redis", "reason": "r", "nothing_recorded": True,
        "standards": [{**STD, "url": "http://owasp.org"}]})
    assert "ruling.standards_need_switch" in str(bad)
    assert db.query(Ruling).filter(Ruling.item_id == wait.id).count() == 0
    ok = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "redis", "reason": "r", "nothing_recorded": True,
        "standards": [STD], "standards_searched": True})["result"]
    assert not ok.get("isError"), ok
    assert ok["structuredContent"]["ruling"]["standards"] == [STD]


def test_nothing_recorded_goes_with_standards_and_a_standard_is_no_source(db):
    """`nothing_recorded=true` is accepted together with `standards`, and a standard is refused as a `sources` kind."""
    _standards_on(db)
    _, wait = _pair(db)
    for kind in ("standard", "standards"):
        with pytest.raises(rulings.SourceRefused, match="not a source"):
            rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                              sources=[{"kind": kind, "ref": STD["url"], "quote": "x"}])
    out = rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                            nothing_recorded=True, standards=[STD])["ruling"]
    assert out["sources"] == [] and out["standards"] == [STD]
    assert out["nothing_recorded"] == rulings.NOTHING_RECORDED


def test_answer_first_standards_are_read_by_nobody_until_the_person_answers(
        client, auth, db, monkeypatch):
    """On an answer-first question, no read returns the standards or whether a search was made until the person has answered."""
    _standards_on(db)
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    secret = {**STD, "title": "SECRETSTANDARD"}
    out = _rec(db, wait, answer_first=True, monkeypatch=monkeypatch, standards=[secret])
    _, other = _pair(db)
    waits.hand_to_person(db, other)
    out2 = _rec(db, other, answer_first=True, monkeypatch=monkeypatch, standards_searched=True)
    seen = [out, out2, _mcp(client, auth, "get_item_details", {"id": wait.key}),
            _mcp(client, auth, "get_item_details", {"id": other.key}),
            client.get("/api/projects/core/triage", headers=auth).json(),
            rulings.for_item(db, db.get(Item, wait.id)),
            rulings.for_item(db, db.get(Item, other.id))]
    for read in seen:
        blob = str(read)
        assert "SECRETSTANDARD" not in blob and "standards" not in blob, blob
        assert rulings.NO_STANDARD_FOUND not in blob
    assert _answer(client, auth, wait, option="redis").status_code == 200
    db.expire_all()
    assert rulings.for_item(db, db.get(Item, wait.id))[0]["standards"] == [secret]


def test_the_agreement_numbers_split_searched_from_not_searched(client, auth, db, monkeypatch):
    """The agreement numbers report recommendations that searched separately from those that did not."""
    _standards_on(db)
    _, a = _pair(db)
    ra = _rec(db, a, monkeypatch=monkeypatch, standards=[STD])
    assert _answer(client, auth, a, accept_ruling=ra["id"],
                   question_version=ra["question_version"]).status_code == 200
    _, b = _pair(db)
    _rec(db, b, monkeypatch=monkeypatch, standards_searched=True)
    assert _answer(client, auth, b, option="redis").status_code == 200
    _, c = _pair(db)
    _rec(db, c, monkeypatch=monkeypatch)
    assert _answer(client, auth, c, option="redis").status_code == 200
    got = client.get("/api/projects/core/rulings/summary", headers=auth).json()
    kind = next(k for k in got["kinds"] if k["recommendations"])
    assert kind["searched"] == {"accepted": 1, "answered_differently": 1, "passed_on": 0,
                                "agreement": 0.5}
    assert kind["not_searched"] == {"accepted": 0, "answered_differently": 1, "passed_on": 0,
                                    "agreement": 0.0}


@pytest.mark.parametrize("url", ["https://[::1", "https://owasp.org:99999/x",
                                 "https://user:pw@owasp.org/", "https://owasp.org@evil.example/",
                                 "https://@owasp.org/"])
def test_an_unreadable_url_or_one_with_a_user_part_is_refused_by_name(client, auth, db, url):
    """Bounce of GRPH-3200: a URL `urlsplit` cannot parse, or one carrying a user name or
    password (`https://owasp.org@evil.example/` reads as OWASP and opens another site), is
    refused under `ruling.standards_need_switch` through recommend_ruling, and nothing is stored."""
    _standards_on(db)
    _, wait = _pair(db)
    bad = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "redis", "reason": "r", "nothing_recorded": True,
        "standards": [{**STD, "url": url}]})
    assert "ruling.standards_need_switch" in str(bad), bad
    assert db.query(Ruling).filter(Ruling.item_id == wait.id).count() == 0


def test_the_same_url_twice_is_stored_once_keeping_the_first(client, auth, db):
    """Bounce of GRPH-3200: the first of each URL is kept, so the card never repeats a link."""
    _standards_on(db)
    _, wait = _pair(db)
    other = {"title": "NIST SP 800-63B", "url": "https://pages.nist.gov/800-63-4/sp800-63b.html",
             "applies": "It sets the memorized-secret rules."}
    ok = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "redis", "reason": "r", "nothing_recorded": True,
        "standards": [STD, other, {**STD, "title": "copy", "applies": "again"}]})["result"]
    assert not ok.get("isError"), ok
    assert ok["structuredContent"]["ruling"]["standards"] == [STD, other]
    db.expire_all()
    assert db.query(Ruling).filter(Ruling.item_id == wait.id).one().standards == [STD, other]


def test_a_try_that_never_started_is_shown_to_the_person_with_the_reason(client, auth, db):
    """GRPH-3214. Acceptance: A refused start is shown to the person outside the watcher's log,
    with the reason. One `failed_to_start` try is enough: the Triage row carries why, and no
    other arbiter is wanted for that version of the question."""
    key = {"X-API-Key": _key(client, auth)}
    _arbiter_on(client, auth)
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)

    def row():
        return [r for r in client.get("/api/projects/core/triage", headers=auth).json()["rows"]
                if r["id"] == wait.key][0]["decision"]

    def wanted():
        return [w["id"] for w in
                client.get("/api/projects/core/arbiter", headers=key).json()["wanted"]]
    # The control: a try that started and timed out says nothing yet, and is tried again.
    assert wanted() == [wait.key] and row()["arbiter_left_to_person"] is None
    why = ("the server refused the arbiter's key: a key never out-ranks the key that minted "
           "it (rule keys.fleet_mint_within_asking_key)")
    out = client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "", "ended": "failed_to_start", "detail": why})
    assert out.status_code == 201, out.text
    assert out.json()["try"]["n"] == 1
    reason = row()["arbiter_left_to_person"]["reason"]
    assert reason == f"The arbiter could not start: {why}; it is left to the person"
    assert out.json()["left_to_person"]["reason"] == reason
    assert wanted() == []
    # The question edited is a new version: nothing is said about it, and it is wanted again.
    db.refresh(wait)
    wait.decision = {**wait.decision, "question": "Which store, now?"}
    db.commit()
    assert row()["arbiter_left_to_person"] is None and wanted() == [wait.key]


def test_a_try_that_timed_out_is_still_tried_again(client, auth, db):
    """The control for the test above: only a start that failed is final on the first try."""
    key = {"X-API-Key": _key(client, auth)}
    _arbiter_on(client, auth)
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    out = client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "timed_out"}).json()
    assert out["left_to_person"] is None
    assert [w["id"] for w in
            client.get("/api/projects/core/arbiter", headers=key).json()["wanted"]] == [wait.key]
    # Without a detail the sentence still stands alone.
    assert rulings.record_try(db, "core", wait.key, model="", ended="failed_to_start")[
        "left_to_person"]["reason"] == "The arbiter could not start; it is left to the person"


# ---- GRPH-3347: which model and harness asked and recommended ----------------------------------


def test_a_recommendation_records_the_model_and_harness_the_child_declared(db):
    _, wait = _pair(db)
    db.add(Agent(id="GRPH-A9", project_id="core", number=9,
                 capabilities={"vendor": "anthropic", "model": "opus", "harness": "claude"}))
    db.commit()
    r = rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                          nothing_recorded=True)["ruling"]
    assert (r["model"], r["harness"]) == ("opus", "claude")
    assert r["identity_note"] == ""


def test_the_watchers_launch_fills_a_recommendation_the_child_left_blank(db):
    """Acceptance: a recommendation by an arbiter the watcher started stores the model and
    harness it ran on, even when the child registered without them."""
    _, wait = _pair(db)
    db.add(Agent(id="GRPH-A9", project_id="core", number=9, capabilities={}))
    db.commit()
    r = rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                          nothing_recorded=True)["ruling"]
    assert (r["model"], r["harness"]) == (None, None)
    assert r["identity_note"] == "the model and harness were not recorded"
    # The watcher knows what it launched; the try it records fills the blank row of THAT child.
    out = rulings.record_try(db, "core", wait.key, model="opus", harness="claude", ended="exited",
                             agent_id="GRPH-A9")
    assert (out["try"]["model"], out["try"]["harness"]) == ("opus", "claude")
    [filled] = rulings.for_item(db, db.get(Item, wait.id))
    assert (filled["model"], filled["harness"], filled["identity_note"]) == ("opus", "claude", "")
    row = db.query(Ruling).filter(Ruling.item_id == wait.id).one()
    assert (row.model, row.harness) == ("opus", "claude")


def test_the_watcher_does_not_overwrite_what_the_child_declared(db):
    _, wait = _pair(db)
    db.add(Agent(id="GRPH-A9", project_id="core", number=9,
                 capabilities={"model": "sonnet", "harness": "qwen-code"}))
    db.commit()
    rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                      nothing_recorded=True)
    rulings.record_try(db, "core", wait.key, model="opus", harness="claude", ended="exited",
                       agent_id="GRPH-A9")
    row = db.query(Ruling).filter(Ruling.item_id == wait.id).one()
    assert (row.model, row.harness) == ("sonnet", "qwen-code")


def test_a_question_filed_by_a_registered_agent_snapshots_its_model_and_harness(client, auth, db):
    """Acceptance: a question filed by a registered agent stores which agent asked and, when
    known, its model and harness."""
    key = _key(client, auth)
    asker = _rpc(client, key, "register_agent", {
        "label": "asker", "capabilities": {"vendor": "anthropic", "model": "opus",
                                           "harness": "claude"}})["structuredContent"]["agent_id"]
    wait_id = _rpc(client, key, "create_item", {
        "title": "Which store?", "agent_id": asker, "issue": "an issue", "question": "Which store?",
        "options": ["redis", "postgres"]})["structuredContent"]["id"]
    wait = db.get(Item, wait_id)
    d = waits.decision_dict(wait)
    assert (d["asked_by"], d["asker_model"], d["asker_harness"]) == (asker, "opus", "claude")
    assert d["asker_note"] == ""
    # The REST read carries the same facts, not a second answer.
    rest = client.get(f"/api/items/{wait.key}", headers=auth).json()["decision"]
    assert (rest["asked_by"], rest["asker_model"], rest["asker_harness"]) == (asker, "opus", "claude")
    assert rest["rulings"] == [] and rest["arbiter_tries"] == []


def test_an_asker_that_declared_no_harness_reads_not_recorded(client, auth, db):
    key = _key(client, auth)
    asker = _rpc(client, key, "register_agent", {
        "label": "asker", "capabilities": {"vendor": "anthropic", "model": "opus"}})[
        "structuredContent"]["agent_id"]
    wait_id = _rpc(client, key, "create_item", {
        "title": "q", "agent_id": asker, "issue": "an issue", "question": "Which?"})["structuredContent"]["id"]
    d = waits.decision_dict(db.get(Item, wait_id))
    assert (d["asked_by"], d["asker_model"], d["asker_harness"]) == (asker, "opus", None)
    assert d["asker_note"] == "the asker's harness was not recorded"


def test_reads_say_when_the_asker_or_the_arbiter_was_not_recorded(client, auth, db):
    """Acceptance: item reads and the Triage row return both, and say when one was not recorded;
    existing questions and recommendations read as not recorded."""
    key = {"X-API-Key": _key(client, auth)}
    _arbiter_on(client, auth)
    _, wait = _pair(db)  # filed by a person: no asking agent recorded
    waits.hand_to_person(db, wait)
    # A recommendation made before any model/harness was recorded.
    db.add(Agent(id="GRPH-A9", project_id="core", number=9, capabilities={}))
    db.commit()
    rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                      nothing_recorded=True)
    rulings.record_try(db, "core", wait.key, model="", ended="exited")
    d = waits.decision_dict(db.get(Item, wait.id))
    assert d["asked_by"] is None and d["asker_model"] is None and d["asker_harness"] is None
    assert d["asker_note"] == "the asking agent was not recorded"
    [r] = rulings.for_item(db, db.get(Item, wait.id))
    assert (r["model"], r["harness"]) == (None, None)
    assert r["identity_note"] == "the model and harness were not recorded"
    row = [x for x in client.get("/api/projects/core/triage", headers=auth).json()["rows"]
           if x["id"] == wait.key][0]["decision"]
    assert row["asker_note"] == "the asking agent was not recorded"
    [t] = row["arbiter_tries"]
    assert (t["model"], t["harness"], t["asker_model"], t["asker_harness"]) == (None, None, None, None)
    assert t["same_model"] is None
    assert "not recorded" in t["identity_note"]


def test_same_model_is_true_only_when_both_models_are_known_and_equal(db):
    """Acceptance: same_model is true when both are known and the same; when either is unknown it
    is not reported as different."""
    # Both known and equal -> True; both known and different -> False. Assert the stored entry
    # and the read alike: the reply is normalized, so a check on it alone misses the record.
    for asker_model, arbiter_model, want in (("opus", "opus", True), ("opus", "sonnet", False)):
        _, wait = _pair(db)
        wait.decision = {**wait.decision, "asked_by": "GRPH-A1", "asker_model": asker_model}
        db.commit()
        out = rulings.record_try(db, "core", wait.key, model=arbiter_model, ended="timed_out")
        assert out["try"]["same_model"] is want
        assert db.get(Item, wait.id).decision["arbiter_tries"][-1]["same_model"] is want
    # Askers unknown -> None, never False.
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    out = rulings.record_try(db, "core", wait.key, model="opus", ended="timed_out")
    assert out["try"]["same_model"] is None and out["try"]["asker_model"] is None
    assert db.get(Item, wait.id).decision["arbiter_tries"][-1]["same_model"] is None
    # Arbiter model unknown -> None, never False.
    _, wait = _pair(db)
    wait.decision = {**wait.decision, "asked_by": "GRPH-A1", "asker_model": "opus"}
    db.commit()
    out = rulings.record_try(db, "core", wait.key, model="", ended="timed_out")
    assert out["try"]["same_model"] is None
    assert db.get(Item, wait.id).decision["arbiter_tries"][-1]["same_model"] is None


def test_a_try_stored_before_this_change_reads_an_unknown_asker_as_not_recorded(db):
    """Acceptance: existing tries read as not recorded. A legacy entry wrote same_model false for
    a blank asker; the read recomputes it as None, never as different."""
    _, wait = _pair(db)
    version = rulings.question_version(wait)
    wait.decision = {**wait.decision, "arbiter_tries": [
        {"n": 1, "question_version": version, "model": "opus", "asker_model": "",
         "same_model": False, "ended": "no_recommendation", "recommended": False,
         "detail": "", "at": "2026-12-01T00:00:00+00:00"}]}
    db.commit()
    row = rulings.current_for_person(db, db.get(Item, wait.id))
    [t] = row["arbiter_tries"]
    assert t["same_model"] is None
    assert (t["model"], t["asker_model"], t["harness"], t["asker_harness"]) == (
        "opus", None, None, None)
    assert "asker's model" in t["identity_note"] and "harness" in t["identity_note"]


def test_the_item_read_returns_a_visible_recommendation_identity(client, auth, db, monkeypatch):
    """Bounce: GET /api/items/{key} must return the ruling and arbiter identity, not only the
    asker. A visible recommendation (answer_first=False) carries model and harness."""
    _, wait = _pair(db)
    db.add(Agent(id="GRPH-A9", project_id="core", number=9,
                 capabilities={"vendor": "anthropic", "model": "opus", "harness": "claude"}))
    db.commit()
    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: False)
    rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                      nothing_recorded=True)
    rest = client.get(f"/api/items/{wait.key}", headers=auth).json()["decision"]
    [ruling] = rest["rulings"]
    assert ruling["hidden"] is False and ruling["answer_first"] is False
    assert (ruling["model"], ruling["harness"], ruling["agent_id"]) == ("opus", "claude", "GRPH-A9")
    mcp = items_svc.item_dict(db.get(Item, wait.id))["decision"]
    [again] = mcp["rulings"]
    assert (again["model"], again["harness"]) == ("opus", "claude")


def test_a_timeout_does_not_fill_an_unrelated_recommendation(client, auth, db, monkeypatch):
    """Bounce: a watcher timeout must not stamp its launch model onto a recommendation some
    other agent made. The question version identifies the question, not the author."""
    _, wait = _pair(db)
    db.add(Agent(id="GRPH-A9", project_id="core", number=9, capabilities={}))
    db.commit()
    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: False)
    rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                      nothing_recorded=True)
    rulings.record_try(db, "core", wait.key, model="opus", harness="claude", ended="timed_out")
    row = db.query(Ruling).filter(Ruling.item_id == wait.id).one()
    assert (row.model, row.harness) == ("", "")
    rest = client.get(f"/api/items/{wait.key}", headers=auth).json()["decision"]
    [ruling] = rest["rulings"]
    assert (ruling["model"], ruling["harness"]) == (None, None)
    assert ruling["identity_note"] == "the model and harness were not recorded"
    [tried] = rest["arbiter_tries"]
    assert (tried["model"], tried["harness"], tried["ended"]) == ("opus", "claude", "timed_out")


def test_a_try_without_an_agent_id_fills_only_the_launched_arbiter(client, auth, db, monkeypatch):
    """The watcher may omit agent_id. The server then fills only a recommendation written by
    an agent registered on this question's arbiter key."""
    watcher_key = client.post("/api/api-keys", json={
        "name": "watcher", "project_id": "core", "scopes": ["read", "write", "gate"]},
        headers=auth).json()["plaintext"]
    planner = _rpc(client, watcher_key, "register_agent", {
        "label": "planner", "role_hint": "planner"})["structuredContent"]["agent_id"]
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _arbiter_on(client, auth)
    seat = _rpc(client, watcher_key, "mint_enrolment", {
        "agent_id": planner, "role": "worker", "review_only": True})["structuredContent"]
    minted = client.post("/api/fleet/keys", json={
        "project_id": "core", "role": "worker", "wave": "arbiter-1",
        "arbiter_seat": seat["seat_id"], "question": wait.key},
        headers={"X-API-Key": watcher_key})
    assert minted.status_code == 201, minted.text
    child_key = minted.json()["plaintext"]
    child = _rpc(client, child_key, "register_agent", {
        "label": "arbiter", "enrolment_code": seat["enrolment_code"],
        "capabilities": {}})["structuredContent"]["agent_id"]
    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: False)
    rec = _rpc(client, child_key, "recommend_ruling", {
        "wait": wait.key, "agent_id": child, "option": "postgres",
        "reason": "r", "nothing_recorded": True})
    assert not rec.get("isError"), rec
    rulings.record_try(db, "core", wait.key, model="opus", harness="claude", ended="exited")
    row = db.query(Ruling).filter(Ruling.item_id == wait.id).one()
    assert (row.agent_id, row.model, row.harness) == (child, "opus", "claude")
    rest = client.get(f"/api/items/{wait.key}", headers=auth).json()["decision"]
    [ruling] = rest["rulings"]
    assert (ruling["model"], ruling["harness"], ruling["agent_id"]) == ("opus", "claude", child)


# ---- the arbiter's live status (GRPH-3351) ---------------------------------------------------


def _start(client, key, wait, *, model="opus", harness="claude", version="", seat=""):
    body = {"wait": wait.key, "model": model, "ended": "started", "detail": harness}
    if version:
        body["question_version"] = version
    if seat:
        body["seat"] = seat
    r = client.post("/api/projects/core/arbiter/tries", headers=key, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _working_row(client, auth, wait):
    return [r for r in client.get("/api/projects/core/triage", headers=auth).json()["rows"]
            if r["id"] == wait.key][0]["decision"]["arbiter_working"]


def _item_decision(client, wkey, wait):
    return _rpc(client, wkey, "get_item_details",
                {"id": wait.key})["structuredContent"]["decision"]


def _rest_decision(client, auth, wait):
    response = client.get(f"/api/items/{wait.key}", headers=auth)
    assert response.status_code == 200, response.text
    return response.json()["decision"]


def test_a_start_reads_as_looking_with_the_time_model_and_harness_and_costs_no_try(
        client, auth, db):
    """Acceptance: when the watcher starts an arbiter the question reads as being looked at,
    with the start time, the model and the harness — on the item read and the Triage row — and
    recording the start uses up none of the question's tries."""
    wkey = _key(client, auth)
    key = {"X-API-Key": wkey}
    _arbiter_on(client, auth)
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    version = rulings.question_version(wait)
    out = _start(client, key, wait)
    assert out["try"] is None
    w = out["working"]
    assert (w["question_version"], w["model"], w["harness"]) == (version, "opus", "claude")
    assert w["started_at"] and w["limit_seconds"] == rulings.WORKING_SECONDS
    db.refresh(wait)
    assert not wait.decision.get("arbiter_tries"), "a start costs no try"
    wanted = client.get("/api/projects/core/arbiter", headers=key).json()["wanted"]
    assert [x["id"] for x in wanted] == [wait.key] and wanted[0]["tries"] == []
    row = _working_row(client, auth, wait)
    assert (row["phase"], row["model"], row["harness"]) == ("looking", "opus", "claude")
    assert set(row) == {"question_version", "phase", "started_at", "model", "harness",
                        "limit_seconds"}, "the status carries no recommendation"
    assert _item_decision(client, wkey, wait)["arbiter_working"]["phase"] == "looking"
    assert _rest_decision(client, auth, wait)["arbiter_working"] == row


def test_a_live_arbiter_reporting_writing_turns_the_status_to_writing(client, auth, db):
    """Acceptance: when the arbiter starts writing its recommendation the question reads as
    being written. A status the child stopped renewing reads as looking again, not writing.
    The seat the start named is stored server-side and is on neither read."""
    from datetime import timedelta

    from app.models import ApiKey, User

    wkey = _key(client, auth)
    key = {"X-API-Key": wkey}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _start(client, key, wait, seat="seat_a")
    db.refresh(wait)
    assert wait.decision["arbiter_working"]["seat"] == "seat_a"
    uid = db.query(User).filter(User.email == "alex@ascme-labs.com").one().id
    db.add(ApiKey(id="k_arb", user_id=uid, project_id="core", name="arbiter", prefix="gb_sk_x",
                  hashed_key="x", scopes=["read", "write"], arbiter_question_id=wait.id,
                  arbiter_seat_id="seat_a"))
    db.flush()
    db.add(Agent(id="GRPH-ARB", project_id="core", number=900, api_key_id="k_arb",
                 capabilities={"model": "opus"}, status_text="reading the PRD",
                 status_at=utcnow(), last_seen_at=utcnow()))
    db.commit()
    assert rulings.working_state(db, wait)["phase"] == "looking", "not every status is writing"
    agent = db.get(Agent, "GRPH-ARB")
    agent.status_text = "writing recommendation"
    db.commit()
    assert rulings.working_state(db, wait)["phase"] == "writing"
    row = _working_row(client, auth, wait)
    assert row["phase"] == "writing" and "seat" not in row
    read = _item_decision(client, wkey, wait)["arbiter_working"]
    assert read["phase"] == "writing" and "seat" not in read
    agent.status_at = utcnow() - timedelta(seconds=10000)  # the child stopped reporting
    db.commit()
    assert rulings.working_state(db, wait)["phase"] == "looking"


def test_a_start_that_names_no_seat_reads_as_looking_whoever_reports_writing(client, auth, db):
    """Writing is bound to the attempt the start named. A start with no seat names no attempt,
    so an arbiter on the question reporting writing does not turn it to writing: it cannot be
    told from another attempt's child."""
    from app.models import ApiKey, User

    key = {"X-API-Key": _key(client, auth)}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _start(client, key, wait)
    uid = db.query(User).filter(User.email == "alex@ascme-labs.com").one().id
    for kid, seat in (("k_seated", "seat_a"), ("k_bare", None)):
        db.add(ApiKey(id=kid, user_id=uid, project_id="core", name="arbiter", prefix=kid,
                      hashed_key=kid, scopes=["read", "write"], arbiter_question_id=wait.id,
                      arbiter_seat_id=seat))
        db.flush()
        db.add(Agent(id=f"GRPH-{kid}", project_id="core", number=900 + len(kid),
                     api_key_id=kid, capabilities={"model": "opus"},
                     status_text="writing recommendation", status_at=utcnow(),
                     last_seen_at=utcnow()))
    db.commit()
    db.refresh(wait)
    assert rulings.working_state(db, wait)["phase"] == "looking"
    assert _working_row(client, auth, wait)["phase"] == "looking"


def test_the_status_ends_when_the_recommendation_is_saved(client, auth, db):
    """Acceptance: the status ends when the recommendation is saved."""
    key = {"X-API-Key": _key(client, auth)}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _start(client, key, wait)
    db.refresh(wait)
    assert rulings.working_state(db, wait) is not None
    db.add(Agent(id="GRPH-A9", project_id="core", number=9, capabilities={"model": "opus"}))
    db.commit()
    rulings.recommend(db, wait.key, agent="GRPH-A9", option="postgres", reason="one store",
                      nothing_recorded=True)
    db.refresh(wait)
    assert "arbiter_working" not in wait.decision
    assert rulings.working_state(db, wait) is None


def test_the_status_ends_when_the_arbiter_declines(client, auth, db):
    """Acceptance: the status ends when the decline is saved."""
    key = {"X-API-Key": _key(client, auth)}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _start(client, key, wait)
    db.refresh(wait)
    assert rulings.working_state(db, wait) is not None
    db.add(Agent(id="GRPH-A9", project_id="core", number=9, capabilities={"model": "opus"}))
    db.commit()
    rulings.recommend(db, wait.key, agent="GRPH-A9", kind="decline", reason="a person's alone")
    db.refresh(wait)
    assert "arbiter_working" not in wait.decision
    assert rulings.working_state(db, wait) is None


def test_the_status_ends_when_the_attempt_ends_for_any_other_reason(client, auth, db):
    """Acceptance: the status ends when the attempt ends for any other reason (a timed-out or
    exited try recorded by the watcher)."""
    key = {"X-API-Key": _key(client, auth)}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _start(client, key, wait)
    db.refresh(wait)
    assert rulings.working_state(db, wait) is not None
    client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "timed_out"})
    db.refresh(wait)
    assert "arbiter_working" not in wait.decision
    assert rulings.working_state(db, wait) is None


def test_a_child_that_never_reports_back_stops_reading_as_working_at_its_limit(client, auth, db):
    """Acceptance: an arbiter that dies or never reports back stops reading as working once its
    time limit has passed, with no one having to clear it."""
    from datetime import timedelta

    key = {"X-API-Key": _key(client, auth)}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _start(client, key, wait)
    db.refresh(wait)
    started = rulings._parse_iso(wait.decision["arbiter_working"]["started_at"])
    limit = rulings.WORKING_SECONDS
    assert rulings.working_state(
        db, wait, now=started + timedelta(seconds=limit - 1)) is not None
    assert rulings.working_state(db, wait, now=started + timedelta(seconds=limit)) is None
    # The record is still stored — the read derives the end; nobody cleared it.
    assert "arbiter_working" in wait.decision


def test_an_edited_question_does_not_show_the_old_versions_status(client, auth, db):
    """Acceptance: a question edited while the arbiter works does not show the old version's
    status."""
    wkey = _key(client, auth)
    key = {"X-API-Key": wkey}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    old = rulings.question_version(wait)
    _start(client, key, wait, version=old)
    db.refresh(wait)
    assert rulings.working_state(db, wait) is not None
    wait.decision = {**wait.decision, "question": "Which store, now?"}
    db.commit()
    assert rulings.working_state(db, wait) is None
    assert _working_row(client, auth, wait) is None
    assert "arbiter_working" not in _item_decision(client, wkey, wait)
    assert "arbiter_working" not in _rest_decision(client, auth, wait)


def test_a_delayed_start_for_an_edited_question_preserves_the_current_start(client, auth, db):
    key = {"X-API-Key": _key(client, auth)}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    old = rulings.question_version(wait)
    wait.decision = {**wait.decision, "question": "Which store, now?"}
    db.commit()
    current = rulings.question_version(wait)
    _start(client, key, wait, version=current, seat="seat_b")
    row = _working_row(client, auth, wait)
    assert row["phase"] == "looking" and row["question_version"] == current

    late = _start(client, key, wait, version=old, seat="seat_a")
    assert _working_row(client, auth, wait) == row
    assert late["working"] is None and late["try"] is None
    db.refresh(wait)
    assert wait.decision["arbiter_working"]["seat"] == "seat_b"
    assert not wait.decision.get("arbiter_tries")


def test_an_older_watcher_that_reports_no_start_leaves_the_question_as_today(client, auth, db):
    """Acceptance: an older watcher that reports no start leaves the question reading as it does
    today, not as working."""
    wkey = _key(client, auth)
    key = {"X-API-Key": wkey}
    _arbiter_on(client, auth)
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    # An older watcher records only the ending, never a start.
    client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "timed_out"})
    assert rulings.working_state(db, wait) is None
    assert _working_row(client, auth, wait) is None
    assert "arbiter_working" not in _item_decision(client, wkey, wait)


def test_the_status_never_reveals_a_held_back_recommendation(client, auth, db):
    """Acceptance: the status never reveals the recommendation, nor whether there is one while
    it is held back until the person answers. Once one is saved the status is gone — and even a
    stale stored start (a write race) cannot resurrect it beside a saved recommendation."""
    key = {"X-API-Key": _key(client, auth)}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _start(client, key, wait)
    db.add(Agent(id="GRPH-A9", project_id="core", number=9, capabilities={"model": "opus"}))
    db.commit()
    rulings.recommend(db, wait.key, agent="GRPH-A9", option="postgres", reason="one store",
                      nothing_recorded=True)
    db.refresh(wait)
    wait.decision = {**wait.decision, "arbiter_working": {
        "question_version": rulings.question_version(wait), "started_at": utcnow().isoformat(),
        "model": "opus", "harness": "claude", "limit_seconds": rulings.WORKING_SECONDS}}
    db.commit()
    assert rulings.working_state(db, wait) is None
    assert _working_row(client, auth, wait) is None


def _real_children(client, wkey, *, capabilities=None):
    """`child(wait)` mints one arbiter child the way the watcher does — the real gbfleet client
    and `Minter` against this app: a seat, the key limited to that seat and the question, and an
    agent registered on it through the real MCP dispatcher. Returns `(seat_id, key, agent_id)`.
    Each call is a distinct attempt on a distinct key. `started(wait, seat)` is the watcher's
    own start report, `ArbiterServerView.record` through the real client to the real route."""
    import sys
    from pathlib import Path

    import httpx

    src = Path(__file__).resolve().parents[2] / "fleet" / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from gbfleet import watcher
    from gbfleet.client import Graphban

    class _Bridge(httpx.BaseTransport):
        def handle_request(self, request):
            headers = {k: v for k, v in request.headers.items()
                       if k.lower() not in {"host", "content-length"}}
            sent = client.request(request.method, request.url.path, content=request.content,
                                  headers=headers)
            return httpx.Response(sent.status_code, content=sent.content, headers={
                "content-type": sent.headers.get("content-type", "application/json")})

    gb = Graphban(base_url="http://testserver", api_key=wkey,
                  allowed=watcher.WATCHER_TOOLS, project_id="core", transport=_Bridge())
    minter = watcher.Minter(gb, label="gbfleet until --on ruling-wanted")

    if capabilities is None:
        capabilities = {"vendor": "anthropic", "model": "opus"}

    def child(wait):
        code, seat_id, akey = minter.arbiter_credentials(wait.key, project="core")
        me = _rpc(client, akey, "register_agent", {
            "label": "arbiter", "enrolment_code": code,
            "capabilities": capabilities})["structuredContent"]
        return seat_id, akey, me["agent_id"]

    def started(wait, seat):
        got = watcher.ArbiterServerView(gb, project="core").record(
            wait=wait.key, model="opus", ended="started", detail="claude",
            question_version=rulings.question_version(wait), seat=seat)
        assert got["try"] is None and got["working"], got
    return child, started


def test_only_the_authors_seat_fills_a_ruling_after_another_child_times_out(
        client, auth, db, monkeypatch):
    wkey = _key(client, auth, scopes=("read", "write", "gate"))
    headers = {"X-API-Key": wkey}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _arbiter_on(client, auth)
    child, _ = _real_children(client, wkey, capabilities={})
    version = rulings.question_version(wait)
    seat_a, _, _ = child(wait)
    _start(client, headers, wait, seat=seat_a, version=version)
    _give_up(db, seat_a)
    seat_b, key_b, b = child(wait)
    _start(client, headers, wait, seat=seat_b, version=version,
           model="sonnet", harness="codex")
    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: False)
    rec = _rpc(client, key_b, "recommend_ruling", {
        "wait": wait.key, "agent_id": b, "option": "postgres",
        "reason": "r", "nothing_recorded": True})
    assert not rec.get("isError"), rec

    def end_and_read(seat, ended, model, harness):
        response = client.post("/api/projects/core/arbiter/tries", headers=headers, json={
            "wait": wait.key, "question_version": version, "seat": seat,
            "ended": ended, "model": model, "harness": harness})
        assert response.status_code == 201, response.text
        decision = client.get(f"/api/items/{wait.key}", headers=auth).json()["decision"]
        [ruling] = decision["rulings"]
        assert ruling["agent_id"] == b
        return ruling

    after_a = end_and_read(seat_a, "timed_out", "opus", "claude")
    assert (after_a["model"], after_a["harness"]) == (None, None)
    assert after_a["identity_note"] == "the model and harness were not recorded"
    # An older watcher with no seat cannot distinguish the two children either.
    unnamed = end_and_read("", "timed_out", "opus", "claude")
    assert (unnamed["model"], unnamed["harness"]) == (None, None)
    after_b = end_and_read(seat_b, "exited", "sonnet", "codex")
    assert (after_b["model"], after_b["harness"], after_b["identity_note"]) == (
        "sonnet", "codex", "")


def _give_up(db, seat):
    """GRPH-3425: a second child on the same version starts only once the first start is over.
    Age that start past its limit and settle, the way the next read of the wanted list would."""
    from datetime import timedelta

    from app.models import ArbiterStart, utcnow
    from app.services import arbiter_starts

    db.query(ArbiterStart).filter(ArbiterStart.seat_id == seat).update(
        {"started_at": utcnow() - timedelta(minutes=21)})
    db.commit()
    arbiter_starts.settle(db, project_id="core")


def _writing(client, akey, agent_id):
    """The heartbeat the skill names: no id (an arbiter holds no item), a writing status."""
    hb = _rpc(client, akey, "heartbeat", {"agent_id": agent_id,
                                          "status": "writing recommendation"})
    assert not hb.get("isError"), hb


def _phases(client, auth, wkey, wait):
    """`(Triage row phase, item read phase)`: the two reads the status is on."""
    return (_working_row(client, auth, wait)["phase"],
            _item_decision(client, wkey, wait)["arbiter_working"]["phase"])


def test_the_real_arbiter_heartbeat_turns_the_status_to_writing(client, auth, db):
    """GRPH-3351, the real path: the watcher records the start with its child's seat, the
    arbiter child registers on its question-only key and heartbeats that it is writing (the call
    the skill names), and the Triage row and item read turn from looking to writing — then the
    status ends when it recommends. Drives the real MCP heartbeat and its arbiter-key authz, not
    a stored status."""
    wkey = _key(client, auth, scopes=("read", "write", "gate"))
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _arbiter_on(client, auth)
    child, started = _real_children(client, wkey)
    seat, akey, me = child(wait)
    started(wait, seat)  # the watcher's report, through the real gbfleet client
    assert _phases(client, auth, wkey, wait) == ("looking", "looking")
    _writing(client, akey, me)
    assert _phases(client, auth, wkey, wait) == ("writing", "writing")
    assert _rest_decision(client, auth, wait)["arbiter_working"] == _working_row(client, auth, wait)
    rec = _rpc(client, akey, "recommend_ruling", {
        "wait": wait.key, "agent_id": me, "option": "postgres", "reason": "one store",
        "nothing_recorded": True})
    assert not rec.get("isError"), rec
    assert _working_row(client, auth, wait) is None
    assert "arbiter_working" not in _rest_decision(client, auth, wait)


def test_a_child_already_writing_when_its_start_is_recorded_reads_as_writing(client, auth, db):
    """The watcher spawns the child before it reports the start (`cycle_rulings`), so the
    child's first writing heartbeat can land first. The status is bound to the child's seat, not
    to which of the two arrived first: once the start is recorded it reads as writing."""
    wkey = _key(client, auth, scopes=("read", "write", "gate"))
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _arbiter_on(client, auth)
    child, started = _real_children(client, wkey)
    seat, akey, me = child(wait)
    _writing(client, akey, me)  # before the watcher's start report
    assert _working_row(client, auth, wait) is None, "no start recorded: not working"
    started(wait, seat)
    assert _phases(client, auth, wkey, wait) == ("writing", "writing")


def test_an_edited_questions_new_start_ignores_the_old_attempts_writing(client, auth, db):
    """Acceptance: a question edited while the arbiter works does not show the old version's
    status — nor the old attempt's writing on the new version's start, in either order. Two
    real children on distinct keys: A started on the first version, B on the edited one."""
    wkey = _key(client, auth, scopes=("read", "write", "gate"))
    key = {"X-API-Key": wkey}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _arbiter_on(client, auth)
    child, _ = _real_children(client, wkey)
    seat_a, key_a, a = child(wait)
    _start(client, key, wait, seat=seat_a, version=rulings.question_version(wait))
    _writing(client, key_a, a)  # A was writing before the edit
    assert _phases(client, auth, wkey, wait) == ("writing", "writing")
    db.refresh(wait)
    wait.decision = {**wait.decision, "question": "Which store, now?"}
    db.commit()
    db.refresh(wait)
    assert _working_row(client, auth, wait) is None
    seat_b, key_b, b = child(wait)
    assert seat_b != seat_a and key_b != key_a
    _start(client, key, wait, seat=seat_b, version=rulings.question_version(wait))
    # A's writing from before B's start is still fresh, and is not B's.
    assert _phases(client, auth, wkey, wait) == ("looking", "looking")
    _writing(client, key_a, a)  # ...and A alone renewing it AFTER B's start is not B's either
    assert _phases(client, auth, wkey, wait) == ("looking", "looking")
    _writing(client, key_b, b)
    assert _phases(client, auth, wkey, wait) == ("writing", "writing")


def test_a_restart_on_the_same_version_ignores_the_earlier_childs_writing(client, auth, db):
    """The same question version, two attempts: A is stopped at its limit while still reporting
    writing, B is started. B reads as looking until B itself writes, and A's ending recorded
    late — it names A's seat — does not end the status B's start stored."""
    wkey = _key(client, auth, scopes=("read", "write", "gate"))
    key = {"X-API-Key": wkey}
    _, wait = _pair(db)
    waits.hand_to_person(db, wait)
    _arbiter_on(client, auth)
    child, _ = _real_children(client, wkey)
    version = rulings.question_version(wait)
    seat_a, key_a, a = child(wait)
    _start(client, key, wait, seat=seat_a, version=version)
    _writing(client, key_a, a)
    assert _phases(client, auth, wkey, wait) == ("writing", "writing")
    _give_up(db, seat_a)
    seat_b, key_b, b = child(wait)
    _start(client, key, wait, seat=seat_b, version=version)
    assert _phases(client, auth, wkey, wait) == ("looking", "looking")
    _writing(client, key_a, a)
    assert _phases(client, auth, wkey, wait) == ("looking", "looking")
    ended = client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "timed_out", "question_version": version,
        "seat": seat_a})
    assert ended.status_code == 201, ended.text
    assert _phases(client, auth, wkey, wait) == ("looking", "looking"), \
        "A's ending is not B's: B is still working"
    _writing(client, key_b, b)
    assert _phases(client, auth, wkey, wait) == ("writing", "writing")
    ended = client.post("/api/projects/core/arbiter/tries", headers=key, json={
        "wait": wait.key, "model": "opus", "ended": "timed_out", "question_version": version,
        "seat": seat_b})
    assert ended.status_code == 201, ended.text
    assert _working_row(client, auth, wait) is None, "B's own ending ends it"


def test_the_working_limit_is_the_watchers_arbiter_limit():
    """The server expires a started arbiter at the same limit the watcher stops its child at, so
    the two cannot drift (the tools grant is pinned the same way)."""
    import sys
    from pathlib import Path

    src = Path(__file__).resolve().parents[2] / "fleet" / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from gbfleet import watcher

    assert rulings.WORKING_SECONDS == watcher.ARBITER_LIMIT


def test_a_recommendation_refuses_a_source_from_another_project_and_an_answer_does_not(db):
    """A recommendation citing a memory shard or decision in another or no project is refused, naming it; the question's own project is accepted."""
    from app.models import Project

    db.add(Project(id="other", name="other", tag="OTH"))
    db.flush()
    db.add(MemoryShard(id="m_far", project_id="other", text="elsewhere", status="published"))
    db.add(MemoryShard(id="m_org", project_id=None, text="shared", status="published"))
    db.commit()
    own = _shard(db)
    _, wait = _pair(db)
    for ref in ("m_far", "m_org"):
        with pytest.raises(rulings.SourceRefused, match=ref):
            rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                              sources=[{"kind": "memory", "ref": ref, "quote": "q"}])
    # An answer's source check is unchanged: it still resolves a shard from anywhere.
    assert waits._resolve_source(db, {"kind": "memory", "ref": "m_far", "quote": "q"})["ref"] == "m_far"
    r = rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                          sources=[{"kind": "memory", "ref": own, "quote": "q"}])["ruling"]
    assert r["sources"][0]["ref"] == own


# --- GRPH-3660: every answer names the question version it was read on -------------------

_ANSWERS = {
    "asking agent's answer (option)": {"option": "redis"},
    "option": {"option": "postgres"},
    "written": {"text": "use a file"},
}


@pytest.mark.parametrize("body", _ANSWERS.values(), ids=_ANSWERS.keys())
def test_an_answer_to_a_question_edited_since_it_was_read_is_refused(client, auth, db, body):
    """An answer sent with the old version is refused with 409 and nothing is recorded."""
    original, wait = _pair(db)
    r = _rec(db, wait)
    old = r["question_version"]
    # The edit removes both options, so the refusal must come before the answer's shape check.
    waits.set_decision(wait, "Which store, really?", ["sqlite", "files"])
    db.commit()
    res = _answer(client, auth, wait, question_version=old, **body)
    assert res.status_code == 409, res.text
    assert res.json()["rule_id"] == "ruling.accept_current_version"
    db.expire_all()
    wait = db.get(Item, wait.id)
    assert wait.status == "blocked" and not wait.decision.get("answer")
    assert db.get(Item, original.id).status == "blocked"
    assert db.get(Ruling, r["id"]).outcome == ""


@pytest.mark.parametrize("body", _ANSWERS.values(), ids=_ANSWERS.keys())
def test_an_answer_with_the_current_version_is_recorded(client, auth, db, body):
    _, wait = _pair(db)
    res = _answer(client, auth, wait, question_version=rulings.question_version(wait), **body)
    assert res.status_code == 200, res.text
    db.expire_all()
    answer = db.get(Item, wait.id).decision["answer"]
    assert (answer["choice"], answer["text"]) == (body.get("option", ""), body.get("text", ""))


def test_an_answer_with_no_version_is_still_accepted_after_an_edit(client, auth, db):
    _, wait = _pair(db)
    waits.set_decision(wait, "Which store, really?", ["redis", "postgres"])
    db.commit()
    res = _answer(client, auth, wait, option="redis")
    assert res.status_code == 200, res.text


def test_the_current_version_still_checks_the_answer_against_the_options(client, auth, db):
    _, wait = _pair(db)
    res = _answer(client, auth, wait, option="nope",
                  question_version=rulings.question_version(wait))
    assert res.status_code == 422, res.text
    db.expire_all()
    assert db.get(Item, wait.id).status == "blocked"

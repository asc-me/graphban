"""The arbiter's recommendation record (GRPH-3107, GRPH-P153 "Recommendation record")."""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.models import Agent, MemoryShard, Ruling, utcnow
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
    assert db.get(Project, "core").arbiter_on is False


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
    wait.decision = {**wait.decision, "asked_by": "GRPH-A7"}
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
        "title": "Which store?", "agent_id": asker, "question": "Which store?",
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
                                start=lambda w, n, v: procs.append(start(w, n, v)))
    assert out == [wait.key] and len(keys) == 1 and keys[0] != watcher_key
    procs[0].wait(timeout=20)
    seen = _json.loads((tmp_path / "env.json").read_text())
    assert seen["env"]["GRAPHBAN_API_KEY"] == keys[0]
    assert not [k for k, v in seen["env"].items() if watcher_key in v]
    assert not [a for a in seen["argv"] if watcher_key in a]
    # The next cycle records the try with the watcher's key; the server reads it recommended,
    # and nothing more is wanted.
    assert watcher.cycle_rulings(view, directory=tmp_path, log=lambda s: None,
                                 start=lambda w, n, v: pytest.fail("no second child")) == []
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

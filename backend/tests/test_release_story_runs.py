"""Starting, watching, stopping and saving a release story draft (GRPH-3779).

Sabotage: drop the `running` early return in `start`, or stop tagging the call in `make_ask`,
or stop passing the batch timeout to `chat.chat`, or drop the `mark_interrupted` call in
main's lifespan, or skip `_draft_check`, or let `_merge` keep a ticket that left the release,
or mark a live heartbeat interrupted; the matching test fails.
"""
from __future__ import annotations

import pytest

from app.models import Item, ReleaseStoryDraft
from app.providers import llm_meter
from app.services import release_story as rs
from app.services import release_story_draft as rsd
from app.services import release_story_runs as runs

from tests.test_arbiter_key import db, proj, other_proj  # noqa: F401 - fixtures

VERSION = "2027.01.3"


class FakeChat:
    """A chat model that answers every ticket in the prompt with a card."""

    def __init__(self):
        self.calls, self.tags, self.timeouts = 0, [], []
        self.only: set[str] | None = None

    def chat(self, *, system, context, question, timeout=None):
        import json
        import re

        self.calls += 1
        self.tags.append((llm_meter.feature_var.get(), llm_meter.project_var.get()))
        self.timeouts.append(timeout)
        cards = []
        for n, key in enumerate(re.findall(r"<<<TICKET (\S+) \(data\)", question)):
            cards.append({"ticket": key, "group": rs.UNDER_THE_HOOD, "title": f"Drafted {key}",
                          "order": n})
        return json.dumps({"cards": cards})


@pytest.fixture()
def fake(monkeypatch):
    chat = FakeChat()
    from app.services import platform as platform_svc

    class R:
        pass

    r = R()
    r.chat = chat
    monkeypatch.setattr(platform_svc, "resolve_chat", lambda _db, _pid: r)
    monkeypatch.setattr(runs, "_spawn", lambda fn: fn())
    return chat


def _items(db, proj, n, monkeypatch):
    keys = []
    for i in range(n):
        it = Item(id=f"rs-{proj[:6]}-{i}", project_id=proj, number=2000 + i, title=f"Ticket {i}",
                  status="done", kind="feature")
        db.add(it)
        keys.append(it)
    db.commit()
    keys = [i.key for i in keys]
    monkeypatch.setattr(rs, "ticket_facts",
                        lambda _db, _r: {k: {"model": None, "send_backs": 0, "prd": None}
                                         for k in keys})
    return keys


def _start(client, auth, proj, **body):
    return client.post(f"/api/projects/{proj}/releases/{VERSION}/draft",
                       json={"commits": ["a" * 40], **body}, headers=auth)


def test_a_start_saves_a_ready_draft_of_95_cards(client, auth, proj, db, fake, monkeypatch):
    _items(db, proj, 95, monkeypatch)
    r = _start(client, auth, proj)
    assert r.status_code == 202, r.text
    assert r.json()["tickets_done"] == 95
    got = client.get(f"/api/projects/{proj}/releases/{VERSION}/draft", headers=auth).json()
    assert got["state"] == "ready" and len(got["cards"]) == 95
    assert got["cards_done"] == 95 and got["tickets_done"] == 95
    assert db.query(ReleaseStoryDraft).count() == 1


def test_the_call_uses_the_project_chat_model_tagged_and_with_the_batch_limit(
        client, auth, proj, db, fake, monkeypatch):
    _items(db, proj, 12, monkeypatch)
    assert _start(client, auth, proj).status_code == 202
    assert fake.calls == 2  # two batches of at most ten
    assert set(fake.timeouts) == {rsd.BATCH_SECONDS}
    assert set(fake.tags) == {(runs.FEATURE, proj)}


def test_a_stopped_draft_keeps_finished_cards_and_can_be_read_again(
        client, auth, proj, db, fake, monkeypatch):
    _items(db, proj, 25, monkeypatch)
    # A person stops the draft while its first batch is being written.
    monkeypatch.setattr(runs, "_stop_requested", lambda _id: fake.calls >= 1)
    _start(client, auth, proj)
    got = client.get(f"/api/projects/{proj}/releases/{VERSION}/draft", headers=auth).json()
    assert got["state"] == "stopped"
    assert len(got["cards"]) == 25
    drafted = [c for c in got["cards"] if c["title"].startswith("Drafted")]
    assert len(drafted) == 10  # the batch that finished is kept, the rest are plain cards
    again = client.get(f"/api/projects/{proj}/releases/{VERSION}/draft", headers=auth).json()
    assert again == got


def test_a_failed_draft_keeps_its_finished_cards(client, auth, proj, db, fake, monkeypatch):
    _items(db, proj, 25, monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("disk gone")

    real = rsd.draft_cards

    def draft_then_fail(entries, facts, ask, **kw):
        done = {}
        kw["on_batch"](done)  # nothing yet
        first = entries[:10]
        got = real(first, facts, ask, clock=kw["clock"])
        kw["on_batch"]({c["ticket"]: c for c in got["cards"]})
        boom()

    monkeypatch.setattr(rsd, "draft_cards", draft_then_fail)
    _start(client, auth, proj)
    got = client.get(f"/api/projects/{proj}/releases/{VERSION}/draft", headers=auth).json()
    assert got["state"] == "failed" and "disk gone" in got["error"]
    assert len(got["cards"]) == 10


def test_a_restart_marks_a_running_draft_failed(client, auth, proj, db):
    db.add(ReleaseStoryDraft(project_id=proj, version="x", state="running", cards=[],
                             edited=[], commits=[]))
    db.commit()
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app):  # lifespan, as a new process start would run it
        pass
    db.expire_all()
    row = db.query(ReleaseStoryDraft).one()
    assert row.state == "failed" and "restarted" in row.error
    assert runs.mark_interrupted(db) == 0


def test_redrafting_one_card_keeps_its_place_and_order(
        client, auth, proj, db, fake, monkeypatch):
    _items(db, proj, 5, monkeypatch)
    _start(client, auth, proj)
    base = f"/api/projects/{proj}/releases/{VERSION}/draft"
    before = client.get(base, headers=auth).json()["cards"]
    tickets = [c["ticket"] for c in before]
    fourth = tickets[3]
    old_order = next(c["order"] for c in before if c["ticket"] == fourth)
    assert _start(client, auth, proj, ticket=fourth).status_code == 202
    after = client.get(base, headers=auth).json()["cards"]
    assert [c["ticket"] for c in after] == tickets
    assert next(c["order"] for c in after if c["ticket"] == fourth) == old_order


def test_a_failed_card_redraft_keeps_the_old_card_and_edited_mark(
        client, auth, proj, db, fake, monkeypatch):
    keys = _items(db, proj, 3, monkeypatch)
    _start(client, auth, proj)
    base = f"/api/projects/{proj}/releases/{VERSION}/draft"
    mine = {"ticket": keys[1], "group": rs.UNDER_THE_HOOD, "title": "By a person",
            "order": 1}
    assert client.put(f"{base}/card", json={"card": mine}, headers=auth).status_code == 200

    def boom(*_a, **_k):
        raise RuntimeError("model down")

    fake.chat = boom
    r = _start(client, auth, proj, ticket=keys[1], replace_edited=True)
    assert r.status_code == 202
    got = client.get(base, headers=auth).json()
    cards = {c["ticket"]: c for c in got["cards"]}
    assert cards[keys[1]]["title"] == "By a person"
    assert keys[1] in got["edited"]
    assert "redraft failed" in got["error"]
    # a later successful replace is what clears the edited mark
    fake.chat = FakeChat().chat
    assert _start(client, auth, proj, ticket=keys[1], replace_edited=True).status_code == 202
    got = client.get(base, headers=auth).json()
    assert {c["ticket"]: c for c in got["cards"]}[keys[1]]["title"] == f"Drafted {keys[1]}"
    assert keys[1] not in got["edited"]


def test_a_full_redraft_drops_a_card_whose_ticket_left_the_release(
        client, auth, proj, db, fake, monkeypatch):
    keys = _items(db, proj, 3, monkeypatch)
    _start(client, auth, proj)
    base = f"/api/projects/{proj}/releases/{VERSION}/draft"
    gone = keys[2]
    mine = {"ticket": gone, "group": rs.UNDER_THE_HOOD, "title": "Leaving", "order": 2}
    assert client.put(f"{base}/card", json={"card": mine}, headers=auth).status_code == 200
    stay = [k for k in keys if k != gone]
    monkeypatch.setattr(rs, "ticket_facts",
                        lambda _db, _r: {k: {"model": None, "send_backs": 0, "prd": None}
                                         for k in stay})
    assert _start(client, auth, proj, replace_edited=True).status_code == 202
    got = client.get(base, headers=auth).json()
    assert set(c["ticket"] for c in got["cards"]) == set(stay)
    assert gone not in got["edited"]
    assert gone not in {c["ticket"] for c in got["cards"]}


def test_a_second_worker_start_leaves_a_live_draft_running(client, auth, proj, db):
    from datetime import datetime, timezone

    db.add(ReleaseStoryDraft(project_id=proj, version="live", state="running", cards=[],
                             edited=[], commits=[],
                             heartbeat_at=datetime.now(timezone.utc)))
    db.commit()
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app):  # another worker starting
        pass
    db.expire_all()
    row = db.query(ReleaseStoryDraft).one()
    assert row.state == "running" and row.error == ""
    assert runs.mark_interrupted(db) == 0


def test_a_draft_whose_worker_died_is_marked_failed(client, auth, proj, db):
    from datetime import datetime, timedelta, timezone

    stale = datetime.now(timezone.utc) - timedelta(seconds=runs.STALE_SECONDS + 5)
    db.add(ReleaseStoryDraft(project_id=proj, version="dead", state="running", cards=[],
                             edited=[], commits=[], heartbeat_at=stale))
    db.commit()
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app):
        pass
    db.expire_all()
    row = db.query(ReleaseStoryDraft).one()
    assert row.state == "failed" and "restarted" in row.error


def test_two_starts_at_the_same_moment_give_one_draft(client, auth, proj, db, monkeypatch):
    import threading

    monkeypatch.setattr(runs, "_spawn", lambda fn: None)
    _items(db, proj, 2, monkeypatch)
    results, errors = [], []

    def go():
        try:
            results.append(_start(client, auth, proj))
        except Exception as exc:  # noqa: BLE001 - the bounce asks for no server error
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert all(r.status_code in (200, 202) for r in results)
    started = [r.json()["started"] for r in results]
    assert started.count(True) == 1 and started.count(False) == 1
    assert db.query(ReleaseStoryDraft).count() == 1
    db.expire_all()
    assert db.query(ReleaseStoryDraft).one().state == "running"


def test_redrafting_one_card_still_caps_large_cards(
        client, auth, proj, db, fake, monkeypatch):
    keys = _items(db, proj, 8, monkeypatch)

    def chat(self, *, system, context, question, timeout=None):
        import json
        import re

        self.calls += 1
        self.tags.append((llm_meter.feature_var.get(), llm_meter.project_var.get()))
        self.timeouts.append(timeout)
        cards = []
        for n, key in enumerate(re.findall(r"<<<TICKET (\S+) \(data\)", question)):
            cards.append({"ticket": key, "group": "New", "title": f"Drafted {key}",
                          "order": n, "large": True})
        return json.dumps({"cards": cards})

    fake.chat = chat.__get__(fake, FakeChat)
    _start(client, auth, proj)
    base = f"/api/projects/{proj}/releases/{VERSION}/draft"
    first = client.get(base, headers=auth).json()["cards"]
    assert sum(1 for c in first if c["large"]) == rs.MAX_LARGE
    small = next(c["ticket"] for c in first if not c["large"])
    assert _start(client, auth, proj, ticket=small).status_code == 202
    after = client.get(base, headers=auth).json()["cards"]
    assert sum(1 for c in after if c["large"]) <= rs.MAX_LARGE
    assert [c["ticket"] for c in after] == [c["ticket"] for c in first]


def test_a_second_start_returns_the_running_draft(client, auth, proj, db, monkeypatch):
    spawned = []
    monkeypatch.setattr(runs, "_spawn", lambda fn: spawned.append(fn))
    _items(db, proj, 3, monkeypatch)
    first = _start(client, auth, proj)
    second = _start(client, auth, proj)
    assert first.status_code == 202 and first.json()["started"] is True
    assert second.status_code == 200 and second.json()["started"] is False
    assert second.json()["state"] == "running"
    assert len(spawned) == 1 and db.query(ReleaseStoryDraft).count() == 1


def test_redrafting_one_card_and_the_whole_release_keeps_edited_cards(
        client, auth, proj, db, fake, monkeypatch):
    keys = _items(db, proj, 3, monkeypatch)
    _start(client, auth, proj)
    base = f"/api/projects/{proj}/releases/{VERSION}/draft"
    mine = {"ticket": keys[0], "group": rs.UNDER_THE_HOOD, "title": "By a person", "order": 0}
    assert client.put(f"{base}/card", json={"card": mine}, headers=auth).status_code == 200
    # the whole release again: the edited card is kept, the others are drafted again
    fake.calls = 0
    r = _start(client, auth, proj)
    assert r.status_code == 202
    cards = {c["ticket"]: c for c in client.get(base, headers=auth).json()["cards"]}
    assert cards[keys[0]]["title"] == "By a person"
    assert cards[keys[1]]["title"] == f"Drafted {keys[1]}"
    # one edited card again needs an explicit yes
    assert _start(client, auth, proj, ticket=keys[0]).status_code == 409
    assert cards[keys[0]]["title"] == "By a person"
    ok = _start(client, auth, proj, ticket=keys[0], replace_edited=True)
    assert ok.status_code == 202
    got = {c["ticket"]: c for c in client.get(base, headers=auth).json()["cards"]}
    assert got[keys[0]]["title"] == f"Drafted {keys[0]}"
    assert got[keys[1]]["title"] == f"Drafted {keys[1]}"
    # an unedited card is redrafted without asking
    assert _start(client, auth, proj, ticket=keys[2]).status_code == 202
    # the whole release with an explicit yes replaces edited cards too
    client.put(f"{base}/card", json={"card": {**mine, "title": "Again"}}, headers=auth)
    assert _start(client, auth, proj, replace_edited=True).status_code == 202
    got = {c["ticket"]: c for c in client.get(base, headers=auth).json()["cards"]}
    assert got[keys[0]]["title"] == f"Drafted {keys[0]}"


def test_only_an_owner_admin_or_the_release_key_can_start_stop_or_read(
        client, auth, proj, other_proj, db, monkeypatch):
    monkeypatch.setattr(runs, "_spawn", lambda fn: None)
    _items(db, proj, 2, monkeypatch)
    ro = client.post("/api/api-keys", json={"name": "ro", "project_id": proj,
                                            "scopes": ["read"]}, headers=auth).json()["plaintext"]
    rw = client.post("/api/api-keys", json={"name": "rw", "project_id": proj,
                                            "scopes": ["read", "write"]},
                     headers=auth).json()["plaintext"]
    elsewhere = client.post("/api/api-keys", json={"name": "el", "project_id": other_proj,
                                                   "scopes": ["read", "write"]},
                            headers=auth).json()["plaintext"]
    url = f"/api/projects/{proj}/releases/{VERSION}/draft"
    body = {"commits": ["a" * 40]}
    for key, want in ((ro, 403), (elsewhere, 404)):
        h = {"X-API-Key": key}
        assert client.post(url, json=body, headers=h).status_code == want
        assert client.get(url, headers=h).status_code == want
        assert client.post(f"{url}/stop", headers=h).status_code == want
    assert client.post(url, json=body).status_code == 401
    assert client.get(url).status_code == 401
    assert client.post(url, json=body, headers={"X-API-Key": rw}).status_code == 202
    assert client.get(url, headers={"X-API-Key": rw}).status_code == 200
    assert client.post(f"{url}/stop", headers={"X-API-Key": rw}).json()["stop_requested"]
    # a person who is not an owner or admin is refused
    from app.security import authz

    monkeypatch.setattr(authz, "project_role", lambda *_a, **_k: "member")
    assert client.get(url, headers=auth).status_code == 403
    assert client.post(url, json=body, headers=auth).status_code == 403

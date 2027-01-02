"""GRPH-3504 "Advise first, then block": advise marks a same-key review, enforce refuses it,
the setting reports the last 14 days, and only a project owner or admin changes it."""
from app.models import Event
from app.services import fleet

from tests.test_fleet_enrolment import (  # noqa: F401
    _built_by, _ok, _rpc, _seat, db, key, proj)
from tests.test_review_different_key import _set_rule, _two_seats_one_key


def test_at_advise_a_same_key_review_is_accepted_and_marked(client, key, proj, db):
    w, r = _two_seats_one_key(client, key, db, proj)
    item_id = _built_by(client, key, w)
    assert _ok(client, key, "claim_review", {"agent_id": r})["claimed"] is True

    signed = _ok(client, key, "sign_off", {"id": item_id, "agent_id": r})

    assert signed["status"] == "done"
    item = db.get(fleet.Item, item_id)
    assert any(e.get("detail") == fleet.SAME_KEY_MARK for e in item.evidence)
    ev = db.query(Event).filter(Event.action == "review_same_key",
                                Event.target_id == item_id).one()
    assert ev.meta["note"] == fleet.SAME_KEY_MARK
    counts = fleet.review_key_counts(db, proj)
    assert counts["same"] == 1 and counts["different"] == 0


def test_at_enforce_the_same_review_is_refused_with_how_to_get_a_review_key(
        client, key, proj, db):
    w, r = _two_seats_one_key(client, key, db, proj)
    item_id = _built_by(client, key, w)
    _set_rule(db, proj, "enforce")

    out = str(_rpc(client, key, "sign_off", {"id": item_id, "agent_id": r}))

    assert "review key" in out and fleet.REVIEW_KEY_REFUSAL in out
    assert db.get(fleet.Item, item_id).status != "done"


def test_only_a_person_who_owns_or_administers_changes_the_level(client, auth, key, proj, db):
    got = client.get(f"/api/projects/{proj}/review-key", headers=auth)
    assert got.status_code == 200 and got.json()["level"] == "advise"
    assert got.json()["days"] == 14

    put = client.put(f"/api/projects/{proj}/review-key", json={"level": "enforce"},
                     headers=auth)
    assert put.status_code == 200 and put.json()["level"] == "enforce"
    assert client.put(f"/api/projects/{proj}/review-key", json={"level": "loud"},
                      headers=auth).status_code == 422
    # An agent's API key is not a person's session.
    agent = client.put(f"/api/projects/{proj}/review-key", json={"level": "advise"},
                       headers={"Authorization": f"Bearer {key}"})
    assert agent.status_code in (401, 403)
    assert fleet.review_key_rule(db, proj) == "enforce"


def test_a_new_project_starts_at_enforce_and_shows_it(client, auth, monkeypatch):
    from app.services import projects as projects_svc

    monkeypatch.setattr(projects_svc, "NEW_PROJECT_REVIEW_KEY_RULE",
                        projects_svc.REVIEW_KEY_RULE_FOR_NEW_PROJECTS)
    made = client.post("/api/projects", json={"name": "Fresh"}, headers=auth).json()
    assert made["review_key_rule"] == "enforce"
    got = client.get(f"/api/projects/{made['id']}/review-key", headers=auth).json()
    assert got["level"] == "enforce"


def _existing_project_from_column_default(client, auth, db):
    """A project stored the way 0367 left every existing row: `review_key_rule` omitted
    so the column/server default applies. POST /api/projects goes through create_project,
    which the suite monkeypatches to advise, so that path cannot prove this."""
    from sqlalchemy import inspect, text

    from app.models import Membership, Project

    pid, tag = "existing-advise", "EXAD"
    # Python-side defaults that create_all does not emit as server defaults.
    supplied = {
        "id": pid,
        "name": "Existing",
        "tag": tag,
        "accent": "#c6f24e",
        "provides": "[]",
        "visibility": "private",
        "description": "",
        "share_global_memory": True,
        "auto_extract": True,
        "mcp_enabled": True,
        "chat_roles": "{}",
        "decider_roles": "{}",
        "embed_model": "stub-384",
    }
    cols, params = [], {}
    for col in inspect(db.get_bind()).get_columns("projects"):
        name = col["name"]
        if name == "review_key_rule":
            continue
        if name in supplied:
            cols.append(name)
            params[name] = supplied[name]
            continue
        if col.get("nullable", True) or col.get("default") is not None:
            continue
        raise AssertionError(
            f"NOT NULL column {name!r} has no server default; supply it for the insert")
    db.execute(text(
        f"INSERT INTO projects ({', '.join(cols)}) "
        f"VALUES ({', '.join(':' + c for c in cols)})"), params)
    me = client.get("/api/auth/me", headers=auth).json()["id"]
    db.add(Membership(user_id=me, project_id=pid, role="owner", access="write"))
    db.commit()
    db.expire_all()
    stored = db.get(Project, pid)
    assert stored is not None
    key = client.post("/api/api-keys", json={"name": "shared", "project_id": pid,
                             "scopes": ["read", "write", "gate"]},
                      headers=auth).json()["plaintext"]
    return pid, key, stored.review_key_rule


def test_an_existing_project_stays_at_advise_and_finishes_a_same_key_item(
        client, auth, db):
    proj, key, stored = _existing_project_from_column_default(client, auth, db)
    # Read the stored column: fleet.review_key_rule falls back to advise on a missing value.
    assert stored == "advise"
    assert fleet.review_key_rule(db, proj) == "advise"
    w, r = _two_seats_one_key(client, key, db, proj)
    item_id = _built_by(client, key, w)
    assert _ok(client, key, "claim_review", {"agent_id": r})["claimed"] is True
    assert _ok(client, key, "sign_off", {"id": item_id, "agent_id": r})["status"] == "done"


def test_counts_separate_same_different_and_not_recorded(client, auth, key, proj, db):
    from datetime import datetime, timezone
    from app.models import Agent, Item

    w, r = _two_seats_one_key(client, key, db, proj)
    wkey = db.get(Agent, w).api_key_id
    now = datetime.now(timezone.utc)
    other = client.post("/api/api-keys", json={"name": "other", "project_id": proj,
                        "scopes": ["read", "write", "gate"]}, headers=auth).json()
    db.add(Agent(id="GRPH-OTHER", project_id=proj, number=9001, api_key_id=other["id"]))
    db.commit()

    seen = []

    def _done(iid, reviewer_id, author_keys):
        seen.append(iid)
        db.add(Item(id=iid, number=9000 + len(seen), project_id=proj, title=iid, status="done", done_at=now,
                    built_by=w, reviewed_by=reviewer_id, author_keys=author_keys))
        db.commit()

    _done("T-SAME", r, {w: wkey})
    _done("T-DIFF", "GRPH-OTHER", {w: wkey})
    _done("T-NONE", "GRPH-OTHER", {w: None})
    counts = fleet.review_key_counts(db, proj)
    assert (counts["same"], counts["different"], counts["not_recorded"]) == (1, 1, 1)


def test_a_member_who_is_not_owner_or_admin_is_refused(client, proj, db):
    from app.models import Membership, User

    ops = client.post("/api/auth/login", json={"email": "ops@ascme-labs.com",
                                               "password": "graphban"}).json()["access_token"]
    uid = db.query(User).filter(User.email == "ops@ascme-labs.com").one().id
    db.add(Membership(user_id=uid, project_id=proj, role="member", access="write"))
    db.commit()
    r = client.put(f"/api/projects/{proj}/review-key", json={"level": "enforce"},
                   headers={"Authorization": f"Bearer {ops}"})
    assert r.status_code == 403
    assert fleet.review_key_rule(db, proj) == "advise"

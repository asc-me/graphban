"""One frontier or S model for the whole server, checked before a child starts (GRPH-3428).

Sabotage (a): drop `arbiter_starts._check_model` from `start_one` -> the start tests fail.
(b): let `choices()` list every tier -> the choices and 422 tests fail. (c): drop the rollback
or the `set_last_failure` call -> the last-failure test fails.
"""
from __future__ import annotations

import re
from pathlib import Path

from app.models import ArbiterStart
from app.services import arbiter_config, fleet_matrix

from tests.test_arbiter_key import db  # noqa: F401 - fixture
from tests.test_arbiter_queue import _ask, _project, _start, _wanted, wk  # noqa: F401


def _set(client, auth, **body):
    return client.put("/api/settings/arbiter", json=body, headers=auth)


def test_choices_are_frontier_or_s_on_a_limitable_harness(client, auth):
    out = client.get("/api/settings/arbiter", headers=auth).json()
    names = {c["model"]: c["tier"] for c in out["choices"]}
    assert names == {"claude:opus": "frontier", "claude:fable": "s"}


def test_saving_another_model_is_a_422_naming_it(client, auth):
    for bad in ("claude:sonnet", "grok:grok-4.7", "claude:nope"):
        r = _set(client, auth, model=bad)
        assert r.status_code == 422 and bad in r.text
    assert client.get("/api/settings/arbiter", headers=auth).json()["model"] == ""
    assert _set(client, auth, model="claude:fable").json()["model"] == "claude:fable"


def test_only_a_signed_in_admin_changes_the_model(client, auth):
    r = client.put("/api/settings/arbiter", json={"model": "claude:opus"},
                   headers={"X-API-Key": "gb_nope"})
    assert r.status_code in (401, 403)


def test_server_copy_of_the_grant_harnesses_matches_the_watcher():
    src = Path(__file__).resolve().parents[2] / "fleet/src/gbfleet/watcher.py"
    m = re.search(r"^GRANT_VENDORS[^=]*=\s*frozenset\(\{([^}]*)\}\)", src.read_text(), re.M)
    assert m, "watcher GRANT_VENDORS not found"
    theirs = {x.strip().strip("\"'") for x in m.group(1).split(",") if x.strip()}
    assert theirs == set(arbiter_config.GRANT_HARNESSES)


def test_wanted_and_start_carry_the_chosen_model(client, auth, wk):
    a = _project(client, auth, "A")
    _ask(client, a, 1)
    r = client.get("/api/arbiter/wanted", headers=wk).json()
    assert r["model"] == "claude:opus"
    s = _start(client, wk, r["wanted"][0])
    assert s.status_code == 201 and s.json()["model"] == "claude:opus"


def _refused_clean(client, auth, db, wk, row, rule):
    r = _start(client, wk, row)
    assert r.status_code == 409 and rule in r.text, r.text
    db.expire_all()
    assert db.query(ArbiterStart).count() == 0
    again = _wanted(client, wk)
    assert again and again[0]["tries"] == row["tries"]  # no try used, still wanted
    return r


def test_no_model_chosen_starts_nothing_and_says_choose_one(client, auth, db, wk):
    a = _project(client, auth, "A")
    _ask(client, a, 1)
    row = _wanted(client, wk)[0]
    _set(client, auth, model="")
    r = _refused_clean(client, auth, db, wk, row, "arbiter.model_not_chosen")
    assert "choose" in r.text
    assert "choose" in client.get("/api/settings/arbiter", headers=auth).json()["last_failure"]


def test_a_start_on_a_model_below_frontier_or_unplaced_is_refused(client, auth, db, wk):
    a = _project(client, auth, "A")
    _ask(client, a, 1)
    row = _wanted(client, wk)[0]
    for model, harness in (("sonnet", "claude"), ("mystery", "claude"), ("opus", "")):
        r = client.post("/api/arbiter/starts", headers=wk, json={
            "question": row["question"], "question_version": row["question_version"],
            "model": model, "harness": harness})
        assert r.status_code == 409 and "arbiter.model_below_frontier" in r.text
    db.expire_all()
    assert db.query(ArbiterStart).count() == 0
    assert "cannot run the arbiter" in client.get(
        "/api/settings/arbiter", headers=auth).json()["last_failure"]
    assert _wanted(client, wk)[0]["tries"] == row["tries"]
    assert _start(client, wk, row).status_code == 201
    assert client.get("/api/settings/arbiter", headers=auth).json()["last_failure"] == ""


def test_a_stored_model_the_tier_map_no_longer_places_stops_starts(client, auth, db, wk,
                                                                   monkeypatch):
    a = _project(client, auth, "A")
    _ask(client, a, 1)
    row = _wanted(client, wk)[0]
    kept = tuple(r for r in fleet_matrix.ROWS if r.get("model") != "opus")
    monkeypatch.setattr(fleet_matrix, "ROWS", kept)
    r = _refused_clean(client, auth, db, wk, row, "arbiter.model_below_frontier")
    assert "claude:opus" in r.text

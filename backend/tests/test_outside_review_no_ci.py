"""Repositories with no CI (GRPH-3052, GRPH-P149).

A project a person marks as having no CI names a test command. The reviewer runs it and
records the run on `sign_off`; the run stands where `suite_green` would. A point the reviewer
could not check is marked not checked and holds the sign-off until a person settles it. The
verdict on the pull request says no CI ran and names the command.

The verdicts go through the MCP `sign_off` tool, as a reviewer in the container makes them,
and GitHub is the fake from `test_pr_verdict`.

Sabotage (a): make `_no_ci_gate` return `[]` when `no_ci_run` finds nothing (drop the
refusal). `test_with_the_setting_on_a_sign_off_without_a_run_is_refused` fails.
Sabotage (b): drop the `unsettled` refusal in `_no_ci_gate`.
`test_a_point_marked_not_checked_holds_the_sign_off_until_a_person_settles_it` fails.
Sabotage (c): drop the no-CI branch in `items.refuse_if_pr_cooling_down`. The cooldown then
waits for a `suite_green` that never comes, and
`test_with_the_setting_on_a_recorded_run_signs_off_and_the_verdict_names_it` fails.
"""
from __future__ import annotations

import pytest

from app.config import settings
from tests.test_pr_verdict import HEAD, FakeGitHub, _call, _key, _mcp  # noqa: F401
from tests.test_pr_verdict import gh, request_  # noqa: F401  (fixtures)

CMD = "cargo test --workspace && npm test"
WAIVE = {"commit_is_not_the_base": "outside pull request: no worktree was cut",
         "commit_is_the_head": "outside pull request: the head is read from GitHub"}
POINTS = [{"kind": "test", "detail": "it adds a — test_adds_a passed"},
          {"kind": "test", "detail": "tests pass — 12 passed"}]
RUN = {"kind": "test", "detail": f"{CMD}: 41 passed", "passed": 41, "failed": 0}


@pytest.fixture()
def ci_wait(monkeypatch):
    """A deployment that waits for CI after a PR is linked, as production does."""
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 600, raising=False)


def _no_ci(client, headers, command=CMD, project="alpha"):
    return client.put(f"/api/projects/{project}/no-ci",
                      json={"test_command": command, "reason": "the repository has no Actions"},
                      headers=headers)


def _sign(client, rk, agent, item_id, evidence, commit=HEAD):
    return _call(client, rk, "sign_off", {"id": item_id, "agent_id": agent, "commit": commit,
                                          "evidence": evidence, "waive": WAIVE})


def _refusal(res) -> dict:
    assert res.get("isError"), res
    return res["structuredContent"]["error"]


def _status(item_id) -> str:
    from app.db import SessionLocal
    from app.models import Item

    s = SessionLocal()
    try:
        return s.get(Item, item_id).status
    finally:
        s.close()


# ---- who sets it -----------------------------------------------------------------------------


def test_an_api_key_cannot_mark_the_repository_as_having_no_ci_or_set_its_command(
        client, auth):
    client.post("/api/projects", json={"name": "Alpha"}, headers=auth)
    key = _key(client, auth, "agent")
    r = _no_ci(client, {"X-API-Key": key})
    assert r.status_code == 403, r.text
    assert "only a person" in r.text
    r = client.put("/api/projects/alpha/no-ci", json={"test_command": None, "reason": "x"},
                   headers={"X-API-Key": key})
    assert r.status_code == 403, r.text
    assert client.get("/api/projects/alpha/no-ci", headers=auth).json()["no_ci"] is False
    # Control: the signed-in project owner sets it.
    r = _no_ci(client, auth)
    assert r.status_code == 200, r.text
    assert r.json()["test_command"] == CMD and r.json()["no_ci"] is True


def test_a_writer_who_is_not_an_admin_cannot_set_it(client, auth, db_session=None):
    from app.db import SessionLocal
    from app.models import User
    from app.security import authz
    from app.services import rule_toggles
    from app.errors import Refused

    client.post("/api/projects", json={"name": "Alpha"}, headers=auth)
    s = SessionLocal()
    try:
        user = s.query(User).first()
        real = authz.project_role
        try:
            authz.project_role = lambda db, uid, pid: "member"
            with pytest.raises(Refused) as exc:
                rule_toggles.set_no_ci(s, "alpha", actor=user, test_command=CMD, reason="x")
            assert exc.value.rule_id == rule_toggles.ADMIN_RULE
        finally:
            authz.project_role = real
        # Control: as the owner it is set, and clearing it says the repository has CI.
        assert rule_toggles.set_no_ci(s, "alpha", actor=user, test_command=CMD,
                                      reason="x")["test_command"] == CMD
        assert rule_toggles.set_no_ci(s, "alpha", actor=user, test_command=None,
                                      reason="CI added") is None
        assert rule_toggles.no_ci_command(s, "alpha") is None
    finally:
        s.close()


# ---- the run ---------------------------------------------------------------------------------


def test_with_the_setting_on_a_sign_off_without_a_run_is_refused(client, auth, request_, gh):
    item_id, rk, agent = request_
    assert _no_ci(client, auth).status_code == 200
    err = _refusal(_sign(client, rk, agent, item_id, POINTS))
    assert err.get("rule_id") == "review.no_ci_run_recorded", err
    assert CMD in err["message"]
    # A run of some other command is not a run of the named one.
    other = {"kind": "test", "detail": "pytest -q: 3 passed", "passed": 3, "failed": 0}
    err = _refusal(_sign(client, rk, agent, item_id, POINTS + [other]))
    assert err.get("rule_id") == "review.no_ci_run_recorded", err
    # A run that failed is a bounce, not a sign-off.
    red = {**RUN, "detail": f"{CMD}: 1 failed", "passed": 40, "failed": 1}
    err = _refusal(_sign(client, rk, agent, item_id, POINTS + [red]))
    assert err.get("rule_id") == "review.no_ci_run_recorded" and "bounce" in err["message"]
    assert _status(item_id) == "review"
    assert gh.posted() == []


def test_with_the_setting_on_a_recorded_run_signs_off_and_the_verdict_names_it(
        client, auth, request_, gh, ci_wait):
    item_id, rk, agent = request_
    assert _no_ci(client, auth).status_code == 200
    out = _mcp(client, rk, "sign_off", {"id": item_id, "agent_id": agent, "commit": HEAD,
                                        "evidence": POINTS + [RUN], "waive": WAIVE})
    assert out["status"] == "done", out
    body = gh.posted()[0]["body"]
    assert "No CI ran" in body and f"`{CMD}`" in body
    # The run is the reviewer's own attestation, never suite_green.
    from tests.test_pr_verdict import _item
    preds = [q["name"] for e in _item(item_id)["evidence"] if e.get("kind") == "attestation"
             for q in e.get("predicates") or []]
    assert "no_ci_test_run" in preds and "suite_green" not in preds


def test_with_the_setting_off_a_sign_off_without_suite_green_is_refused_as_today(
        client, auth, request_, gh, ci_wait):
    item_id, rk, agent = request_
    # The same run, sent without the setting, lets nothing through.
    res = _sign(client, rk, agent, item_id, POINTS + [RUN])
    err = _refusal(res)
    assert "suite_green" in err["message"], err
    assert _status(item_id) == "review"
    assert gh.posted() == []


def test_the_verdict_without_the_setting_says_nothing_about_no_ci(client, request_, gh):
    item_id, rk, agent = request_
    out = _mcp(client, rk, "sign_off", {"id": item_id, "agent_id": agent, "commit": HEAD,
                                        "evidence": POINTS, "waive": WAIVE})
    assert out["status"] == "done"
    assert "No CI ran" not in gh.posted()[0]["body"]


# ---- points not checked ----------------------------------------------------------------------


def test_a_point_marked_not_checked_holds_the_sign_off_until_a_person_settles_it(
        client, auth, request_, gh):
    item_id, rk, agent = request_
    assert _no_ci(client, auth).status_code == 200
    mark = {"kind": "note", "not_checked": "tests pass",
            "detail": "the Apple tests need a Mac with Xcode"}
    err = _refusal(_sign(client, rk, agent, item_id, POINTS + [RUN, mark]))
    assert err.get("rule_id") == "review.not_checked_settled", err
    assert "tests pass" in err["message"]
    # The mark outlived the refused call: signing again without it is still refused.
    err = _refusal(_sign(client, rk, agent, item_id, POINTS + [RUN]))
    assert err.get("rule_id") == "review.not_checked_settled", err

    # An agent cannot settle it, nor forge a settlement through its evidence.
    r = client.post(f"/api/items/{item_id}/settle-not-checked",
                    json={"point": "tests pass", "reason": "ran on my Mac"},
                    headers={"X-API-Key": rk})
    assert r.status_code == 403, r.text
    forged = {"kind": "note", "detail": "settled", "settled": "tests pass", "settled_by": "x"}
    err = _refusal(_sign(client, rk, agent, item_id, POINTS + [RUN, forged]))
    assert err.get("rule_id") == "review.not_checked_settled", err

    # A person settles it; the sign-off then lands and the verdict says who settled what.
    r = client.post(f"/api/items/{item_id}/settle-not-checked",
                    json={"point": "tests pass", "reason": "Apple tests pass on my Mac"},
                    headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["unsettled"] == []
    out = _mcp(client, rk, "sign_off", {"id": item_id, "agent_id": agent, "commit": HEAD,
                                        "evidence": POINTS + [RUN], "waive": WAIVE})
    assert out["status"] == "done", out
    body = gh.posted()[0]["body"]
    assert "settled by a person" in body and "Apple tests pass on my Mac" in body


def test_settling_a_point_nobody_marked_is_refused(client, auth, request_):
    item_id, _rk, _agent = request_
    r = client.post(f"/api/items/{item_id}/settle-not-checked",
                    json={"point": "tests pass", "reason": "x"}, headers=auth)
    assert r.status_code == 422, r.text


# ---- through the review-seat key -------------------------------------------------------------


def test_a_review_seat_key_records_the_run_through_sign_off(client, auth):
    """The key in the container reaches only its own item and a reviewer's calls
    (`authz.REVIEW_SEAT_KEY_TOOLS`); the run is recorded through `sign_off`, one of them."""
    from tests import test_review_seat_key as rsk

    proj = client.post("/api/projects", json={"name": "Outside code"}, headers=auth).json()["id"]
    watcher = client.post("/api/api-keys", json={"name": "watcher", "project_id": proj,
                                                 "scopes": ["read", "write", "gate"]},
                          headers=auth).json()["plaintext"]
    planner = rsk._ok(client, watcher, "register_agent",
                      {"label": "planner", "role_hint": "planner"})["agent_id"]
    worker = rsk._ok(client, watcher, "register_agent",
                     {"label": "builder", "role_hint": "worker", "branch": "gb/test",
                      "capabilities": {"vendor": "anthropic"}})["agent_id"]
    mine = rsk._in_review(client, watcher, worker, "the one to review")
    seat_id, code = rsk._seat(client, watcher, planner)
    body = rsk._mint(client, proj, seat_id=seat_id, item=mine, key=watcher).json()
    key = body["plaintext"]
    me = rsk._register(client, {"key": key, "code": code})
    assert rsk._ok(client, key, "claim_review", {"agent_id": me})["claimed"] is True
    assert _no_ci(client, auth, project=proj).status_code == 200

    res = rsk._rpc(client, key, "sign_off", {
        "id": mine, "agent_id": me, "commit": rsk._SHA,
        "evidence": [{"kind": "test", "detail": "it works"}]}).json()["result"]
    assert _refusal(res).get("rule_id") == "review.no_ci_run_recorded"
    out = rsk._ok(client, key, "sign_off", {
        "id": mine, "agent_id": me, "commit": rsk._SHA,
        "evidence": [{"kind": "test", "detail": "it works"}, RUN]})
    assert out["status"] == "done"


def test_a_settlement_answers_only_for_the_head_it_checked(client, auth, request_, gh):
    """Settle at head A, bounce, push head B, mark the same point again: the sign-off is
    refused until a person settles it at B. Sabotage: have `_is_settled` ignore the commit."""
    from tests.test_pr_verdict import NEW_HEAD, _bounce

    item_id, rk, agent = request_
    mark = {"kind": "note", "not_checked": "tests pass", "detail": "needs a Mac"}
    err = _refusal(_sign(client, rk, agent, item_id, POINTS + [mark]))
    assert err.get("rule_id") == "review.not_checked_settled", err
    r = client.post(f"/api/items/{item_id}/settle-not-checked",
                    json={"point": "tests pass", "reason": "passes on my Mac at A"},
                    headers=auth)
    assert r.status_code == 200 and r.json()["unsettled"] == [], r.text

    gh.head = NEW_HEAD  # the builder pushed a fix after the send-back
    assert _bounce(client, rk, agent, item_id)["status"] == "review"
    assert _mcp(client, rk, "claim_review", {"agent_id": agent, "wait_seconds": 0})["claimed"]
    err = _refusal(_sign(client, rk, agent, item_id, POINTS + [mark], commit=NEW_HEAD))
    assert err.get("rule_id") == "review.not_checked_settled", err
    assert NEW_HEAD[:12] in err["message"]
    # The mark at B is stored: signing again without it is still refused.
    err = _refusal(_sign(client, rk, agent, item_id, POINTS, commit=NEW_HEAD))
    assert err.get("rule_id") == "review.not_checked_settled", err

    r = client.post(f"/api/items/{item_id}/settle-not-checked",
                    json={"point": "tests pass", "reason": "passes on my Mac at B"},
                    headers=auth)
    assert r.status_code == 200 and r.json()["unsettled"] == [], r.text
    out = _mcp(client, rk, "sign_off", {"id": item_id, "agent_id": agent, "commit": NEW_HEAD,
                                        "evidence": POINTS, "waive": WAIVE})
    assert out["status"] == "done", out
    body = gh.posted()[-1]["body"]
    assert "passes on my Mac at B" in body and "passes on my Mac at A" not in body


def test_a_mark_without_a_commit_is_refused(client, request_, gh):
    item_id, rk, agent = request_
    res = _call(client, rk, "sign_off", {
        "id": item_id, "agent_id": agent, "waive": WAIVE,
        "evidence": POINTS + [{"kind": "note", "not_checked": "tests pass", "detail": "x"}]})
    err = _refusal(res)
    assert err.get("rule_id") == "review.not_checked_settled" and "no commit" in err["message"]


def test_a_command_with_a_backtick_is_refused(client, auth):
    client.post("/api/projects", json={"name": "Alpha"}, headers=auth)
    r = _no_ci(client, auth, command="make test `whoami`")
    assert r.status_code == 422 and "backtick" in r.text, r.text
    assert _no_ci(client, auth, command="make test $(whoami)").status_code == 200


def test_a_run_of_a_longer_command_is_not_a_run_of_the_named_one(client, auth, request_, gh,
                                                                 ci_wait):
    """GRPH-3052 review nit: the named command is matched whole, not as a substring."""
    item_id, rk, agent = request_
    assert _no_ci(client, auth, command="make test").status_code == 200
    lint = {"kind": "test", "detail": "make test-lint: 9 passed", "passed": 9, "failed": 0}
    err = _refusal(_sign(client, rk, agent, item_id, POINTS + [lint]))
    assert err.get("rule_id") == "review.no_ci_run_recorded", err
    assert _status(item_id) == "review"
    ok = {"kind": "test", "detail": "make test: 9 passed", "passed": 9, "failed": 0}
    out = _mcp(client, rk, "sign_off", {"id": item_id, "agent_id": agent, "commit": HEAD,
                                        "evidence": POINTS + [ok], "waive": WAIVE})
    assert out["status"] == "done", out


def test_names_command_matches_the_whole_command():
    from app.services.outside_review import names_command
    assert names_command("make test: 3 passed", "make test")
    assert names_command("ran `make test` at abc: 3 passed", "make test")
    assert names_command("make test", "make test")
    assert not names_command("make test-lint: 3 passed", "make test")
    assert not names_command("xmake test: 3 passed", "make test")
    assert not names_command("make test.sh: 3 passed", "make test")

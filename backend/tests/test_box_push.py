"""GRPH-1454: the org-view push is counts and rates, once per sync, replay-stable."""
import httpx
import pytest

from app.models import Project, RuleToggle, utcnow
from app.services import box_push
from app.services.rule_toggles import LibraryRule

RULE = "review.sabotage_required"
_ALLOWED_RULE = {"rule_id", "state", "profile_state", "overrides", "adoption", "observations", "effect"}
_ALLOWED_EFFECT = {"status", "value", "n", "min_n", "reason"}
_SECRET = "SECRET TITLE SHOULD NOT SHIP"
_PROSE = "not enough data (2 of 10 sign-offs after adoption)"


def _db():
    from app.db import SessionLocal
    return SessionLocal()


def _install(monkeypatch):
    rule = LibraryRule(
        id=RULE, stage="review", title=_SECRET, summary="prose that must not leave the box",
        enforcement="advisory", enforcer=None, default_on=True)
    bad = LibraryRule(
        id="Not A Slug", stage="review", title=_SECRET, summary="no",
        enforcement="enforced", enforcer=None, default_on=True)
    monkeypatch.setattr(box_push.rule_toggles, "LIBRARY", {rule.id: rule, bad.id: bad})

    def resolve(db, rule_id, project_id):
        return {"on": {"value": True}}

    def project_counts(db, rule_id, project_id):
        return {"overrides": [object(), object()]}

    def project_effect(db, project_id, rule_id):
        if project_id == "north":
            after = {"status": "insufficient", "value": None, "n": 2, "min_n": 10,
                     "n_band": "1-9", "reason": _PROSE}
        else:
            after = {"status": "measured", "value": 0.25, "n": 40, "min_n": 10,
                     "n_band": "10+", "reason": "measured prose must not ship"}
        return {"rules": [{"title": _SECRET, "escape_rate": {"after": after},
                           "items": ["GRPH-1"]}]}

    monkeypatch.setattr(box_push.rule_toggles, "resolve", resolve)
    monkeypatch.setattr(box_push.rule_measure, "project_counts", project_counts)
    monkeypatch.setattr(box_push.rule_measure, "project_effect", project_effect)
    monkeypatch.setattr(box_push.rule_measure, "project_profile", lambda *a, **k: None)
    _console(monkeypatch, {"hosted_mode": True, "signup_mode": "invite"})
    box_push.reset_refusal()


class _Config:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


def _console(monkeypatch, config):
    """What the console's `/api/config` says. The default is an older console."""
    probes = []

    def get(url, headers=None, timeout=None):
        probes.append(url)
        return _Config(config)

    monkeypatch.setattr(box_push.httpx, "get", get)
    return probes


def _projects(db):
    db.add(Project(id="north", name="North", tag="ZZN"))
    db.add(Project(id="south", name="South", tag="ZZS"))
    db.add(Project(id="dup-a", name="Shared", tag="ZZA"))
    db.add(Project(id="dup-b", name="Shared", tag="ZZB"))
    db.commit()


class _Ok:
    status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return {"record": "box_push", "published": True}


def test_multi_project_push_is_counts_and_rates_only(client, monkeypatch):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    body = box_push.build_box_push(db)
    assert body["record"] == "box_push"
    names = [p["project"] for p in body["projects"]]
    assert "North" in names and "South" in names
    assert "Shared" not in names
    assert len(names) == len(set(names))
    dumped = str(body)
    assert _SECRET not in dumped and _PROSE not in dumped
    assert "n_band" not in dumped and "GRPH-1" not in dumped
    assert "measured prose" not in dumped
    by_name = {p["project"]: p for p in body["projects"]}
    north = by_name["North"]["rules"]
    assert len(north) == 1 and north[0]["rule_id"] == RULE
    assert set(north[0]) == _ALLOWED_RULE
    assert set(north[0]["effect"]) == _ALLOWED_EFFECT
    assert north[0]["state"] == "advisory"
    assert north[0]["profile_state"] is None
    assert north[0]["overrides"] == 2
    assert north[0]["adoption"] == 1.0
    assert north[0]["observations"] == 0
    assert north[0]["effect"] == {
        "status": "insufficient", "value": None, "n": 2, "min_n": 10,
        "reason": "below_minimum_n"}
    south = by_name["South"]["rules"][0]
    assert south["effect"]["status"] == "measured"
    assert south["effect"]["value"] == 0.25
    assert south["effect"]["reason"] is None
    db.close()


def test_a_box_with_no_projects_does_not_post(monkeypatch):
    posts = []
    monkeypatch.setattr(box_push.httpx, "post", lambda *a, **k: posts.append(1))
    box_push.reset_refusal()
    db = _db()
    try:
        assert box_push.push_box_view(db, cloud_url="https://c", api_key="k") == {
            "pushed": False, "reason": "no projects"}
        assert posts == []
    finally:
        db.close()


def test_replay_reuses_the_idempotency_key(client, monkeypatch):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    sent = []

    def post(url, json=None, headers=None, timeout=None):
        sent.append((url, json, headers))
        return _Ok()

    monkeypatch.setattr(box_push.httpx, "post", post)
    first = box_push.push_box_view(db, cloud_url="https://console.example/", api_key="k")
    second = box_push.push_box_view(db, cloud_url="https://console.example/", api_key="k")
    assert first["pushed"] is True and second["pushed"] is True
    assert len(sent) == 2
    assert sent[0][0] == "https://console.example/api/sync/box-push"
    assert sent[0][2]["X-API-Key"] == "k"
    assert sent[0][2]["Idempotency-Key"] == sent[1][2]["Idempotency-Key"]
    assert sent[0][2]["Idempotency-Key"] == box_push.payload_key(sent[0][1])
    assert first["idempotency_key"] == sent[0][2]["Idempotency-Key"]
    db.close()


def test_a_network_error_is_resent_in_full(client, monkeypatch):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    calls = {"n": 0}

    def post(*a, **k):
        calls["n"] += 1
        raise httpx.ConnectError("down")

    monkeypatch.setattr(box_push.httpx, "post", post)
    with pytest.raises(httpx.ConnectError):
        box_push.push_box_view(db, cloud_url="https://c", api_key="k")
    with pytest.raises(httpx.ConnectError):
        box_push.push_box_view(db, cloud_url="https://c", api_key="k")
    assert calls["n"] == 2
    db.close()


def test_a_refusal_is_logged_and_not_retried_until_the_payload_changes(client, monkeypatch, caplog):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    sent = []

    class Refused:
        status_code = 422

        def json(self):
            return {"detail": "no", "failures": [
                {"project": "North", "field": "rules.0.effect.reason", "detail": "prose"}]}

        def raise_for_status(self):
            raise AssertionError("a 422 is recorded, not raised")

    def post(url, json=None, headers=None, timeout=None):
        sent.append(json)
        return Refused()

    monkeypatch.setattr(box_push.httpx, "post", post)
    caplog.set_level("WARNING", logger="graphban.box_push")
    first = box_push.push_box_view(db, cloud_url="https://c", api_key="k")
    assert first["pushed"] is False and first["refused"] is True
    assert first["failures"][0]["project"] == "North"
    assert "North" in caplog.text
    assert "rules.0.effect.reason" in caplog.text
    again = box_push.push_box_view(db, cloud_url="https://c", api_key="k")
    assert again["repeated"] is True
    assert len(sent) == 1
    db.add(Project(id="later", name="Later", tag="ZZL"))
    db.commit()
    third = box_push.push_box_view(db, cloud_url="https://c", api_key="k")
    assert third["refused"] is True and third.get("repeated") is not True
    assert len(sent) == 2
    assert "Later" in [p["project"] for p in sent[1]["projects"]]
    db.close()


# ---- GRPH-1675: counts and publish flags, only for a console that advertises them ----------

_COUNT_KEYS = {"items", "open_claims", "active_agents"}
_STATUS_KEYS = {"backlog", "next", "in_progress", "review", "done", "blocked"}


def _tracker(db):
    """North: 2 backlog, 1 next, 1 in_progress (live lease), 1 review (live review lease),
    1 in_progress whose lease expired, 1 done. One live agent, one offline, one dismissed."""
    from datetime import datetime, timedelta, timezone

    from app.models import Agent, Item

    now = datetime.now(timezone.utc)
    old = now - timedelta(days=1)
    rows = [("backlog", None, None, None, None), ("backlog", None, None, None, None),
            ("next", None, None, None, None), ("in_progress", "a-live", now, None, None),
            ("review", None, None, "a-live", now), ("in_progress", "a-gone", old, None, None),
            ("done", None, None, None, None)]
    for n, (status, by, at, rby, rat) in enumerate(rows, start=1):
        db.add(Item(id=f"north-{n}", project_id="north", number=n, title=_SECRET,
                    status=status, claimed_by=by, claimed_at=at,
                    review_claimed_by=rby, review_claimed_at=rat))
    db.add(Agent(id="a-live", project_id="north", number=1, label="SECRET AGENT LABEL",
                 last_seen_at=now))
    db.add(Agent(id="a-gone", project_id="north", number=2, label="gone", last_seen_at=old))
    db.add(Agent(id="a-dismissed", project_id="north", number=3, label="d", last_seen_at=now,
                 dismissed_at=now))
    south = db.get(Project, "south")
    south.publish_specs = False
    db.commit()


def _push(monkeypatch, db, config):
    sent = []

    def post(url, json=None, headers=None, timeout=None):
        sent.append(json)
        return _Ok()

    monkeypatch.setattr(box_push.httpx, "post", post)
    probes = _console(monkeypatch, config)
    out = box_push.push_box_view(db, cloud_url="https://console.example/", api_key="k")
    assert out["pushed"] is True and len(sent) == 1
    return sent[0], probes


def test_a_console_advertising_counts_gets_the_trackers_numbers(client, monkeypatch):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    _tracker(db)
    body, probes = _push(monkeypatch, db, {"features": ["box_push_counts"]})
    assert probes == ["https://console.example/api/config"]
    by_name = {p["project"]: p for p in body["projects"]}
    north = by_name["North"]
    assert set(north["counts"]) == _COUNT_KEYS
    assert north["counts"]["items"] == {"backlog": 2, "next": 1, "in_progress": 2,
                                        "review": 1, "done": 1, "blocked": 0}
    assert north["counts"]["open_claims"] == 2
    assert north["counts"]["active_agents"] == 1
    assert north["publishing"] == {"specs": True, "item_digests": True}
    assert by_name["South"]["publishing"] == {"specs": False, "item_digests": True}
    assert by_name["South"]["counts"]["items"] == dict.fromkeys(_STATUS_KEYS, 0)
    for entry in body["projects"]:
        counts = entry["counts"]
        values = list(counts["items"].values()) + [counts["open_claims"], counts["active_agents"]]
        assert all(type(v) is int and v >= 0 for v in values)
        assert all(type(v) is bool for v in entry["publishing"].values())
    dumped = str(body)
    for leak in (_SECRET, "SECRET AGENT LABEL", "north-", "a-live", "a-gone"):
        assert leak not in dumped
    # Counts and publication are separate advertisements. This console asked for counts only.
    assert "publication" not in body
    db.close()


@pytest.mark.parametrize("config", [
    {"features": {"box_push_counts": True}},
    {"capabilities": ["box_push_counts"]},
    {"box_push_counts": True},
])
def test_each_advertisement_shape_turns_counts_on(client, monkeypatch, config):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    body, _ = _push(monkeypatch, db, config)
    assert all("counts" in p and "publishing" in p for p in body["projects"])
    db.close()


class _StrictOldConsole:
    """A console that predates GRPH-1675: it refuses any project field it does not know."""
    status_code = 200

    def __init__(self, body):
        known = {"project", "rules"}
        extra = sorted({k for p in body["projects"] for k in p} - known)
        if extra:
            self.status_code = 422
            self.failures = [{"field": f, "detail": "unknown field"} for f in extra]

    def raise_for_status(self):
        pass

    def json(self):
        return {"failures": getattr(self, "failures", [])}


@pytest.mark.parametrize("config", [
    {"hosted_mode": True, "signup_mode": "invite"},
    {"features": ["something_else"]},
    {"features": {"box_push_counts": False}},
    None,
])
def test_an_older_console_gets_the_push_without_the_new_fields(client, monkeypatch, config):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    _tracker(db)
    sent = []

    def post(url, json=None, headers=None, timeout=None):
        sent.append(json)
        return _StrictOldConsole(json)

    monkeypatch.setattr(box_push.httpx, "post", post)
    if config is None:
        def get(*a, **k):
            raise httpx.ConnectError("config unreadable")
        monkeypatch.setattr(box_push.httpx, "get", get)
    else:
        _console(monkeypatch, config)
    out = box_push.push_box_view(db, cloud_url="https://c", api_key="k")
    assert out["pushed"] is True, out
    assert all(set(p) == {"project", "rules"} for p in sent[0]["projects"])
    assert "publication" not in sent[0]
    db.close()


def test_a_console_config_that_is_not_200_means_the_old_shape(client, monkeypatch):
    db = _db()
    _projects(db)
    _install(monkeypatch)

    class NotFound:
        status_code = 404

        def json(self):
            return {"features": ["box_push_counts"]}

    monkeypatch.setattr(box_push.httpx, "get", lambda *a, **k: NotFound())
    assert box_push.console_accepts_counts("https://c") is False
    db.close()


# ---- GBC-279: build version and push failure ------------------------------------------

import re as _re
from datetime import datetime, timezone

from app.models import SyncProject
from app.version import __version__

_TOP = {"record", "projects", "build", "failing"}
_FAILING_KEYS = {"since", "stage", "reason", "attempts"}


class _FakeConsole:
    """The console's box-push contract: 422 on what it refuses, a receipt otherwise."""

    def __init__(self, capabilities):
        self.capabilities = capabilities
        self.bodies = []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.bodies.append(json)
        gated = "box_build" in self.capabilities
        bad = set(json) - _TOP
        if ("build" in json or "failing" in json) and not gated:
            bad.add("ungated")
        if "build" in json and (not isinstance(json["build"], dict)
                                or set(json["build"]) - {"version", "git_sha"}):
            bad.add("build")
        f = json.get("failing")
        if isinstance(f, dict):
            if set(f) - _FAILING_KEYS or not _re.match(r"^[a-z][a-z0-9_-]{0,63}$", f["stage"]) \
                    or len(f["reason"]) > 280:
                bad.add("failing")
        status = 422 if bad else 200
        caps = list(self.capabilities)

        class R:
            status_code = status

            def raise_for_status(self):
                pass

            def json(self):
                return {"detail": "no", "failures": []} if bad else {
                    "record": "box_push", "capabilities": caps}
        return R()


def _gated_setup(monkeypatch, capabilities):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    fake = _FakeConsole(capabilities)
    monkeypatch.setattr(box_push.httpx, "post", fake)
    return db, fake


def _go(db):
    return box_push.push_box_view(db, cloud_url="https://c", api_key="k")


def _sync_row(db, result, reason=None, project="north"):
    row = db.get(SyncProject, project) or SyncProject(local_project_id=project, cloud_project_id="c")
    row.last_push_result, row.last_push_reason = result, reason
    row.last_push_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    db.add(row)
    db.commit()


def test_build_rides_once_the_receipt_names_box_build(client, monkeypatch):
    db, fake = _gated_setup(monkeypatch, ["box_build"])
    _go(db)  # first push: capability not yet seen
    assert "build" not in fake.bodies[0] and "failing" not in fake.bodies[0]
    assert _go(db)["pushed"] is True
    body = fake.bodies[1]
    assert body["build"]["version"] == __version__
    assert set(body["build"]) <= {"version", "git_sha"}
    assert body["failing"] is None  # gated, never failed: null, not omitted
    db.close()


def test_a_legacy_key_never_sends_build_or_failing(client, monkeypatch):
    db, fake = _gated_setup(monkeypatch, [])
    _go(db)
    _go(db)
    assert all(set(b) == {"record", "projects"} for b in fake.bodies)
    db.close()


@pytest.mark.parametrize("result", ["refused", "unknown"])
def test_a_failed_project_push_is_reported_then_cleared(client, monkeypatch, result):
    db, fake = _gated_setup(monkeypatch, ["box_build"])
    _go(db)
    _sync_row(db, result, "x" * 400)
    _go(db)
    failing = fake.bodies[-1]["failing"]
    assert set(failing) == {"since", "stage", "reason"}
    assert failing["stage"] == "project_push"
    assert failing["since"] == "2026-01-01T00:00:00Z"
    assert failing["reason"] == "x" * 280
    _sync_row(db, "ok")
    _go(db)
    assert fake.bodies[-1]["failing"] is None
    db.close()


def test_a_refused_triage_or_spec_report_is_not_a_failing_box(client, monkeypatch):
    """A full sync tail where the console 422s the triage-decision report and the spec
    revision report: neither makes the box failing."""
    from app.services import code_sync, triage
    from app.services import prds as prd_svc

    db, fake = _gated_setup(monkeypatch, ["box_build"])
    prd = prd_svc.create_prd(db, title="Mine", project_id="north")
    cur = prd_svc.body_hash(prd_svc.get_prd(db, prd.id).body)
    _sync_row(db, "ok")
    refused: list[str] = []

    class Resp:
        def __init__(self, status, body=None):
            self.status_code, self._body = status, body

        def json(self):
            return self._body

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("no", request=None, response=None)

    def get(url, params=None, headers=None, timeout=None):
        if url.endswith("/api/config"):
            return Resp(200, {"features": ["specs"]})
        if url.endswith("/api/sync/specs") and params["project"] == "North":
            return Resp(200, {"revisions": [{"id": 7, "prd_id": prd.id, "base_hash": cur,
                                             "body_markdown": "# Mine\n\n## Overview\n\nnew\n",
                                             "author": "Dana"}]})
        if url.endswith("/api/sync/specs"):
            return Resp(200, {})
        if url.endswith(triage.DECISIONS_FEATURE_PATH) and params["project"] == "North":
            return Resp(200, {"decisions": [{"id": "d1", "author": {"name": "Mo"}}]})
        if url.endswith(triage.DECISIONS_FEATURE_PATH):
            return Resp(200, {"decisions": []})
        return Resp(404)

    def post(url, json=None, headers=None, timeout=None, params=None):
        if url.endswith("/api/sync/box-push"):
            return fake(url, json=json, headers=headers, timeout=timeout)
        if url.endswith("/applied"):
            refused.append(url)
            return Resp(422, {"detail": "no"})
        return Resp(404)

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "request", lambda *a, **k: Resp(404))
    monkeypatch.setattr(code_sync, "link_status", lambda _db: {"linked": True})
    code_sync._sync_tail(db, "https://c", "k")  # receipt names box_build
    code_sync._sync_tail(db, "https://c", "k")  # gated push after both reports were refused
    code_sync._sync_tail(db, "https://c", "k")  # and again after the second refusals
    assert any(u.endswith("/api/sync/specs/applied") for u in refused)
    assert any(u.endswith(triage.DECISIONS_FEATURE_PATH + "/applied") for u in refused)
    db.expire_all()
    assert db.get(SyncProject, "north").last_push_result == "ok"
    gated = [b for b in fake.bodies if "failing" in b]
    assert len(gated) == 2 and all(b["failing"] is None for b in gated)  # null, never omitted
    db.close()


@pytest.mark.parametrize("sha,sent", [("0123abcd" * 5, True), ("unknown", False),
                                      ("abc", False), ("zz" * 10, False)])
def test_git_sha_rides_only_when_known_and_valid(client, monkeypatch, sha, sent):
    from app.config import settings

    monkeypatch.setattr(type(settings), "resolved_git_sha", property(lambda self: sha))
    db, fake = _gated_setup(monkeypatch, ["box_build"])
    _go(db)
    _go(db)
    build = fake.bodies[-1]["build"]
    assert build["version"] == __version__
    assert build.get("git_sha") == (sha if sent else None)
    assert ("git_sha" in build) is sent
    db.close()


def test_since_is_the_start_of_a_run_that_began_before_the_gate(client, monkeypatch):
    db, fake = _gated_setup(monkeypatch, ["box_build"])
    _sync_row(db, "refused", "first")  # 2026-01-01, before box_build is seen
    _go(db)
    assert "failing" not in fake.bodies[0]
    row = db.get(SyncProject, "north")
    row.last_push_at = datetime(2026, 1, 5, tzinfo=timezone.utc)  # a later failed attempt
    row.last_push_reason = "again"
    db.commit()
    _go(db)
    failing = fake.bodies[-1]["failing"]
    assert failing["since"] == "2026-01-01T00:00:00Z" and failing["reason"] == "again"
    db.close()


# ---- GRPH-2262: one publication record, only when the console advertises it ---------------

_PUB_KEYS = {"destination", "publishing", "commit", "result"}
_DEST_KEYS = {"state", "source", "url", "path", "branch", "empty"}
_CRED_PATH = "/var/graphban/CREDFILE-9f3a-SHOULD-NOT-SHIP"
_CRED_BYTES = "BYTES-9f3a-SECRET"


def _serve_org(db, *, publishing: bool):
    """A linked-shaped destination this deployment has received, plus a credential that
    must not leave. Publishing on or off is the switch, written directly: the report reads
    the row, it does not turn the switch on."""
    from app.services.sync_storage import get_config

    row = get_config(db)
    row.destination_source = "org"
    row.received_url = "https://git.example/org/policy.git"
    row.received_branch = "policy"
    row.publish_enabled = publishing
    row.credential_mode = "file"
    row.credential_path = _CRED_PATH
    db.commit()


def test_a_console_advertising_publication_gets_the_deployment_facts(client, monkeypatch, tmp_path):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    secret = tmp_path / "cred"
    secret.write_text(_CRED_BYTES)
    _serve_org(db, publishing=True)
    from app.services.sync_storage import get_config
    row = get_config(db)
    row.credential_path = str(secret)
    db.commit()
    body, probes = _push(monkeypatch, db, {"features": ["box_push_publication"]})
    assert probes == ["https://console.example/api/config"]
    pub = body["publication"]
    assert set(pub) == _PUB_KEYS
    assert set(pub["destination"]) == _DEST_KEYS
    assert pub["destination"]["state"] == "configured"
    assert pub["destination"]["source"] == "org"
    assert pub["destination"]["url"] == "https://git.example/org/policy.git"
    assert pub["destination"]["path"] == ""
    assert pub["destination"]["branch"] == "policy"
    assert pub["destination"]["empty"] is None
    assert pub["publishing"] == "on"
    assert pub["commit"] is None
    assert pub["result"] == "not_run"
    assert "not_reported" not in str(pub)
    dumped = str(body)
    assert str(secret) not in dumped and _CRED_BYTES not in dumped and _CRED_PATH not in dumped
    assert "credential" not in pub and "credential" not in pub["destination"]
    for entry in body["projects"]:
        assert "counts" not in entry and "publishing" not in entry
    db.close()


def test_publishing_off_is_reported_as_off(client, monkeypatch):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    _serve_org(db, publishing=False)
    body, _ = _push(monkeypatch, db, {"capabilities": ["box_push_publication"]})
    assert body["publication"]["publishing"] == "off"
    assert body["publication"]["result"] == "not_run"
    assert "not_reported" not in str(body["publication"])
    assert _CRED_PATH not in str(body)
    db.close()


def test_a_finished_push_is_what_the_record_sends(client, monkeypatch):
    """After a push has finished, `commit` and `result` are the stored ones (`record_push`),
    not the not_run/null constants. A later failure keeps the commit and sends its word."""
    from app.services.sync_storage import record_push

    db = _db()
    _projects(db)
    _install(monkeypatch)
    _serve_org(db, publishing=True)
    record_push(db, {"result": "published", "commit": "abc123def456"})
    body, _ = _push(monkeypatch, db, {"features": ["box_push_publication"]})
    assert body["publication"]["commit"] == "abc123def456"
    assert body["publication"]["result"] == "published"

    record_push(db, {"result": "rejected", "reason": f"push to {_CRED_PATH} refused"})
    body, _ = _push(monkeypatch, db, {"features": ["box_push_publication"]})
    assert body["publication"]["commit"] == "abc123def456"
    assert body["publication"]["result"] == "rejected"
    assert _CRED_PATH not in str(body)
    db.close()


def test_an_unconfigured_destination_names_the_empty_field(client, monkeypatch):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    body, _ = _push(monkeypatch, db, {"box_push_publication": True})
    dest = body["publication"]["destination"]
    assert dest["state"] == "unconfigured"
    assert dest["empty"] == "path"
    assert dest["url"] == "" and dest["path"] == "" and dest["branch"] == ""
    assert body["publication"]["publishing"] == "off"
    assert body["publication"]["result"] == "not_run"
    assert body["publication"]["commit"] is None
    db.close()


def test_the_fake_enforces_the_contract(client, monkeypatch):
    db, fake = _gated_setup(monkeypatch, ["box_build"])
    for extra in ({"build": None}, {"failing": {"since": "s", "stage": "Bad Stage", "reason": "r"}},
                  {"failing": {"since": "s", "stage": "project_push", "reason": "r",
                               "last_ok_at": "t"}}):
        assert fake("u", json={"record": "box_push", "projects": [], **extra}).status_code == 422
    legacy = _FakeConsole([])
    assert legacy("u", json={"record": "box_push", "projects": [], "failing": None}).status_code == 422
    db.close()


# ---- GRPH-P121: the weekly work summary rides the sync, gated on `work_summary` ----------

from datetime import datetime, timedelta, timezone  # noqa: E402

from app.models import AttemptTelemetry, Item, SyncProject  # noqa: E402
from app.services import code_sync, work_summary  # noqa: E402
from app.services.harness import week_of  # noqa: E402

# A Wednesday: the current ISO week is 2026-W50.
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
CELL = dict(tier_requested="cheap", tier_source="decider", vendor="anthropic", model="haiku")


class _Receipt:
    status_code = 200

    def __init__(self, caps, status=200):
        self.caps = caps
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("boom", request=None, response=None)

    def json(self):
        return {"record": "box_push", "published": True, "capabilities": self.caps}


def _summary_box(monkeypatch, *, advertise=True, answer=None, caps=None):
    """A linked box with one mapped project (`ws`) and one local-only project (`local`).

    Attempts in the current week, 30 weeks back and 60 weeks back; an item done 8 weeks
    back. Returns the list every work-summary POST lands in."""
    db = _db()
    db.add(Project(id="ws", name="Summary", tag="ZWS"))
    db.add(Project(id="local", name="Local only", tag="ZLO"))
    db.flush()
    db.add(SyncProject(local_project_id="ws", cloud_project_id="cp-ws"))
    for i, back in enumerate((0, 30, 60)):
        db.add(AttemptTelemetry(
            id=f"at-sum-{i}", project_id="ws", outcome="signed_off",
            derived_at=NOW - timedelta(weeks=back), tokens_in=100, tokens_out=10, **CELL))
    db.add(AttemptTelemetry(id="at-sum-local", project_id="local", outcome="signed_off",
                            derived_at=NOW, **CELL))
    db.add(Item(id="it-sum-1", project_id="ws", number=1, title=_SECRET, status="done",
                created_at=NOW - timedelta(weeks=8, hours=2),
                done_at=NOW - timedelta(weeks=8)))
    db.commit()
    db.close()
    box_push.reset_refusal()
    monkeypatch.setattr(code_sync, "_console_auth",
                        lambda db: ("https://c", {"Authorization": "Bearer tok"}))
    posts = []

    def post(url, json=None, headers=None, timeout=None):
        posts.append({"url": url, "json": json, "headers": headers})
        return answer(len(posts)) if answer else _Receipt([])

    monkeypatch.setattr(box_push.httpx, "post", post)
    box_push._read_receipt(_Receipt(
        caps if caps is not None
        else ["box_build", "work_summary"] if advertise else ["box_build"]))
    return posts


def _weeks(posts):
    return [p["json"]["week"] for p in posts]


def _recent(n):
    return [week_of(NOW - timedelta(weeks=b)) for b in range(n - 1, -1, -1)]


def test_work_summary_not_advertised_sends_nothing(_clean_database, monkeypatch):
    posts = _summary_box(monkeypatch, advertise=False)
    db = _db()
    try:
        assert box_push.push_work_summary(db, now=NOW) is None
        assert posts == []
    finally:
        db.close()


def test_work_summary_first_push_backfills_52_weeks_then_sends_the_9_week_window(
        _clean_database, monkeypatch):
    posts = _summary_box(monkeypatch)
    db = _db()
    try:
        out = box_push.push_work_summary(db, now=NOW)
        # Every week of the recent 9, plus the one older week inside 52 that has rows; the
        # week 60 back is outside the first push's reach.
        expect = [week_of(NOW - timedelta(weeks=30))] + _recent(9)
        assert _weeks(posts) == expect
        assert out == {"sent": [{"project_id": "ws", "weeks": 10}], "errors": []}
        for p in posts:
            assert p["url"] == "https://c/api/sync/work-summary"
            assert p["headers"]["X-Cloud-Project"] == "cp-ws"
            assert p["headers"]["Authorization"] == "Bearer tok"
            assert set(p["json"]) <= {"record", "week", "attempts", "item_counts"}
            assert _SECRET not in str(p["json"]) and "it-sum" not in str(p["json"])
        by_week = {p["json"]["week"]: p["json"] for p in posts}
        current = by_week[week_of(NOW)]
        (cell,) = current["attempts"]
        assert "week" not in cell
        assert cell["tokens_in"] == 100 and cell["tokens_attempts"] == 1
        assert {k: cell[k] for k in CELL} == CELL
        assert by_week[week_of(NOW - timedelta(weeks=8))]["item_counts"]["items_done"] == 1
        # A recent week with nothing: measured zeros, its attempt cells cleared.
        quiet = by_week[week_of(NOW - timedelta(weeks=3))]
        assert "attempts" not in quiet
        assert quiet["item_counts"] == {"items_created": 0, "items_done": 0,
                                        "created_to_done_count": 0}

        posts.clear()
        box_push.push_work_summary(db, now=NOW)
        assert _weeks(posts) == _recent(9)
    finally:
        db.close()


def test_work_summary_box_switch_off_sends_nothing(_clean_database, monkeypatch):
    from app.config import settings

    posts = _summary_box(monkeypatch)
    monkeypatch.setattr(settings, "work_summary_push", False)
    db = _db()
    try:
        assert box_push.push_work_summary(db, now=NOW) is None
        assert posts == []
    finally:
        db.close()


def test_work_summary_failed_push_is_retried_with_fresh_rows(_clean_database, monkeypatch):
    # The third request is refused: the project is not marked backfilled, and the next sync
    # recomputes the whole first window from the box's data as it is then.
    calls = []

    def answer(_n):
        calls.append(1)
        return _Receipt([], status=422 if len(calls) == 3 else 200)

    posts = _summary_box(monkeypatch, answer=answer)
    db = _db()
    try:
        out = box_push.push_work_summary(db, now=NOW)
        assert len(posts) == 3 and out["sent"] == [] and out["errors"][0]["project_id"] == "ws"
        db.add(AttemptTelemetry(id="at-sum-late", project_id="ws", outcome="bounced",
                                derived_at=NOW, **CELL))
        db.commit()
        posts.clear()
        box_push.push_work_summary(db, now=NOW)
        assert len(posts) == 10
        (cell,) = posts[-1]["json"]["attempts"]
        assert cell["attempts_finished"] == 2 and cell["bounced"] == 1
        # The late attempt stored no tokens: its count is not raised, nothing is sent as 0.
        assert cell["tokens_attempts"] == 1 and cell["tokens_in"] == 100
    finally:
        db.close()


def test_box_push_receipt_opens_and_closes_the_work_summary_gate(_clean_database, monkeypatch):
    db = _db()
    try:
        _projects(db)
        _install(monkeypatch)
        receipts = [["box_push_counts", "work_summary"], ["box_push_counts"]]
        monkeypatch.setattr(box_push.httpx, "post",
                            lambda *a, **k: _Receipt(receipts.pop(0)))
        box_push.push_box_view(db, cloud_url="https://c", api_key="k")
        assert box_push.work_summary_seen() is True
        db.add(Project(id="west", name="West", tag="ZZW"))  # a new payload, not a replay
        db.commit()
        box_push.push_box_view(db, cloud_url="https://c", api_key="k")
        assert box_push.work_summary_seen() is False
    finally:
        db.close()


def test_work_summary_needs_a_deployment_credential(_clean_database, monkeypatch):
    posts = _summary_box(monkeypatch)

    def unlinked(db):
        raise code_sync.NotLinked("no link")

    monkeypatch.setattr(code_sync, "_console_auth", unlinked)
    db = _db()
    try:
        assert box_push.push_work_summary(db, now=NOW) == {
            "sent": [], "skipped": "no deployment credential"}
        assert posts == []
    finally:
        db.close()


def test_work_summary_window_is_bounded_to_its_weeks(_clean_database, monkeypatch):
    _summary_box(monkeypatch)
    db = _db()
    try:
        bodies = work_summary.weekly_bodies(db, "ws", now=NOW, weeks=9)
        assert [b["week"] for b in bodies] == _recent(9)
    finally:
        db.close()


# ---- the call site: the summary rides the sync, after the box push whose receipt gates it ---

_BOX_PUSH = "/api/sync/box-push"
_SUMMARY = "/api/sync/work-summary"


def _summary_sync(monkeypatch, capabilities):
    """The `_summary_box` data behind a console that answers the box push with a receipt
    listing `capabilities`. The rest of the sync tail is stubbed out: only the box push and
    the summary run. Returns every POST the sync makes, in order."""
    _summary_box(monkeypatch, advertise=False)
    _install(monkeypatch)  # resets the seen capabilities: the gate starts shut
    for name in ("_pull_rules_on_sync", "_publish_specs_on_sync", "_pull_specs_on_sync",
                 "_sync_choice_on_sync", "_publish_digests_on_sync", "_push_people_on_sync",
                 "_pull_triage_on_sync", "_pull_destination_on_sync"):
        monkeypatch.setattr(code_sync, name, lambda *_a, **_k: None)
    posts = []

    def post(url, json=None, headers=None, timeout=None):
        posts.append({"url": url, "json": json, "headers": headers})
        return _Receipt(capabilities if url.endswith(_BOX_PUSH) else [])

    monkeypatch.setattr(httpx, "post", post)
    return posts


def _paths(posts):
    return ["/api/" + p["url"].split("/api/", 1)[1] for p in posts]


def test_a_sync_sends_the_work_summary_after_the_box_push_that_advertised_it(
        _clean_database, monkeypatch):
    # The whole key-path sync: graph batch, box push, then the summary. Nothing opened the
    # gate before this sync, so the summary rides on the receipt this sync's box push got.
    posts = _summary_sync(monkeypatch, ["box_build", "work_summary"])
    db = _db()
    try:
        out = code_sync.push(db, project_id="ws", cloud_url="https://c", api_key="k")
        paths = _paths(posts)
        summaries = [p for p in posts if p["url"].endswith(_SUMMARY)]
        # The recent 9 weeks always go, whatever today's date makes of the older rows.
        assert len(summaries) >= 9
        assert paths.count(_BOX_PUSH) == 1
        assert paths.index(_BOX_PUSH) < paths.index(_SUMMARY)
        # One request at a time, nothing else in between.
        first = paths.index(_SUMMARY)
        assert paths[first:first + len(summaries)] == [_SUMMARY] * len(summaries)
        for p in summaries:
            assert p["url"] == "https://c" + _SUMMARY
            assert p["headers"] == {"Authorization": "Bearer tok", "X-Cloud-Project": "cp-ws"}
            assert p["json"]["record"] == "work_summary"
        assert out["box"]["pushed"] is True
        assert out["work_summary"] == {
            "sent": [{"project_id": "ws", "weeks": len(summaries)}], "errors": []}
    finally:
        db.close()


def test_a_sync_whose_receipt_does_not_advertise_it_sends_no_work_summary(
        _clean_database, monkeypatch):
    posts = _summary_sync(monkeypatch, ["box_build"])
    # An earlier receipt had opened the gate. This sync's box push comes first and its
    # receipt shuts it, so the summary that follows sends nothing.
    box_push._read_receipt(_Receipt(["box_build", "work_summary"]))
    db = _db()
    try:
        out = code_sync._sync_tail(db, "https://c", "k")
        assert _paths(posts) == [_BOX_PUSH]
        assert out["box"]["pushed"] is True
        assert "work_summary" not in out
    finally:
        db.close()


def test_a_sync_with_the_box_switch_off_sends_no_work_summary(_clean_database, monkeypatch):
    from app.config import settings

    posts = _summary_sync(monkeypatch, ["box_build", "work_summary"])
    monkeypatch.setattr(settings, "work_summary_push", False)
    db = _db()
    try:
        out = code_sync._sync_tail(db, "https://c", "k")
        assert _paths(posts) == [_BOX_PUSH]
        assert box_push.work_summary_seen() is True
        assert "work_summary" not in out
    finally:
        db.close()


# ---- GRPH-2365: recompute on every push, one push at a time ------------------------------

from app.config import settings as _settings  # noqa: E402

_pg = pytest.mark.skipif(_settings.is_sqlite,
                         reason="advisory locks are Postgres-only; SQLite is one process")


def _two_syncs_at_once(monkeypatch):
    """Start a second work-summary push while the first is held mid-POST, add an attempt
    while the second waits, then let both finish. Returns what the console saw."""
    import threading

    _summary_box(monkeypatch)
    box_push._summary_backfilled.add("ws")
    state = {"in_flight": 0, "max": 0, "posts": []}
    lock = threading.Lock()
    first_started = threading.Event()
    release_first = threading.Event()

    def post(url, json=None, headers=None, timeout=None):
        with lock:
            state["in_flight"] += 1
            state["max"] = max(state["max"], state["in_flight"])
            state["posts"].append(json)
        if not first_started.is_set():
            first_started.set()
            release_first.wait(5)
        with lock:
            state["in_flight"] -= 1
        return _Receipt([])

    monkeypatch.setattr(box_push.httpx, "post", post)
    results = {}

    def run(name):
        s = _db()
        try:
            results[name] = box_push.push_work_summary(s, now=NOW)
        finally:
            s.close()

    first = threading.Thread(target=run, args=("first",))
    first.start()
    assert first_started.wait(5)
    second = threading.Thread(target=run, args=("second",))
    second.start()
    # Data that lands while the second sync waits is in what the second sync sends.
    db = _db()
    try:
        db.add(AttemptTelemetry(id="at-sum-while-waiting", project_id="ws", outcome="bounced",
                                derived_at=NOW, tokens_in=7, tokens_out=3, **CELL))
        db.commit()
    finally:
        db.close()
    second.join(0.3)
    state["second_waited"] = second.is_alive()
    release_first.set()
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()
    state["results"] = results
    return state


def _assert_one_push_at_a_time(state):
    assert state["second_waited"], "the second push must wait for the first"
    assert state["max"] == 1
    assert len(state["posts"]) == 18
    assert state["results"]["first"]["sent"] == state["results"]["second"]["sent"] == [
        {"project_id": "ws", "weeks": 9}]
    (cell,) = state["posts"][-1]["attempts"]
    assert cell["attempts_finished"] == 2 and cell["tokens_in"] == 107


def test_two_syncs_never_push_the_work_summary_at_once(_clean_database, monkeypatch):
    # Two sync requests on one worker: the second waits for the first, so no POST is ever
    # in flight alongside another, and the waiting push reads the box only once it runs.
    _assert_one_push_at_a_time(_two_syncs_at_once(monkeypatch))


@_pg
def test_two_workers_never_push_the_work_summary_at_once(_clean_database, monkeypatch):
    # Two sync requests on two uvicorn workers. Each worker has its own `_summary_lock`,
    # so here the thread lock excludes nobody and only the Postgres lock can queue them.
    import contextlib

    monkeypatch.setattr(box_push, "_summary_lock", contextlib.nullcontext())
    _assert_one_push_at_a_time(_two_syncs_at_once(monkeypatch))


@_pg
def test_work_summary_push_holds_the_box_wide_lock_only_while_it_pushes(
        _clean_database, monkeypatch):
    # What another worker's session sees: the push slot is taken while a POST is in flight
    # and free again once the push returns, also after a push whose every request failed.
    from sqlalchemy import create_engine, text

    def try_lock(conn):
        got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"),
                           {"k": box_push._SUMMARY_PUSH_KEY}).scalar()
        if got:
            conn.execute(text("SELECT pg_advisory_unlock(:k)"),
                         {"k": box_push._SUMMARY_PUSH_KEY})
        return got

    other = create_engine(_settings.database_url)
    seen = []

    def answer(n):
        with other.connect() as conn:
            seen.append(try_lock(conn))
        if n > 9:
            raise httpx.ConnectError("console unreachable")
        return _Receipt([])

    _summary_box(monkeypatch, answer=answer)
    box_push._summary_backfilled.add("ws")
    db = _db()
    try:
        with other.connect() as conn:
            assert try_lock(conn) is True
        assert box_push.push_work_summary(db, now=NOW)["sent"] == [
            {"project_id": "ws", "weeks": 9}]
        assert seen == [False] * 9
        with other.connect() as conn:
            assert try_lock(conn) is True
        assert box_push.push_work_summary(db, now=NOW)["errors"]
        assert seen == [False] * 10
        with other.connect() as conn:
            assert try_lock(conn) is True
    finally:
        db.close()
        other.dispose()


def test_work_summary_sends_whole_values_so_a_count_falling_to_zero_arrives_as_zero(
        _clean_database, monkeypatch):
    # Replace, never delta: the week whose item was done shows items_done 1, and once the
    # item is reopened the next push sends that week's measured 0, not a -1 and not nothing.
    posts = _summary_box(monkeypatch)
    week = week_of(NOW - timedelta(weeks=8))
    db = _db()
    try:
        box_push.push_work_summary(db, now=NOW)
        assert {p["json"]["week"]: p["json"] for p in posts}[week]["item_counts"][
            "items_done"] == 1
        item = db.get(Item, "it-sum-1")
        item.status, item.done_at = "next", None
        db.commit()
        posts.clear()
        box_push.push_work_summary(db, now=NOW)
        counts = {p["json"]["week"]: p["json"] for p in posts}[week]["item_counts"]
        assert counts["items_done"] == 0 and counts["created_to_done_count"] == 0
        assert "created_to_done_seconds" not in counts
    finally:
        db.close()


def test_work_summary_push_omits_an_unreported_token_count_never_sends_zero(
        _clean_database, monkeypatch):
    # The acceptance bar of GRPH-2365, at the wire: a cell whose attempts reported no tokens
    # carries its measured count (0) and no token sums at all.
    posts = _summary_box(monkeypatch)
    db = _db()
    try:
        db.add(AttemptTelemetry(id="at-sum-notok", project_id="ws", outcome="signed_off",
                                derived_at=NOW - timedelta(weeks=1), tier_requested="frontier",
                                tier_source="decider", vendor="anthropic", model="opus"))
        db.commit()
        box_push.push_work_summary(db, now=NOW)
        body = {p["json"]["week"]: p["json"] for p in posts}[week_of(NOW - timedelta(weeks=1))]
        (cell,) = body["attempts"]
        assert cell["attempts_finished"] == 1 and cell["tokens_attempts"] == 0
        assert "tokens_in" not in cell and "tokens_out" not in cell
        assert "wall_seconds" not in cell and cell["wall_attempts"] == 0
    finally:
        db.close()


_V2_KINDS = {"gate_rows", "line_rows", "attention_rows", "delivery_rows"}


@pytest.mark.parametrize("caps", [["work_summary_v2"], ["work_summary", "work_summary_v2"]])
def test_v2_advertised_sends_every_v1_row_and_the_four_v2_kinds(
        _clean_database, monkeypatch, caps):
    posts = _summary_box(monkeypatch, caps=caps)
    db = _db()
    try:
        assert box_push.push_work_summary(db, now=NOW)["errors"] == []
        assert posts
        for p in posts:
            assert _V2_KINDS <= set(p["json"])
            assert "item_counts" in p["json"]
            assert _SECRET not in str(p["json"])
        current = {p["json"]["week"]: p["json"] for p in posts}[week_of(NOW)]
        assert current["attempts"][0]["tokens_in"] == 100
    finally:
        db.close()


def test_only_work_summary_advertised_sends_the_v1_shape(_clean_database, monkeypatch):
    posts = _summary_box(monkeypatch, caps=["work_summary"])
    db = _db()
    try:
        box_push.push_work_summary(db, now=NOW)
        assert posts
        for p in posts:
            assert not _V2_KINDS & set(p["json"])
    finally:
        db.close()


def test_the_off_switch_stops_v2_too(_clean_database, monkeypatch):
    from app.config import settings

    posts = _summary_box(monkeypatch, caps=["work_summary_v2"])
    monkeypatch.setattr(settings, "work_summary_push", False)
    db = _db()
    try:
        assert box_push.push_work_summary(db, now=NOW) is None
        assert posts == []
    finally:
        db.close()


# ---- GRPH-2373 (GRPH-P121 "A link added later"): a late `fixes` link at the wire -------------

_SIGNED_RULE = "review.sabotage_required"   # a library rule marked high


def _late_link_box(client, auth, monkeypatch):
    """The v2 summary box plus a second mapped project (cloud id `cp-late`) a key can write:
    an item first signed off 20 days before NOW (2026-W47), with `_SIGNED_RULE` enforcing at
    that moment, and a fix filed 14 days after that sign-off (W49) and done in the current
    week (W50). Nothing links the two yet. Returns the posts list and that project's key."""
    from app.models import Event

    posts = _summary_box(monkeypatch, caps=["work_summary_v2"])
    pid = client.post("/api/projects", json={"name": "Late link"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "late-linker", "project_id": pid},
                      headers=auth).json()["plaintext"]
    signed_off = NOW - timedelta(days=20)
    db = _db()
    db.add(SyncProject(local_project_id=pid, cloud_project_id="cp-late"))
    db.add(Item(id="it-late-signed", project_id=pid, number=1, title=_SECRET, status="done",
                kind="feature", created_at=signed_off - timedelta(days=2), done_at=signed_off))
    db.add(Item(id="it-late-fix", project_id=pid, number=2, title=_SECRET, status="done",
                kind="fix", created_at=signed_off + timedelta(days=14),
                done_at=NOW - timedelta(hours=1)))
    db.flush()
    db.add(Event(ts=signed_off, actor_type="apikey", surface="mcp", action="sign_off",
                 target_type="", target_id=db.get(Item, "it-late-signed").key, project_id=pid,
                 meta={"rules": {_SIGNED_RULE: "enforce"}}))
    db.commit()
    db.close()
    return posts, key


def _pushed(posts, cloud="cp-late"):
    """Push once, on a session closed before anything else writes; the bodies that push
    sent for the project the console knows as `cloud`, by week."""
    posts.clear()
    db = _db()
    try:
        assert box_push.push_work_summary(db, now=NOW)["errors"] == []
    finally:
        db.close()
    return {p["json"]["week"]: p["json"] for p in posts
            if p["headers"]["X-Cloud-Project"] == cloud}


def _tool(client, key, name, args):
    import json

    r = client.post("/api/mcp", headers={"X-API-Key": key}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args}})
    out = r.json()["result"]
    assert not out.get("isError"), out
    return json.loads(out["content"][0]["text"])


def test_a_fixes_link_added_20_days_after_sign_off_moves_the_sign_off_week_on_the_next_push(
        client, auth, monkeypatch):
    """GRPH-P121 "A link added later", at the wire. A `fixes` link set by hand (`link_items`)
    20 days after an item's sign-off raises the SIGN-OFF week's `fixes_after_signoff` on the
    next push and no other week's; `unlink_items` lowers it again and the push sends the
    measured 0. The fix stays in `fixes_created` / `fixes_done` of the weeks it was created
    and done, linked or not. Each of those pushes is the 9-week window, nothing older. A link
    removed and added again, even by two calls, counts once.
    Sabotage: stop `gate_rows` reading `links.fixes_after_signoff`, count the fix in the week
    it was filed, send the count only when it is above 0, or count every link row in
    `links.fixes_against`, and this fails."""
    posts, key = _late_link_box(client, auth, monkeypatch)
    signed_week, filed_week, now_week = (
        week_of(NOW - timedelta(days=20)), week_of(NOW - timedelta(days=6)), week_of(NOW))
    assert len({signed_week, filed_week, now_week}) == 3

    def gate(bodies, week):
        return {(r["source"], r["rule_id"], r["level"]): r for r in bodies[week]["gate_rows"]}

    def fixes_elsewhere(bodies):
        return {w: r for w, b in bodies.items() if w != signed_week
                for r in b["gate_rows"] if r.get("fixes_after_signoff")}

    def line(bodies):
        return {w: (r["fixes_created"], r["fixes_done"])
                for w, b in bodies.items() for r in b["line_rows"]}

    _pushed(posts)                                 # the first push: the 52-week backfill
    before = _pushed(posts)
    row = gate(before, signed_week)[("rule", _SIGNED_RULE, "enforce")]
    assert row == {"source": "rule", "rule_id": _SIGNED_RULE, "level": "enforce",
                   "risk_class": "high", "refusals": 0, "refusals_then_changed": 0,
                   "refusals_then_unchanged": 0, "signed_off_items": 1,
                   "fixes_after_signoff": 0}
    fix_weeks = {filed_week: (1, 0), now_week: (0, 1)}
    assert line(before) == fix_weeks

    # The link is added by hand, today: 20 days after the sign-off.
    _tool(client, key, "link_items", {"a": "it-late-fix", "b": "it-late-signed",
                                      "type": "fixes"})
    linked = _pushed(posts)
    assert list(linked) == _recent(work_summary.RECENT_WEEKS)
    assert gate(linked, signed_week)[("rule", _SIGNED_RULE, "enforce")] == {
        **row, "fixes_after_signoff": 1}
    assert fixes_elsewhere(linked) == {}           # not the week the fix was filed or linked
    assert line(linked) == fix_weeks               # the fix still counts where it was

    # Removed while the week is still in the window: the next push lowers it to a sent 0.
    assert _tool(client, key, "unlink_items", {
        "a": "it-late-fix", "b": "it-late-signed", "type": "fixes"}) == {"removed": 1}
    unlinked = _pushed(posts)
    assert gate(unlinked, signed_week)[("rule", _SIGNED_RULE, "enforce")] == row
    assert "fixes_after_signoff" in gate(unlinked, signed_week)[
        ("rule", _SIGNED_RULE, "enforce")]
    assert fixes_elsewhere(unlinked) == {} and line(unlinked) == fix_weeks

    # Removed and added again, and then set a second time by another call: two link rows
    # for one pair are one fix, so the next push counts it once.
    link_ids = {_tool(client, key, "link_items", {
        "a": "it-late-fix", "b": "it-late-signed", "type": "fixes"})["id"] for _ in range(2)}
    assert len(link_ids) == 2
    relinked = _pushed(posts)
    assert gate(relinked, signed_week)[("rule", _SIGNED_RULE, "enforce")] == {
        **row, "fixes_after_signoff": 1}
    assert fixes_elsewhere(relinked) == {} and line(relinked) == fix_weeks
    assert all(_SECRET not in str(b) and "it-late" not in str(b)
               for b in (*before.values(), *linked.values(), *unlinked.values(),
                         *relinked.values()))


# ---- GBC-652 / GRPH-2910: the rule's level --------------------------------------------


class _LevelConsole:
    """The contract's `level`: `observe` | `enforce`, refused unless advertised, never null."""

    def __init__(self, capabilities):
        self.capabilities = capabilities
        self.bodies = []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.bodies.append(json)
        sent = [r for p in json["projects"] for r in p["rules"] if "level" in r]
        bad = bool(sent) and ("rule_level" not in self.capabilities or any(
            r["level"] not in ("observe", "enforce") for r in sent))
        caps = list(self.capabilities)

        class R:
            status_code = 422 if bad else 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"detail": "no", "failures": []} if bad else {
                    "record": "box_push", "capabilities": caps}
        return R()


def _level_setup(monkeypatch, capabilities):
    db = _db()
    _projects(db)
    _install(monkeypatch)
    rule = LibraryRule(id=RULE, stage="review", title="t", summary="s",
                       enforcement="enforced", enforcer=None, default_on=True)
    monkeypatch.setattr(box_push.rule_toggles, "LIBRARY", {rule.id: rule})

    def resolve(db, rule_id, project_id):
        row = db.query(RuleToggle).filter_by(rule_id=rule_id, project_id=project_id).first()
        return {"on": {"value": True if row is None else row.on}}

    monkeypatch.setattr(box_push.rule_toggles, "resolve", resolve)
    fake = _LevelConsole(capabilities)
    monkeypatch.setattr(box_push.httpx, "post", fake)
    return db, fake


def _north(body):
    return next(p for p in body["projects"] if p["project"] == "North")["rules"][0]


def test_an_observing_rule_is_pushed_on_at_observe_and_a_switch_rides_the_next_push(
        client, monkeypatch):
    db, fake = _level_setup(monkeypatch, ["rule_level"])
    row = RuleToggle(rule_id=RULE, project_id="north", on=True, observing_since=utcnow())
    db.add(row)
    db.commit()
    _go(db)  # first push: capability not yet seen
    assert "level" not in _north(fake.bodies[0])
    assert _go(db)["pushed"] is True
    assert (_north(fake.bodies[1])["state"], _north(fake.bodies[1])["level"]) == ("on", "observe")

    row.observing_since = None  # switched to enforce, with no gate activity
    db.commit()
    assert _go(db)["pushed"] is True
    assert (_north(fake.bodies[2])["state"], _north(fake.bodies[2])["level"]) == ("on", "enforce")

    row.observing_since = utcnow()
    db.commit()
    _go(db)
    assert _north(fake.bodies[3])["level"] == "observe"

    row.on, row.observing_since = False, None
    db.commit()
    _go(db)
    assert _north(fake.bodies[4])["state"] == "off"
    assert "level" not in _north(fake.bodies[4])
    db.close()


def test_a_console_without_rule_level_is_never_sent_level(client, monkeypatch):
    db, fake = _level_setup(monkeypatch, ["box_build"])
    _go(db)
    _go(db)
    assert all("level" not in r for b in fake.bodies for p in b["projects"] for r in p["rules"])
    db.close()


def test_each_scan_category_capability_is_read_on_its_own(client, monkeypatch):
    """GRPH-3163: one receipt capability per repository-wide scan category."""
    db, fake = _gated_setup(monkeypatch, ["scan_secrets", "scan_config", "scan_unknown"])
    assert box_push.scan_categories_seen(db) == frozenset()
    _go(db)
    assert box_push.scan_categories_seen(db) == frozenset({"secrets", "config"})
    fake.capabilities = []
    _go(db)
    assert box_push.scan_categories_seen(db) == frozenset()
    box_push.reset_refusal()
    db.close()

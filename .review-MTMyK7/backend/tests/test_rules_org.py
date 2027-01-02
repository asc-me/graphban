"""PRD-P63 S4 (GRPH-1264): oversight profiles and org recommendations (D6, D11, D13)."""
import pytest
from sqlalchemy import select

from app.models import RuleToggle
from app.services import rule_pack as P
from app.services import rule_toggles as T
from app.services import rules as R
from app.services import rules_org as RO
from app.services import rules_recommend as rr
from tests.test_rule_toggles import RULE, _as_http, _db, _login, _owner, _put_org, _set_plan, _toggles

OTHER = "review.evidence_attached"


@pytest.fixture()
def org(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "hosted_mode", True)
    monkeypatch.setattr(T, "LIBRARY", {})
    for rid in (RULE, OTHER):
        T.register(T.LibraryRule(
            id=rid, stage="review", title=rid, summary="s", enforcement="enforced",
            enforcer=R.Enforcer("doc", "x"), default_on=False, default_params={"n": 1}))
    monkeypatch.setattr(P, "CURRENT", P.Pack(
        "t", "1.0.0", "1.0.0", "0.0.0", {}, {},
        {"standard": {"id": "standard", "title": "Standard", "version": "1",
                      "rules": {RULE: {"state": "on", "params": {"n": 3}},
                                OTHER: {"state": "on"}}},
         "bad": {"id": "bad", "rules": {RULE: {"state": "on"}, "nope.rule": {"state": "on"}}}},
        [{"observation": "predicate_exempted", "rule": RULE, "weight": 2}]))
    rr.clear_cache()
    RO.clear_cache()
    owner = _login(client, "alex@ascme-labs.com")
    o = client.post("/api/orgs", json={"name": "Acme"}, headers=owner).json()
    ps = [client.post("/api/projects", json={"name": f"P{i}"}, headers=owner).json()["id"]
          for i in range(3)]
    _set_plan(o["id"], "team")
    return {"owner": owner, "id": o["id"], "ps": ps}


def _url(org, tail):
    return f"/api/orgs/{org['id']}/rules/{tail}"


def _apply(client, org, pid="standard", reason="adopt"):
    """Org profile apply through the service. The product route is the console's."""
    db = _db()
    try:
        return _as_http(lambda: RO.apply_profile(
            db, _owner(db), org["id"], pid, reason=reason))
    finally:
        db.close()


def _org_toggle(org, rule_id, body):
    return _put_org(None, org, body, rule_id=rule_id)


def test_apply_pins_locked_values_in_every_project_with_audit(client, org):
    r = _apply(client, org)
    assert r.status_code == 200, r.text
    assert r.json()["applied"] == sorted([RULE, OTHER])
    for pid in org["ps"]:
        t = _toggles(client, {"owner": org["owner"]}, pid)[RULE]
        assert t["on"] == {"value": True, "source": "org"}
        assert t["params"]["value"] == {"n": 3} and t["locked"] is True
    from app.models import Event

    db = _db()
    try:
        acts = [e.action for e in db.query(Event).order_by(Event.id)
                if e.action in ("set_rule_toggle", "apply_rule_profile")]
    finally:
        db.close()
    assert acts.count("set_rule_toggle") == 2 and acts.count("apply_rule_profile") == 1


def test_profile_naming_an_unenforceable_rule_applies_nothing(client, org):
    r = _apply(client, org, "bad")
    assert r.status_code == 422 and "nope.rule" in r.text
    assert _toggles(client, {"owner": org["owner"]}, org["ps"][0])[RULE]["on"]["source"] \
        == "platform default"


def test_apply_needs_reason_unknown_profile_and_plan(client, org):
    assert _apply(client, org, reason="").status_code == 422
    assert _apply(client, org, "ghost").status_code == 404
    _set_plan(org["id"], "free")
    assert _apply(client, org).status_code == 402
    assert client.get(_url(org, "recommended"), headers=org["owner"]).status_code == 402
    assert client.get(_url(org, "profiles/standard/drift"), headers=org["owner"]).status_code == 402


def test_drift_clean_then_weakening_when_a_locked_pin_is_turned_off(client, org):
    _apply(client, org)
    d = client.get(_url(org, "profiles/standard/drift"), headers=org["owner"]).json()
    assert d["state"] == "clean" and d["drift"] == []
    # The lock stays on, so only the on -> off check can report this.
    _org_toggle(org, RULE, {"on": False, "reason": "loosen"})
    assert _toggles(client, {"owner": org["owner"]}, org["ps"][0])[RULE]["locked"] is True
    d = client.get(_url(org, "profiles/standard/drift"), headers=org["owner"]).json()
    assert d["state"] == "drifted" and len(d["drift"]) == 3
    assert {(x["rule_id"], x["kind"]) for x in d["drift"]} == {(RULE, "weakening")}
    assert not any("unlocked" in x["detail"] for x in d["drift"])


def test_list_profiles(client, org):
    db = _db()
    try:
        r = RO.list_profiles(db, _owner(db), org["id"])
    finally:
        db.close()
    assert r["pack_loaded"] and {p["id"] for p in r["profiles"]} == {"standard", "bad"}


def test_org_min_projects_is_the_larger_of_two_and_a_fifth():
    assert [RO.org_min_projects(n) for n in (0, 1, 5, 10, 11, 30)] == [2, 2, 2, 2, 3, 6]


def _observe(pid, n=2):
    from app.models import Observation

    db = _db()
    try:
        for i in range(n):
            db.add(Observation(project_id=pid, kind="predicate_exempted", stage="review",
                               dedupe_key=f"k{i}", ref={}))
        db.commit()
    finally:
        db.close()


def test_org_recommendation_needs_the_floor_of_projects(client, org):
    _observe(org["ps"][0])
    r = client.get(_url(org, "recommended"), headers=org["owner"]).json()
    assert r["suggestions"] == [] and r["org_min_projects"] == 2
    assert len(r["projects_without_observations"]) == 2  # absence is reported, not hidden
    _observe(org["ps"][1])
    r = client.get(_url(org, "recommended"), params={"refresh": True}, headers=org["owner"]).json()
    s = r["suggestions"]
    assert [x["rule_id"] for x in s] == [RULE] and s[0]["projects"] == 2
    assert r["age_seconds"] >= 0 and r["computed_at"]


def test_org_recommendation_drops_a_rule_the_org_has_on(client, org):
    _observe(org["ps"][0])
    _observe(org["ps"][1])
    _org_toggle(org, RULE, {"on": True, "reason": "adopt"})
    r = client.get(_url(org, "recommended"), params={"refresh": True}, headers=org["owner"]).json()
    assert r["suggestions"] == []


def test_org_recommendation_is_cached_weekly(client, org):
    client.get(_url(org, "recommended"), headers=org["owner"])
    _observe(org["ps"][0])
    _observe(org["ps"][1])
    rr.clear_cache()
    assert client.get(_url(org, "recommended"), headers=org["owner"]).json()["suggestions"] == []


def test_org_recommendation_drops_an_adopted_rule_without_a_refresh(client, org):
    _observe(org["ps"][0])
    _observe(org["ps"][1])
    assert [s["rule_id"] for s in client.get(
        _url(org, "recommended"), headers=org["owner"]).json()["suggestions"]] == [RULE]
    _org_toggle(org, RULE, {"on": True, "reason": "adopt"})
    assert client.get(_url(org, "recommended"), headers=org["owner"]).json()["suggestions"] == []
    _apply(client, org)  # adopting through a profile is read live too
    _org_toggle(org, RULE, {"on": False, "locked": False, "reason": "drop"})
    assert [s["rule_id"] for s in client.get(
        _url(org, "recommended"), headers=org["owner"]).json()["suggestions"]] == [RULE]


def test_drift_reports_a_removed_lock_as_weakening(client, org):
    _apply(client, org)
    _org_toggle(org, RULE, {"locked": False, "reason": "let projects choose"})
    d = client.get(_url(org, "profiles/standard/drift"), headers=org["owner"]).json()
    assert d["state"] == "drifted" and len(d["drift"]) == 3
    assert {(x["rule_id"], x["kind"]) for x in d["drift"]} == {(RULE, "weakening")}
    assert all("unlocked" in x["detail"] for x in d["drift"])


def test_drift_an_off_pin_turned_on_is_changed_not_weakening(client, org, monkeypatch):
    prof = P.CURRENT.profiles["standard"]
    monkeypatch.setitem(prof, "rules", {**prof["rules"], OTHER: {"state": "off"}})
    _apply(client, org)
    _org_toggle(org, OTHER, {"on": True, "reason": "tighten"})
    d = client.get(_url(org, "profiles/standard/drift"), headers=org["owner"]).json()
    assert {(x["rule_id"], x["kind"]) for x in d["drift"]} == {(OTHER, "changed")}


def _bad_last_pin(monkeypatch, pin):
    # OTHER sorts before RULE, so a write-as-you-go apply would land OTHER before RULE fails.
    assert OTHER < RULE
    monkeypatch.setitem(P.CURRENT.profiles["standard"], "rules",
                        {OTHER: {"state": "on"}, RULE: pin})


def test_apply_is_all_or_nothing_on_a_bad_param(client, org, monkeypatch):
    _bad_last_pin(monkeypatch, {"state": "on", "params": {"zzz": 1}})
    r = _apply(client, org)
    assert r.status_code == 422 and "zzz" in r.text
    for pid in org["ps"]:
        assert _toggles(client, {"owner": org["owner"]}, pid)[OTHER]["on"]["source"] \
            == "platform default"


def test_apply_is_all_or_nothing_on_a_bad_state(client, org, monkeypatch):
    _bad_last_pin(monkeypatch, {"state": "maybe"})
    r = _apply(client, org)
    assert r.status_code == 422 and "maybe" in r.text
    for pid in org["ps"]:
        assert _toggles(client, {"owner": org["owner"]}, pid)[OTHER]["on"]["source"] \
            == "platform default"


def test_profile_naming_an_unmeasured_rule_applies_nothing_and_drifts_unmeasured(client, org):
    T.register(T.LibraryRule(
        id="review.unmeasured", stage="review", title="u", summary="s", enforcement="enforced",
        enforcer=R.Enforcer("doc", "x"), default_on=False, default_params={},
        unmeasured_reason="no primitive"))
    P.CURRENT.profiles["um"] = {"id": "um", "rules": {OTHER: {"state": "on"},
                                                      "review.unmeasured": {"state": "on"}}}
    try:
        r = _apply(client, org, "um")
        assert r.status_code == 422 and "no primitive" in r.text
        assert _toggles(client, {"owner": org["owner"]}, org["ps"][0])[OTHER]["on"]["source"] \
            == "platform default"
        d = client.get(_url(org, "profiles/um/drift"), headers=org["owner"]).json()
        assert {"rule_id": "review.unmeasured", "project_id": None, "kind": "unmeasured",
                "detail": "the loaded library cannot enforce this rule"} in d["drift"]
    finally:
        P.CURRENT.profiles.pop("um")


def test_drift_unmeasured_for_a_rule_not_in_the_library(client, org):
    d = client.get(_url(org, "profiles/bad/drift"), headers=org["owner"]).json()
    assert d["state"] == "drifted"
    assert [x for x in d["drift"] if x["kind"] == "unmeasured"] == [
        {"rule_id": "nope.rule", "project_id": None, "kind": "unmeasured",
         "detail": "the loaded library cannot enforce this rule"}]


def test_drift_a_params_change_is_changed_with_a_params_detail(client, org):
    _apply(client, org)
    _org_toggle(org, RULE, {"on": True, "locked": True, "params": {"n": 7}, "reason": "retune"})
    d = client.get(_url(org, "profiles/standard/drift"), headers=org["owner"]).json()
    assert d["state"] == "drifted" and len(d["drift"]) == 3
    assert {(x["rule_id"], x["kind"]) for x in d["drift"]} == {(RULE, "changed")}
    assert all("pinned params" in x["detail"] for x in d["drift"])


def test_org_recommendation_floor_rises_to_a_fifth_of_active_projects(client, org, monkeypatch):
    for pid in org["ps"][:2]:
        _observe(pid)
    monkeypatch.setattr(RO, "active_projects", lambda db, oid: [f"x{i}" for i in range(11)])
    r = client.get(_url(org, "recommended"), headers=org["owner"]).json()
    assert r["org_min_projects"] == 3 and r["active_projects"] == 11
    assert r["suggestions"] == []  # 2 projects carry it, below a floor of 3


def test_active_projects_are_those_with_an_item_moved_in_30_days(client, org):
    from datetime import datetime, timedelta, timezone

    from app.models import Item

    db = _db()
    try:
        old = datetime.now(timezone.utc) - timedelta(days=31)
        new = datetime.now(timezone.utc) - timedelta(days=1)
        for i, (pid, at) in enumerate([(org["ps"][0], new), (org["ps"][1], old)]):
            db.add(Item(id=f"ACT-{i}", number=i + 1, project_id=pid, title="t", updated_at=at))
        db.commit()
        assert RO.active_projects(db, org["id"]) == [org["ps"][0]]
    finally:
        db.close()


def test_org_recommendation_recomputes_after_a_week_and_reports_its_age(client, org, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(RO.time, "monotonic", lambda: now[0])
    assert client.get(_url(org, "recommended"), headers=org["owner"]).json()["suggestions"] == []
    _observe(org["ps"][0])
    _observe(org["ps"][1])
    rr.clear_cache()
    now[0] += 3600
    r = client.get(_url(org, "recommended"), headers=org["owner"]).json()
    assert r["suggestions"] == [] and r["age_seconds"] == 3600
    now[0] += RO.CACHE_TTL_SECONDS
    r = client.get(_url(org, "recommended"), headers=org["owner"]).json()
    assert [s["rule_id"] for s in r["suggestions"]] == [RULE] and r["age_seconds"] == 0


@pytest.mark.parametrize("plan,code", [("enterprise", 200), ("free", 402)])
def test_profiles_and_drift_are_plan_gated(client, org, plan, code):
    from app.errors import QuotaExceeded
    _set_plan(org["id"], plan)
    db = _db()
    try:
        if code == 200:
            assert RO.list_profiles(db, _owner(db), org["id"])["pack_loaded"]
        else:
            with pytest.raises(QuotaExceeded):
                RO.list_profiles(db, _owner(db), org["id"])
    finally:
        db.close()
    # Drift stays on the product. The profile list moved to the console.
    assert client.get(_url(org, "profiles/standard/drift"), headers=org["owner"]).status_code == code


# ---- apply to one project (GRPH-1291, D11, D13) -------------------------------------------

def _apply_project(client, org, pid, profile="standard", reason="adopt", headers=None):
    return client.post(f"/api/rules/profiles/{profile}/apply", params={"project_id": pid},
                       json={"reason": reason}, headers=headers or org["owner"])


def test_apply_to_one_project_sets_toggles_and_audits_once(client, org):
    p, other = org["ps"][0], org["ps"][1]
    r = _apply_project(client, org, p)
    assert r.status_code == 200, r.text
    assert r.json()["applied"] == sorted([RULE, OTHER])
    t = _toggles(client, {"owner": org["owner"]}, p)[RULE]
    assert t["on"] == {"value": True, "source": "project"}
    assert t["params"]["value"] == {"n": 3} and t["locked"] is False
    assert _toggles(client, {"owner": org["owner"]}, other)[RULE]["on"]["value"] is False
    from app.models import Event

    db = _db()
    evs = db.query(Event).filter(Event.action == "apply_rule_profile").all()
    assert len(evs) == 1 and evs[0].project_id == p
    assert evs[0].meta["profile"] == "standard" and evs[0].meta["profile_version"] == "1"


def test_apply_to_a_project_is_refused_whole_when_the_org_locks_a_rule(client, org):
    # Lock the rule that sorts LAST, so a write loop that refuses per rule would already have
    # written OTHER: only the up-front lock check keeps the apply from being half done.
    assert OTHER < RULE
    _org_toggle(org, RULE, {"on": False, "locked": True, "reason": "freeze"})
    p = org["ps"][0]
    r = _apply_project(client, org, p)
    assert r.status_code == 409, r.text
    assert RULE in r.text and OTHER not in r.json()['detail'].split('locked')[1]
    toggles = _toggles(client, {"owner": org["owner"]}, p)
    assert toggles[OTHER]["on"]["source"] != "project"
    assert toggles[RULE]["on"]["value"] is False


def _apply_body(client, org, pid, body, headers=None):
    return client.post("/api/rules/profiles/standard/apply", params={"project_id": pid},
                       json={"reason": "adopt", **body}, headers=headers or org["owner"])


def test_apply_except_leaves_a_rule_and_drift_reads_it_as_intended(client, org):
    p = org["ps"][0]
    r = _apply_body(client, org, p, {"except": [RULE]})
    assert r.status_code == 200, r.text
    assert r.json()["applied"] == [OTHER] and r.json()["excepted"] == [RULE]
    assert _toggles(client, {"owner": org["owner"]}, p)[RULE]["on"]["source"] != "project"
    ev = _events("apply_rule_profile")[-1].meta
    assert ev["exceptions"] == [RULE] and ev["skipped"] == [] and ev["profile_version"] == "1"
    d = client.get("/api/rules/profiles/standard/drift", params={"project_id": p},
                   headers=org["owner"]).json()
    assert d["state"] == "clean", d


def test_apply_except_refuses_a_rule_the_profile_does_not_pin(client, org):
    r = _apply_body(client, org, org["ps"][0], {"except": ["not.pinned"]})
    assert r.status_code == 422, r.text
    assert not _events("apply_rule_profile")


def test_apply_skip_locked_applies_the_rest_and_lists_the_skipped(client, org):
    _org_toggle(org, RULE, {"on": False, "locked": True, "reason": "freeze"})
    p = org["ps"][0]
    assert _apply_body(client, org, p, {}).status_code == 409
    r = _apply_body(client, org, p, {"skip_locked": True})
    assert r.status_code == 200, r.text
    assert r.json()["applied"] == [OTHER] and r.json()["skipped_locked"] == [RULE]
    toggles = _toggles(client, {"owner": org["owner"]}, p)
    assert toggles[RULE]["on"]["value"] is False
    assert _events("apply_rule_profile")[-1].meta["skipped"] == [RULE]
    d = client.get("/api/rules/profiles/standard/drift", params={"project_id": p},
                   headers=org["owner"]).json()
    assert d["state"] == "clean", d


def test_apply_writes_only_rules_that_differ(client, org):
    p = org["ps"][0]
    assert _apply_body(client, org, p, {}).json()["applied"] == sorted([RULE, OTHER])
    n = len(_events("set_rule_toggle"))
    r = _apply_body(client, org, p, {})
    assert r.status_code == 200 and r.json()["applied"] == []
    assert len(_events("set_rule_toggle")) == n


def test_apply_to_a_project_is_refused_for_an_api_key_or_the_engine(client, org):
    from fastapi import HTTPException

    from app.models import ApiKey

    db = _db()
    for actor in (ApiKey(id="k1", project_id=org["ps"][0]), ("engine", "recommend")):
        with pytest.raises(HTTPException) as e:
            RO.apply_project_profile(db, actor, org["ps"][0], "standard", reason="x")
        assert e.value.status_code == 403 and e.value.rule_id == T.PERSON_RULE


def test_project_drift_counts_a_changed_rule_once_and_flags_weakening(client, org):
    p = org["ps"][0]
    _apply_project(client, org, p)
    d = client.get("/api/rules/profiles/standard/drift", params={"project_id": p},
                   headers=org["owner"]).json()
    assert d["state"] == "clean" and d["differs_in"] == 0
    client.put(f"/api/rules/toggles/{RULE}", params={"project_id": p},
               json={"on": False, "params": {"n": 9}, "reason": "loosen"}, headers=org["owner"])
    d = client.get("/api/rules/profiles/standard/drift", params={"project_id": p},
                   headers=org["owner"]).json()
    assert d["differs_in"] == 1 and d["weakening"] == 1
    assert d["summary"] == "differs from Standard in 1 rule"
    assert d["drift"][0]["kind"] == "weakening"


# ---- offered profile updates (GRPH-1328) ---------------------------------------------------

def _newer_pack(monkeypatch):
    """Load a pack whose `standard` is v2: OTHER dropped (weakening), RULE's params changed."""
    cur = P.CURRENT
    prof = {"id": "standard", "title": "Standard", "version": "2",
            "rules": {RULE: {"state": "on", "params": {"n": 5}}}}
    monkeypatch.setattr(P, "CURRENT", P.Pack(
        cur.name, "1.1.0", cur.primitive_api, cur.min_server, {}, {},
        {**cur.profiles, "standard": prof}, cur.mappings))


def _events(*actions):
    from app.models import Event

    db = _db()
    try:
        return [e for e in db.query(Event).order_by(Event.id) if e.action in actions]
    finally:
        db.close()


def test_update_is_offered_with_diff_and_loading_writes_nothing(client, org, monkeypatch):
    _apply(client, org)
    before = len(_events("set_rule_toggle"))
    _newer_pack(monkeypatch)
    assert len(_events("set_rule_toggle")) == before  # loading wrote no toggle event
    assert _toggles(client, {"owner": org["owner"]}, org["ps"][1])[RULE]["params"]["value"] == {"n": 3}
    r = client.get(_url(org, "profiles/updates"), headers=org["owner"])
    assert r.status_code == 200, r.text
    (u,) = r.json()["updates"]
    assert (u["profile"], u["applied_version"], u["offered_version"]) == ("standard", "1", "2")
    by = {(d["rule_id"], d["change"]): d for d in u["diff"]}
    assert by[(OTHER, "removed")]["kind"] == "weakening"
    assert by[(RULE, "params_changed")]["to"] == {"n": 5}
    assert u["weakening"] == 1


def test_project_update_is_offered_and_accepted(client, org, monkeypatch):
    p = org["ps"][0]
    _apply_project(client, org, p)
    _newer_pack(monkeypatch)
    pr = client.get("/api/rules/profiles/updates", params={"project_id": p}, headers=org["owner"])
    assert [x["profile"] for x in pr.json()["updates"]] == ["standard"]
    r = client.post("/api/rules/profiles/standard/updates/accept", params={"project_id": p},
                    json={"reason": "go"}, headers=org["owner"])
    assert r.status_code == 200, r.text
    assert [e.meta["profile_version"] for e in _events("apply_rule_profile")] == ["1", "2"]


def test_never_applied_or_current_profile_is_not_offered(client, org, monkeypatch):
    _newer_pack(monkeypatch)
    assert client.get(_url(org, "profiles/updates"), headers=org["owner"]).json()["updates"] == []
    _apply(client, org)  # applies v2
    assert client.get(_url(org, "profiles/updates"), headers=org["owner"]).json()["updates"] == []


def test_accept_applies_once_with_the_new_version(client, org, monkeypatch):
    _apply(client, org)
    _newer_pack(monkeypatch)
    url = _url(org, "profiles/standard/updates/accept")
    assert client.post(url, json={"reason": ""}, headers=org["owner"]).status_code == 422
    assert client.post(url, json={"reason": "ok", "version": "9"}, headers=org["owner"]).status_code == 422
    r = client.post(url, json={"reason": "ok", "version": "2"}, headers=org["owner"])
    assert r.status_code == 200, r.text
    evs = _events("apply_rule_profile")
    assert [e.meta["profile_version"] for e in evs] == ["1", "2"]
    assert _toggles(client, {"owner": org["owner"]}, org["ps"][1])[RULE]["params"]["value"] == {"n": 5}
    assert client.get(_url(org, "profiles/updates"), headers=org["owner"]).json()["updates"] == []
    assert client.post(url, json={"reason": "again"}, headers=org["owner"]).status_code == 404


def test_accept_is_refused_for_a_key_or_engine_and_under_an_org_lock(client, org, monkeypatch):
    from fastapi import HTTPException

    from app.models import ApiKey

    p = org["ps"][0]
    _apply_project(client, org, p)
    _newer_pack(monkeypatch)
    db = _db()
    for actor in (ApiKey(id="k1", project_id=p), ("engine", "recommend")):
        with pytest.raises(HTTPException) as e:
            RO.accept_project_update(db, actor, p, "standard", reason="x")
        assert e.value.status_code == 403 and e.value.rule_id == T.PERSON_RULE
    _org_toggle(org, RULE, {"on": False, "locked": True, "reason": "freeze"})
    n = len(_events("apply_rule_profile"))
    r = client.post(f"/api/rules/profiles/standard/updates/accept", params={"project_id": p},
                    json={"reason": "go"}, headers=org["owner"])
    # Accept skips the rules the org locked rather than refusing (GRPH-1609).
    assert r.status_code == 200 and r.json()["skipped_locked"] == [RULE]
    assert len(_events("apply_rule_profile")) == n + 1


def test_updates_org_scope_is_plan_gated(client, org, monkeypatch):
    _apply(client, org)
    _set_plan(org["id"], "free")
    assert client.get(_url(org, "profiles/updates"), headers=org["owner"]).status_code == 402
    assert client.post(_url(org, "profiles/standard/updates/accept"), json={"reason": "x"},
                       headers=org["owner"]).status_code == 402


def test_applied_profiles_report_project_alone_and_inherited(client, org):
    a, b, c = org["ps"]

    def rows():
        db = _db()
        try:
            body = RO.applied_profiles(db, _owner(db), org["id"])
        finally:
            db.close()
        return {x["project_id"]: x for x in body["projects"]}

    assert all(x["profile"] is None and x["source"] is None for x in rows().values())
    assert _apply_project(client, org, a).status_code == 200
    got = rows()
    assert got[a]["profile"] == "standard" and got[a]["source"] == "project"
    assert got[a]["profile_version"] == "1"
    assert got[a]["drift_path"] == f"/api/rules/profiles/standard/drift?project_id={a}"
    assert got[b]["profile"] is None and got[c]["profile"] is None
    assert _apply(client, org).status_code == 200
    got = rows()
    assert all(x["profile"] == "standard" and x["source"] == "org" for x in got.values())
    d = client.get(got[a]["drift_path"], headers=org["owner"])
    assert d.status_code == 200 and d.json()["profile"] == "standard"


def test_applied_profiles_are_plan_gated(client, org):
    from app.errors import QuotaExceeded
    _set_plan(org["id"], "free")
    db = _db()
    try:
        with pytest.raises(QuotaExceeded):
            RO.applied_profiles(db, _owner(db), org["id"])
    finally:
        db.close()


def _org_sugg(client, org, **kw):
    return client.get(_url(org, "recommended"), headers=org["owner"], **kw).json()["suggestions"]


def test_org_dismissal_hides_restores_and_returns_on_new_evidence(client, org):
    _observe(org["ps"][0])
    _observe(org["ps"][1])
    sid = f"org.rule.{RULE}"
    assert [s["id"] for s in _org_sugg(client, org)] == [sid]
    d = _url(org, f"recommended/{sid}/dismiss")
    assert client.post(d, headers=org["owner"]).status_code == 204
    # read time, no ?refresh and no cache turnover needed
    assert _org_sugg(client, org) == []
    listed = client.get(_url(org, "recommended/dismissed"), headers=org["owner"]).json()
    assert [s["id"] for s in listed["suggestions"]] == [sid]
    # D10: dismissing wrote no toggle
    db = _db()
    try:
        assert db.query(RuleToggle).count() == 0
    finally:
        db.close()
    assert client.delete(d, headers=org["owner"]).status_code == 204
    assert client.delete(d, headers=org["owner"]).status_code == 404
    assert [s["id"] for s in _org_sugg(client, org)] == [sid]
    # dismiss again, then the evidence changes: it comes back
    client.post(d, headers=org["owner"])
    assert _org_sugg(client, org) == []
    _observe_more(org["ps"][0])
    rr.clear_cache()
    RO.clear_cache()
    client.get(_url(org, "recommended"), params={"refresh": True}, headers=org["owner"])
    assert [s["id"] for s in _org_sugg(client, org)] == [sid]
    assert client.get(_url(org, "recommended/dismissed"),
                      headers=org["owner"]).json()["suggestions"] == []


def test_org_dismissal_unknown_id_and_plan(client, org):
    _observe(org["ps"][0])
    _observe(org["ps"][1])
    assert client.post(_url(org, "recommended/org.rule.ghost/dismiss"),
                       headers=org["owner"]).status_code == 404
    _set_plan(org["id"], "free")
    assert client.post(_url(org, f"recommended/org.rule.{RULE}/dismiss"),
                       headers=org["owner"]).status_code == 402
    assert client.get(_url(org, "recommended/dismissed"), headers=org["owner"]).status_code == 402


def _observe_more(pid):
    from app.models import Observation

    db = _db()
    try:
        db.add(Observation(project_id=pid, kind="predicate_exempted", stage="review",
                           dedupe_key="extra", ref={}))
        db.commit()
    finally:
        db.close()


def test_a_list_param_that_loses_a_pinned_entry_is_weakening_and_adding_is_not():
    """GRPH-1629: drift kind for list params."""
    pinned = {"predicates": ["suite_green", "scans_clean"]}
    assert RO._loses_entries({"predicates": ["suite_green"]}, pinned) is True
    assert RO._loses_entries({"predicates": []}, pinned) is True
    assert RO._loses_entries({"predicates": ["suite_green", "scans_clean", "extra"]}, pinned) is False
    assert RO._loses_entries({"predicates": ["suite_green", "scans_clean"]}, pinned) is False


def _register_repo_path_rule(rid, params):
    """A repo-path rule whose pack template carries Graphban's own paths (GRPH-2087)."""
    T.register(T.LibraryRule(
        id=rid, stage="build", title=rid, summary="s", enforcement="enforced",
        enforcer=R.Enforcer("doc", "x"), default_on=False, default_params=params))


def test_drift_measures_a_state_only_engine_evidence_pin_against_the_blanked_default(client, org):
    _register_repo_path_rule(T.ENGINE_EVIDENCE_RULE,
                             {"path": "alembic/versions/", "engine": "postgres"})
    P.CURRENT.profiles["ev"] = {"id": "ev", "version": "1",
                                "rules": {T.ENGINE_EVIDENCE_RULE: {"state": "on"}}}
    try:
        r = _apply(client, org, "ev")
        assert r.status_code == 200, r.text
        d = client.get(_url(org, "profiles/ev/drift"), headers=org["owner"]).json()
        assert not any("pinned params" in x["detail"] for x in d["drift"]), d["drift"]
        assert d["state"] == "clean" and d["drift"] == []
    finally:
        P.CURRENT.profiles.pop("ev")


def test_drift_measures_a_generated_files_pin_against_the_blanked_default(client, org):
    # A profile apply refuses this rule (`_repo_specific_pins`), so pin it below that level —
    # an org toggle on and locked with no params — and read drift against a profile naming it.
    _register_repo_path_rule(T.GENERATED_FILES_RULE, {"paths": [".agents/skills/"]})
    P.CURRENT.profiles["gen"] = {"id": "gen", "version": "1",
                                 "rules": {T.GENERATED_FILES_RULE: {"state": "on"}}}
    try:
        assert _apply(client, org, "gen").status_code == 422
        r = _org_toggle(org, T.GENERATED_FILES_RULE,
                        {"on": True, "locked": True, "reason": "pin"})
        assert r.status_code == 200, r.text
        d = client.get(_url(org, "profiles/gen/drift"), headers=org["owner"]).json()
        assert not any("pinned params" in x["detail"] for x in d["drift"]), d["drift"]
        assert d["state"] == "clean" and d["drift"] == []
    finally:
        P.CURRENT.profiles.pop("gen")


# ---- a trial's rules observe (GRPH-2416 / PRD-P123) ----------------------------------------------
# `gban adopt --apply` ends with POST /rules/adopt-trial. The failure these exist for: a trial
# that blocks somebody's claim, review or merge on day one is a trial nobody keeps — so every
# rule it applies observes, a rule the repo already enforced itself (and the project had active)
# included.

EFFORT = "review.sabotage_required"
DONE = T.DONE_PREDICATES_RULE


@pytest.fixture()
def trial_pack(client, monkeypatch):
    from app.services import rule_proposals as RP
    monkeypatch.setattr(RP, "FILE_READER", lambda repo, path, commit: True)
    monkeypatch.setattr(T, "LIBRARY", {})
    for rid, params in ((EFFORT, {"min_effort": 0}), (DONE, {"predicates": []})):
        T.register(T.LibraryRule(id=rid, stage="review", title=rid, summary="s",
                                 enforcement="enforced", enforcer=R.Enforcer("doc", "x"),
                                 default_on=False, default_params=params))
    monkeypatch.setattr(P, "CURRENT", P.Pack(
        "t", "1.0.0", "1.0.0", "0.0.0", {EFFORT: {"primitive": "sabotage_receipt"}}, {},
        {"exploratory": {"id": "exploratory", "title": "Exploratory", "version": "1",
                         "rules": {EFFORT: {"state": "on", "params": {"min_effort": 1}}}},
         "standard": {"id": "standard", "title": "Standard", "version": "1",
                      "rules": {EFFORT: {"state": "on", "params": {"min_effort": 3}},
                                DONE: {"state": "on", "params": {"predicates": ["suite_green"]}}}}},
        []))


def _trial_finding(rule_id, params, path=".claude/settings.json"):
    return {"bucket": "proposed", "stage": "Review", "quote": f"{rule_id} {params}",
            "source": {"path": path, "lines": "1-2"},
            "proposal": {"kind": "tighten", "rule_id": rule_id, "params": params,
                         "citations": [{"kind": "file", "ref": {"path": path, "commit": "abc123",
                                                                 "lines": "1-2"}}]}}


def _trial_project(client, auth, findings):
    pid = client.post("/api/projects", json={"name": "Trial"}, headers=auth).json()["id"]
    r = client.post(f"/api/projects/{pid}/rules/import-runs",
                    json={"commit": "abc123", "findings": findings}, headers=auth)
    assert r.status_code == 201, r.text
    return pid, r.json()["id"]


def test_a_trial_applies_the_level_and_tightenings_and_every_rule_observes(client, auth,
                                                                           trial_pack):
    # The repo enforces sabotage at min_effort 5 itself: adopting must not make it enforcing.
    pid, run = _trial_project(client, auth, [_trial_finding(EFFORT, {"min_effort": 5}),
                                             _trial_finding(DONE, {"predicates": ["suite_green"]})])

    r = client.post(f"/api/projects/{pid}/rules/adopt-trial", json={"run_id": run}, headers=auth)

    assert r.status_code == 200, r.text
    out = r.json()
    assert out["level"] == "standard" and out["governed"] is False
    assert out["applied"] == sorted([EFFORT, DONE]) == out["observing"]
    db = _db()
    try:
        levels = R.levels_in_force(db, pid)
        for rid in out["applied"]:
            got = T.resolve(db, rid, pid)
            assert got["state"] == "observing", (rid, got)
            assert levels[rid] == "observe", rid
        assert "enforce" not in {levels[rid] for rid in out["applied"]}
        # The stricter value the repo holds is kept, observing; the level's own pin is applied.
        assert T.resolve(db, EFFORT, pid)["params"]["value"]["min_effort"] == 5
        assert T.resolve(db, DONE, pid)["params"]["value"]["predicates"] == ["suite_green"]
    finally:
        db.close()
    applied = client.get("/api/rules/profiles", params={"project_id": pid}, headers=auth).json()
    assert applied["applied"]["profile"] == "standard"


def test_a_trial_with_no_run_applies_nothing_and_says_why(client, auth, trial_pack):
    pid = client.post("/api/projects", json={"name": "Bare"}, headers=auth).json()["id"]
    r = client.post(f"/api/projects/{pid}/rules/adopt-trial", json={}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["level"] is None and r.json()["applied"] == []
    assert "import" in r.json()["reason"]


def test_a_trial_is_a_persons_act_and_changes_nothing_when_refused(client, auth, trial_pack):
    pid, run = _trial_project(client, auth, [_trial_finding(EFFORT, {"min_effort": 1})])
    db = _db()
    try:
        from app.errors import Refused as Refusal
        from app.models import ApiKey
        with pytest.raises(Refusal):
            RO.adopt_trial(db, ApiKey(id="k", name="k", project_id=pid), pid, run_id=run)
        assert T.resolve(db, EFFORT, pid)["on"]["value"] is False
    finally:
        db.close()
    r = client.post(f"/api/projects/{pid}/rules/adopt-trial", json={"run_id": run}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["level"] == "exploratory" and r.json()["applied"] == [EFFORT]


# ---- a trial on a governed project only reports (GRPH-2439 / PRD-P124) ---------------------------
# The failure: an owner adopting their clone of a governed project loosens every rule it already
# enforces to observing — for the whole team, and `--undo` keeps server rules as they are.

def _enforce(client, auth, pid, rid, params):
    r = client.put(f"/api/rules/toggles/{rid}", params={"project_id": pid},
                   json={"on": True, "params": params, "reason": "ours already"}, headers=auth)
    assert r.status_code == 200, r.text


def _states(pid):
    db = _db()
    try:
        return {rid: (T.resolve(db, rid, pid)["on"]["value"], T.resolve(db, rid, pid)["state"],
                      T.resolve(db, rid, pid)["params"]["value"]) for rid in (EFFORT, DONE)}
    finally:
        db.close()


def test_a_trial_on_a_project_with_rules_in_force_changes_nothing_and_reports(client, auth,
                                                                              trial_pack):
    pid, run = _trial_project(client, auth, [_trial_finding(EFFORT, {"min_effort": 5}),
                                             _trial_finding(DONE, {"predicates": ["suite_green"]})])
    _enforce(client, auth, pid, EFFORT, {"min_effort": 2})
    before = _states(pid)
    assert before[EFFORT][:2] == (True, "active")

    r = client.post(f"/api/projects/{pid}/rules/adopt-trial", json={"run_id": run}, headers=auth)

    assert r.status_code == 200, r.text
    out = r.json()
    assert out["applied"] is False and out["governed"] is True
    assert out["in_force"] == [EFFORT]
    would = {w["rule_id"]: w for w in out["would"]}
    assert set(would) == {EFFORT, DONE}
    assert would[EFFORT]["now"] == {"on": True, "params": {"min_effort": 2}, "state": "active"}
    assert would[EFFORT]["trial"]["state"] == "observing"
    assert would[EFFORT]["trial"]["params"]["min_effort"] == 5
    assert would[DONE]["now"]["on"] is False
    assert _states(pid) == before
    applied = client.get("/api/rules/profiles", params={"project_id": pid}, headers=auth).json()
    assert not (applied.get("applied") or {}).get("profile")


def test_the_preview_says_the_project_is_governed_and_what_the_trial_would_set(client, auth,
                                                                               trial_pack):
    pid = client.post("/api/projects", json={"name": "Gov"}, headers=auth).json()["id"]
    body = {"commit": "abc123", "files": {}}
    r = client.post(f"/api/projects/{pid}/rules/import-runs/preview", json=body, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["governed"] is False and r.json()["would"] == []
    _enforce(client, auth, pid, EFFORT, {"min_effort": 2})
    r = client.post(f"/api/projects/{pid}/rules/import-runs/preview", json=body, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["governed"] is True and r.json()["in_force"] == [EFFORT]


@pytest.mark.parametrize("how", ["observing", "always_in_force", "off"])
def test_rules_that_do_not_put_a_project_in_force(client, auth, trial_pack, how):
    from app.models import utcnow
    pid, _run = _trial_project(client, auth, [_trial_finding(EFFORT, {"min_effort": 5})])
    if how == "off":
        r = client.put(f"/api/rules/toggles/{EFFORT}", params={"project_id": pid},
                       json={"on": False, "reason": "not ours"}, headers=auth)
        assert r.status_code == 200, r.text
    else:
        _enforce(client, auth, pid, EFFORT, {"min_effort": 2})
    db = _db()
    try:
        row = db.scalar(select(RuleToggle).where(RuleToggle.project_id == pid,
                                                 RuleToggle.rule_id == EFFORT))
        if how == "observing":
            row.observing_since = utcnow()
        elif how == "always_in_force":
            # Only a rule that cannot observe is on: memory.write_mode is always in force.
            row.rule_id = T.MEMORY_WRITE_MODE_RULE
        db.commit()
        assert RO.rules_in_force(db, pid) == []
    finally:
        db.close()

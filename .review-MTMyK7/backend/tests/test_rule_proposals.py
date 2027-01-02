"""P91 S3 (GRPH-1775): rule proposals, direction enforcement, folding."""
import pytest

from app.services import rule_proposals as RP

OWNER = "alex@ascme-labs.com"


def _login(client):
    r = client.post("/api/auth/login", json={"email": OWNER, "password": "graphban"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture()
def env(client, monkeypatch):
    h = _login(client)
    pid = client.post("/api/projects", json={"name": "Rocket"}, headers=h).json()["id"]
    key = client.post("/api/api-keys", json={"name": "a", "project_id": pid},
                      headers=h).json()["plaintext"]
    from app.db import SessionLocal
    from app.models import Observation
    item_id = _call(client, key, "create_item", {"title": "t"})["structuredContent"]["id"]
    db = SessionLocal()
    try:
        obs = [Observation(project_id=pid, kind="refusal", stage="Plan", dedupe_key=f"d{i}")
               for i in range(2)]
        db.add_all(obs)
        db.commit()
        oids = [o.id for o in obs]
    finally:
        db.close()
    monkeypatch.setattr(RP, "FILE_READER",
                        lambda repo, path, commit: path == "backend/ok.py" or None
                        if path != "gone.py" else False)
    cites = [{"kind": "item", "ref": item_id}] + [{"kind": "observation", "ref": o} for o in oids]
    return {"h": h, "pid": pid, "key": key, "cites": cites}


def _call(client, key, tool, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}},
                    headers={"X-API-Key": key}).json()["result"]
    return r


def _new_rule(env, **kw):
    a = {"kind": "new_rule",
         "draft": {"primitive": "exclusive_areas", "slug": "areas", "title": "Areas", "why": "migrations clash",
                   "params": {"paths": ["db/migrations"]}},
         "citations": env["cites"]}
    a.update(kw)
    return a


def test_agent_files_new_rule_with_citations(client, env):
    r = _call(client, env["key"], "propose_rule", {**_new_rule(env), "agent_id": "GRPH-A1"})
    assert not r.get("isError"), r
    out = r["structuredContent"]
    assert out["proposer"] == "GRPH-A1" and out["proposer_kind"] == "agent"
    assert out["status"] == "open" and out["direction"] == "tighten" and not out["loosens"]
    assert len(out["citations"]) == 3 and out["rule_id"] == "custom.areas"


def test_agent_cannot_turn_off_and_loosening_tighten_refused(client, env):
    _call(client, env["key"], "propose_rule", _new_rule(env))
    # turning off is refused for any proposer, naming the rule
    r = _call(client, env["key"], "propose_rule",
              {"kind": "turn_off", "draft": {"rule_id": "custom.areas"}, "citations": env["cites"]})
    assert r["isError"] is True and "custom.areas" in str(r)
    # adopt the rule as a person would so a tighten has a current value
    h = env["h"]
    ok = client.post(f"/api/projects/{env['pid']}/rules/custom", headers=h, json={
        "slug": "live", "primitive": "exclusive_areas", "title": "L", "why": "w",
        "params": {"paths": ["a", "b"]}, "reason": "r"})
    assert ok.status_code == 201, ok.text
    loosen = _call(client, env["key"], "propose_rule", {
        "kind": "tighten", "draft": {"rule_id": "custom.live", "params": {"paths": ["a"]}},
        "citations": env["cites"]})
    assert loosen["isError"] is True and "custom.live" in str(loosen)
    tight = _call(client, env["key"], "propose_rule", {
        "kind": "tighten", "draft": {"rule_id": "custom.live", "params": {"paths": ["a", "b", "c"]}},
        "citations": env["cites"]})
    assert not tight.get("isError"), tight
    assert tight["structuredContent"]["direction"] == "tighten"


def test_a_loosening_new_rule_is_flagged_whoever_files_it(client, env, monkeypatch):
    # GRPH-1873: this test is about proposal mechanics, not evaluation of the primitive.
    monkeypatch.setattr("app.services.custom_rules.EVALUATED", tuple(__import__("app.services.rule_pack", fromlist=["x"]).PRIMITIVES))
    args = {"kind": "new_rule",
            "draft": {"primitive": "generated_files", "slug": "gen", "title": "G", "why": "w",
                       "params": {"paths": ["x"]}},
            "citations": env["cites"]}
    r = _call(client, env["key"], "propose_rule", args)
    assert not r.get("isError"), r
    assert r["structuredContent"]["loosens"] is True
    assert r["structuredContent"]["proposer_kind"] == "agent"
    args["draft"] = {**args["draft"], "slug": "gen2", "params": {"paths": ["y"]}}
    ok = client.post(f"/api/projects/{env['pid']}/rules/proposals", headers=env["h"],
                     json={**args["draft"], **{k: v for k, v in args.items() if k != "draft"},
                           "import_run": "run-1"})
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["loosens"] is True and body["proposer_kind"] == "import"
    assert body["proposer"] == "import:run-1"


def test_no_citation_or_missing_file_refused(client, env):
    r = _call(client, env["key"], "propose_rule", _new_rule(env, citations=[]))
    assert r["isError"] is True
    gone = {"kind": "file", "ref": {"path": "gone.py", "commit": "abc123", "lines": "1-2"}}
    r = _call(client, env["key"], "propose_rule", _new_rule(env, citations=[gone]))
    assert r["isError"] is True and "does not exist" in str(r)
    unk = {"kind": "file", "ref": {"path": "other.py", "commit": "abc123", "lines": "1"}}
    r = _call(client, env["key"], "propose_rule", _new_rule(env, citations=[unk]))
    assert r["isError"] is True and "could not verify" in str(r)
    good = {"kind": "file", "ref": {"path": "backend/ok.py", "commit": "abc123", "lines": "1"}}
    r = _call(client, env["key"], "propose_rule", _new_rule(env, citations=[good]))
    assert not r.get("isError"), r
    bad_item = _call(client, env["key"], "propose_rule",
                     _new_rule(env, citations=[{"kind": "item", "ref": "NOPE-1"}]))
    assert bad_item["isError"] is True


def test_duplicate_folds_into_open_proposal(client, env):
    a = _call(client, env["key"], "propose_rule", _new_rule(env))["structuredContent"]
    b = _call(client, env["key"], "propose_rule", _new_rule(
        env, citations=[{"kind": "url", "ref": "https://example.com/x"}]))["structuredContent"]
    assert b["id"] == a["id"] and b["folded"] is True and len(b["citations"]) == 4


def test_invalid_draft_and_no_comparator_refused(client, env, monkeypatch):
    # GRPH-1873: this test is about proposal mechanics, not evaluation of the primitive.
    monkeypatch.setattr("app.services.custom_rules.EVALUATED", tuple(__import__("app.services.rule_pack", fromlist=["x"]).PRIMITIVES))
    r = _call(client, env["key"], "propose_rule", _new_rule(env, draft={"primitive": "nope", "slug": "areas", "title": "A", "why": "w"}))
    assert r["isError"] is True
    r = _call(client, env["key"], "propose_rule", _new_rule(env, draft={"primitive": "exclusive_areas", "slug": "areas", "title": "A",
                                                           "why": "w", "params": {"bogus": 1}}))
    assert r["isError"] is True
    client.post(f"/api/projects/{env['pid']}/rules/custom", headers=env["h"], json={
        "slug": "pc", "primitive": "path_classes", "title": "P", "why": "w",
        "params": {"docs": ["a"]}, "reason": "r"})
    r = _call(client, env["key"], "propose_rule", {
        "kind": "tighten", "draft": {"rule_id": "custom.pc", "params": {"docs": ["a", "b"]}},
        "citations": env["cites"]})
    assert r["isError"] is True and "comparator" in str(r)


def test_invariant_refused(client, env):
    r = _call(client, env["key"], "propose_rule", {
        "kind": "turn_on", "draft": {"rule_id": "rules.person_adopts"}, "citations": env["cites"]})
    assert r["isError"] is True and "invariant" in str(r)


def test_new_rule_folds_across_slugs(client, env):
    a = _call(client, env["key"], "propose_rule", _new_rule(env))["structuredContent"]
    other = _new_rule(env)
    other["draft"] = {**other["draft"], "slug": "areas2"}
    b = _call(client, env["key"], "propose_rule", other)["structuredContent"]
    assert b["id"] == a["id"] and b["folded"] is True


def test_rest_unknown_rule_is_404_not_500(client, env):
    """A `tighten` naming a rule the project does not have is a 404 on REST, never a 500."""
    r = client.post(f"/api/projects/{env['pid']}/rules/proposals", headers=env["h"],
                    json={"kind": "tighten", "rule_id": "custom.nope",
                          "params": {"paths": ["a"]}, "citations": env["cites"][:1]})
    assert r.status_code == 404, r.text
    assert "custom.nope" in r.json()["detail"]


def test_proposal_reads_carry_stage_label_current_proposed_change_effect(client, env, monkeypatch):
    """GRPH-2083: a card has what it needs from the server, not from the rule id and raw JSON."""
    from app.services import rule_pack as R
    from app.services import rule_toggles as T
    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id="build.engine_evidence", stage="build", title="Engine evidence", summary="s",
        enforcement="enforced", enforcer=R.Enforcer("graphban_source", "app/services/items.py"),
        default_on=False, default_params={"path": "alembic/versions/", "engine": "postgres"}))
    T.register(T.LibraryRule(
        id="build.generated_files", stage="build", title="Generated files", summary="s",
        enforcement="checked", enforcer=R.Enforcer("supervisor", "gbfleet until"),
        default_on=True, default_params={"paths": []}))
    monkeypatch.setattr(RP, "_PRIMITIVE_OF", {**RP._PRIMITIVE_OF,
                                              "build.engine_evidence": "evidence_required"})
    h, pid = env["h"], env["pid"]
    url = f"/api/projects/{pid}/rules/proposals"
    # new_rule on an exclusive_areas custom rule
    r = _call(client, env["key"], "propose_rule", {**_new_rule(env), "agent_id": "GRPH-A1"})
    assert not r.get("isError"), r
    # turn_on build.engine_evidence, a person's proposal
    eng = client.post(url, headers=h, json={
        "kind": "turn_on", "rule_id": "build.engine_evidence",        "params": {"engine": "postgres", "path": "db/"}, "citations": env["cites"]})
    assert eng.status_code == 201, eng.text
    # path-add on build.generated_files, an import run's proposal (a loosening)
    gen = client.post(url, headers=h, json={
        "kind": "tighten", "rule_id": "build.generated_files", "import_run": "run-1",
        "params": {"paths": ["gen/**"]}, "citations": env["cites"]})
    assert gen.status_code == 201, gen.text
    got = {p["rule_id"]: p for p in client.get(url, headers=h).json()}

    area = got["custom.areas"]
    assert area["change"] == "new_rule" and area["stage"] == "Plan" and area["label"] == "Areas"
    assert area["current"]["on"] is False and area["current"]["source"] == "off"
    assert area["proposed"]["params"] == {"paths": ["db/migrations"]}
    assert "db/migrations" in area["effect"] and "This adds" in area["effect"]

    e = got["build.engine_evidence"]
    assert e["change"] == "turn_on" and e["stage"] == "Build" and e["label"]
    assert e["proposed"]["params"] == {"engine": "postgres", "path": "db/"}
    assert "postgres" in e["effect"] and "db/" in e["effect"]

    g = got["build.generated_files"]
    assert g["change"] == "loosen" and g["loosens"] is True and g["stage"] == "Build"
    assert "gen/**" in g["effect"] and g["current"]["source"] in (
        "project", "org", "platform default", "off")


# ---- an agent recommends a loosening; a person decides it ---------------------------------

def _change(env, rule_id, params, why="no hosted CI, so no ticket can be signed off", **kw):
    return {"kind": "change", "draft": {"rule_id": rule_id, "params": params, "why": why},
            "citations": env["cites"], **kw}


def _live(client, env, paths=("a", "b")):
    r = client.post(f"/api/projects/{env['pid']}/rules/custom", headers=env["h"], json={
        "slug": "live", "primitive": "exclusive_areas", "title": "L", "why": "w",
        "params": {"paths": list(paths)}, "reason": "r"})
    assert r.status_code == 201, r.text


def _toggle(client, env, rule_id):
    r = client.get(f"/api/rules/toggles?project_id={env['pid']}", headers=env["h"]).json()
    return next(x for x in r["toggles"] if x["rule_id"] == rule_id)


@pytest.fixture()
def scope_rule(monkeypatch):
    """`build.test_scope` as the pack ships it: its `mode` has no comparator."""
    from app.services import rules as R
    from app.services import rule_toggles as T
    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id=T.TEST_SCOPE_RULE, stage="build", title="Where the test suites run", summary="s",
        enforcement="checked", enforcer=R.Enforcer("doc", "docs/rules.md"),
        default_on=True, default_params={"mode": T.TEST_SCOPE_DEFAULT, "engines": []}))


def _adopt(client, env, ids, headers=None, reason="agreed"):
    return client.post(f"/api/projects/{env['pid']}/rules/proposals/adopt",
                       headers=headers or env["h"], json={"proposal_ids": ids, "reason": reason})


def test_agent_change_that_loosens_is_filed_flagged_with_its_reason_and_where_to_decide(client, env):
    _live(client, env)
    r = _call(client, env["key"], "propose_rule",
              _change(env, "custom.live", {"paths": ["a"]}, why="b is gone"))
    assert not r.get("isError"), r
    out = r["structuredContent"]
    assert (out["kind"], out["direction"], out["loosens"]) == ("change", "loosen", True)
    assert out["status"] == "open"
    assert out["review_at"].endswith("/rules?proposals=open") and "/p/" in out["review_at"]
    assert out["review_at"] in out["next"] and "Not in force" in out["next"]
    # the person's list carries the reason
    rows = client.get(f"/api/projects/{env['pid']}/rules/proposals?status=open",
                      headers=env["h"]).json()
    card = next(x for x in rows if x["id"] == out["id"])
    assert card["why"] == "b is gone" and "paths goes from a, b to a." in card["effect"]


def test_the_unbound_case_a_mode_change_is_filed_unranked_and_a_person_adopts_it(client, env, scope_rule):
    """The repo has no hosted CI. Its agent could only tell the user which fields to retype."""
    before = _toggle(client, env, "build.test_scope")
    r = _call(client, env["key"], "propose_rule", _change(
        env, "build.test_scope", {"mode": "agent_full", "engines": ["local"]}))
    assert not r.get("isError"), r
    out = r["structuredContent"]
    assert out["direction"] == "unranked" and out["loosens"] is True
    assert _toggle(client, env, "build.test_scope")["params"] == before["params"]  # nothing applied
    # an agent's key does not adopt it; a person does
    assert _adopt(client, env, [out["id"]], headers={"X-API-Key": env["key"]}).status_code in (401, 403)
    ok = _adopt(client, env, [out["id"]])
    assert ok.status_code == 200, ok.text
    now = str(_toggle(client, env, "build.test_scope")["params"])
    assert "agent_full" in now and "local" in now


def test_a_flagged_change_is_refused_from_a_batch(client, env, scope_rule):
    a = _call(client, env["key"], "propose_rule", _change(
        env, "build.test_scope", {"mode": "agent_full", "engines": ["local"]}))["structuredContent"]
    b = _call(client, env["key"], "propose_rule", _new_rule(env))["structuredContent"]
    r = _adopt(client, env, [a["id"], b["id"]])
    assert r.status_code == 422 and "batch" in r.text


def test_change_is_refused_when_a_person_could_not_decide_or_adopt_it(client, env, scope_rule):
    _live(client, env)
    for args, says in (
        (_change(env, "custom.live", {"paths": ["a"]}, why=" "), "why"),
        (_change(env, "custom.live", {"paths": ["a"]}, why="x" * (RP.WHY_MAX + 1)), "600"),
        (_change(env, "build.test_scope", {"mode": "nope"}), "nope"),
        (_change(env, "build.test_scope", {"bogus": 1}), "bogus"),
        (_change(env, "custom.live", {"bogus": 1}), "bogus"),
        (_change(env, "custom.live", {}), "params"),
        (_change(env, "rules.person_adopts", {"x": 1}), "invariant"),
        (_change(env, "custom.live", {"paths": ["a"]}, citations=[]), "cit"),
    ):
        r = _call(client, env["key"], "propose_rule", args)
        assert r["isError"] is True and says in str(r), (args["draft"], r)


def test_change_folds_with_tighten_and_a_dismissed_one_stays_dismissed(client, env):
    _live(client, env)
    args = {"rule_id": "custom.live", "params": {"paths": ["a", "b", "c"]}}
    a = _call(client, env["key"], "propose_rule", {
        "kind": "tighten", "draft": args, "citations": env["cites"]})["structuredContent"]
    b = _call(client, env["key"], "propose_rule",
              _change(env, args["rule_id"], args["params"]))["structuredContent"]
    assert b["id"] == a["id"] and b["folded"] is True and b["loosens"] is False
    loose = _call(client, env["key"], "propose_rule",
                  _change(env, "custom.live", {"paths": ["a"]}))["structuredContent"]
    r = client.post(f"/api/projects/{env['pid']}/rules/proposals/{loose['id']}/dismiss",
                    headers=env["h"], json={"reason": "no"})
    assert r.status_code == 200, r.text
    again = _call(client, env["key"], "propose_rule", _change(env, "custom.live", {"paths": ["a"]}))
    assert again["isError"] is True


def test_a_folded_change_gives_its_reason_to_a_proposal_that_had_none(client, env):
    _live(client, env)
    args = {"rule_id": "custom.live", "params": {"paths": ["a", "b", "c"]}}

    def why():
        r = client.get(f"/api/projects/{env['pid']}/rules/proposals", headers=env["h"])
        assert r.status_code == 200, r.text
        rows = r.json()
        rows = rows if isinstance(rows, list) else rows["proposals"]
        return [p["draft"].get("why") for p in rows if p["rule_id"] == "custom.live"]

    _call(client, env["key"], "propose_rule", {
        "kind": "tighten", "draft": args, "citations": env["cites"]})
    assert why() == [None]
    for reason in ("the first reason", "a later reason"):
        body = _change(env, args["rule_id"], args["params"])
        body["draft"] = {**body["draft"], "why": reason}
        out = _call(client, env["key"], "propose_rule", body)["structuredContent"]
        assert out["folded"] is True
        assert why() == ["the first reason"]


def test_a_refused_tighten_names_the_way_to_recommend_it(client, env):
    _live(client, env)
    r = _call(client, env["key"], "propose_rule", {
        "kind": "tighten", "draft": {"rule_id": "custom.live", "params": {"paths": ["a"]}},
        "citations": env["cites"]})
    assert r["isError"] is True and "`change`" in str(r)


def test_review_at_is_a_full_url_only_when_the_deployment_knows_its_own(client, env, monkeypatch):
    from app.config import settings
    from app.db import SessionLocal
    with SessionLocal() as db:
        monkeypatch.setattr(settings, "app_base_url", "https://gb.example.com/")
        assert RP.review_at(db, env["pid"]).startswith("https://gb.example.com/p/")
        monkeypatch.setattr(settings, "app_base_url", RP.DEFAULT_APP_BASE_URL)
        assert RP.review_at(db, env["pid"]).startswith("/p/")

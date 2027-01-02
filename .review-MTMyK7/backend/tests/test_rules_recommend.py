"""Recommended rules backend (GRPH-1160)."""
import pytest

from app.db import SessionLocal
from app.models import CodeNode
from app.services import platform as platform_svc
from app.services import rules_recommend as rr

PID = "core"
#: Captured before any autouse fixture replaces them.
_ORIGINAL_HOLDER_TOKEN = rr._holder_token
_ORIGINAL_FETCH = rr._fetch_pr_titles


@pytest.fixture(autouse=True)
def _no_github(monkeypatch):
    """The seeded project is connected to GitHub, so every read of its recommendations asked
    api.github.com for pull requests (GRPH-2387). Here GitHub does not answer, which the
    engine reports as `fetch_failed`; a test about the GitHub source replaces this."""
    def unreachable(repo, token):
        raise ConnectionError("api.github.com is not reachable from the test suite")

    monkeypatch.setattr(rr, "_fetch_pr_titles", unreachable)
    monkeypatch.setattr(rr, "_holder_token", lambda db, project_id, repo: ("t0ken", ""))


@pytest.fixture(autouse=True)
def _fresh(client):
    rr.clear_cache()
    yield
    rr.clear_cache()


@pytest.fixture()
def db(client):
    s = SessionLocal()
    yield s
    s.close()


def _rec(client, auth):
    r = client.get(f"/api/rules/recommended?project_id={PID}", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _ids(body):
    return {s["id"] for s in body["suggestions"]}


def _state(body, name):
    return next(s for s in body["sources"] if s["source"] == name)


def _add_release_doc(db, path="docs/release.md"):
    db.add(CodeNode(id="cn_rel_" + path.replace("/", "_"), project_id=PID, path=path,
                    kind="file", name="release"))
    db.commit()


def _grant_github(db):
    from app.services import projects as projects_svc
    projects_svc.save_installation(db, connector="github", shelf="forge", account_label="acme",
                                   grants=[{"project_id": PID, "repo_url": "github.com/acme/app"}])
    db.commit()


def _connect_github(db, monkeypatch, titles):
    _grant_github(db)
    monkeypatch.setattr(rr, "_fetch_pr_titles", lambda repo, token: titles)
    rr.clear_cache()


def test_sources_always_listed(client, auth):
    body = _rec(client, auth)
    assert [s["source"] for s in body["sources"]] == list(rr.SOURCES)
    assert body["suggestions"] == [] or all(s["evidence"] for s in body["suggestions"])


def test_github_disconnected_reports_not_connected_and_no_pr_suggestion(client, auth, db):
    # The old per-project account string is not a connection (GRPH-P136).
    cfg = platform_svc.get_config(db, PID)
    cfg.github_connected, cfg.github_account, cfg.github_repo = True, "acme", "acme/app"
    db.commit()
    body = _rec(client, auth)
    gh = _state(body, "github")
    assert gh["state"] == "not_available" and gh["reason"] == "not_connected"
    assert "suggest.pr_title_pattern" not in _ids(body)


def test_github_connected_produces_pr_title_suggestion(client, auth, db, monkeypatch):
    _connect_github(db, monkeypatch, ["GRPH-1: a", "GRPH-2: b", "GRPH-3: c", "fix typo"])
    body = _rec(client, auth)
    assert _state(body, "github")["state"] == "read"
    s = next(s for s in body["suggestions"] if s["id"] == "suggest.pr_title_pattern")
    assert s["kind"] == "value" and s["level"] == "advisory" and s["evidence"]
    assert "enforce" not in (s["why"] + s["title"]).lower().replace("never", "")


def test_github_fetch_failure_is_reported(client, auth, db, monkeypatch):
    _grant_github(db)

    def boom(repo, token):
        raise RuntimeError("down")

    monkeypatch.setattr(rr, "_fetch_pr_titles", boom)
    gh = _state(_rec(client, auth), "github")
    assert gh["state"] == "not_available" and gh["reason"] == "fetch_failed"


def test_github_without_a_token_is_not_available_and_proposes_nothing(
        client, auth, db, monkeypatch):
    """GRPH-2877: no holder token means no call to GitHub — not an empty title list that
    reads as "no pattern" — and the reason is the holder's own sentence."""
    from app.config import settings
    from app.services import ci_pull
    _grant_github(db)
    monkeypatch.setattr(settings, "github_token", "")
    calls = []
    monkeypatch.setattr(rr, "_fetch_pr_titles", lambda repo, token: calls.append(repo) or [])
    monkeypatch.setattr(rr, "_holder_token", _ORIGINAL_HOLDER_TOKEN)
    rr.clear_cache()
    body = _rec(client, auth)
    gh = _state(body, "github")
    assert gh["state"] == "not_available", gh
    assert gh["reason"] and gh["reason"].startswith(ci_pull.PREFIX), gh
    assert calls == []
    assert "suggest.pr_title_pattern" not in _ids(body)


def test_github_titles_are_read_with_the_holder_token(client, auth, db, monkeypatch):
    _grant_github(db)
    seen = {}

    def fetch(repo, token):
        seen["repo"], seen["token"] = repo, token
        return []

    monkeypatch.setattr(rr, "_fetch_pr_titles", fetch)
    monkeypatch.setattr(rr, "_holder_token", lambda db, project_id, repo: ("held-token", ""))
    rr.clear_cache()
    assert _state(_rec(client, auth), "github")["state"] == "read"
    assert seen == {"repo": "acme/app", "token": "held-token"}


def test_github_holder_failure_is_reported(client, auth, db, monkeypatch):
    _grant_github(db)

    def boom(db, project_id, repo):
        raise RuntimeError("holder down")

    monkeypatch.setattr(rr, "_holder_token", boom)
    rr.clear_cache()
    gh = _state(_rec(client, auth), "github")
    assert gh["state"] == "not_available" and gh["reason"] == "holder_failed"


def test_fetch_sends_the_token_as_bearer(monkeypatch):
    sent = {}

    class _R:
        def raise_for_status(self):
            pass

        def json(self):
            return [{"title": "GRPH-1: a"}]

    def get(url, **kw):
        sent.update(url=url, **kw)
        return _R()

    monkeypatch.setattr(rr.httpx, "get", get)
    assert _ORIGINAL_FETCH("acme/app", "tok") == ["GRPH-1: a"]
    assert sent["headers"]["Authorization"] == "Bearer tok"


def test_empty_code_map_is_reported_not_silent(client, auth, db):
    db.query(CodeNode).filter(CodeNode.project_id == PID).delete()
    db.commit()
    body = _rec(client, auth)
    assert _state(body, "code_graph")["reason"] == "no_code_map"
    assert _state(body, "stack")["reason"] == "no_code_map"


def test_dismissal_survives_cache_expiry_and_returns_on_new_evidence(client, auth, db):
    db.query(CodeNode).filter(CodeNode.project_id == PID).delete()
    db.commit()
    _add_release_doc(db, "docs/release.md")
    assert "suggest.release_defined_in" in _ids(_rec(client, auth))
    r = client.post(f"/api/rules/recommended/suggest.release_defined_in/dismiss?project_id={PID}",
                    headers=auth)
    assert r.status_code == 204
    assert "suggest.release_defined_in" not in _ids(_rec(client, auth))
    rr.clear_cache()  # cache expiry: recomputed from scratch, still dismissed
    assert "suggest.release_defined_in" not in _ids(_rec(client, auth))
    # Evidence changes (the doc moved): it comes back.
    db.query(CodeNode).filter(CodeNode.project_id == PID).delete()
    db.commit()
    _add_release_doc(db, "RELEASE.md")
    rr.clear_cache()
    assert "suggest.release_defined_in" in _ids(_rec(client, auth))


def test_dismissal_is_per_project(client, auth, db, decoy):
    _add_release_doc(db)
    _rec(client, auth)
    client.post(f"/api/rules/recommended/suggest.release_defined_in/dismiss?project_id={PID}",
                headers=auth)
    from app.models import RuleSuggestionDismissal
    rows = db.query(RuleSuggestionDismissal).all()
    assert {r.project_id for r in rows} == {PID}


def test_value_suggestion_disappears_once_field_set(client, auth, db):
    _add_release_doc(db)
    assert "suggest.release_defined_in" in _ids(_rec(client, auth))
    from app.models import Project
    project = db.get(Project, PID)
    project.gitops_release_defined_in = "docs/release.md"
    db.commit()
    assert "suggest.release_defined_in" not in _ids(_rec(client, auth))  # cache still warm


def test_dismiss_unknown_is_404(client, auth):
    r = client.post(f"/api/rules/recommended/nope/dismiss?project_id={PID}", headers=auth)
    assert r.status_code == 404


def test_reading_never_writes_a_rule(client, auth, db):
    before = client.get(f"/api/rules?project_id={PID}", headers=auth).json()
    _rec(client, auth)
    assert client.get(f"/api/rules?project_id={PID}", headers=auth).json() == before


def test_dismiss_then_restore(client, auth, db):
    db.query(CodeNode).filter(CodeNode.project_id == PID).delete()
    db.commit()
    _add_release_doc(db, "docs/release.md")
    sid = "suggest.release_defined_in"
    base = f"/api/rules/recommended/{sid}/dismiss?project_id={PID}"
    assert client.post(base, headers=auth).status_code == 204
    assert sid not in _ids(_rec(client, auth))
    gone = client.get(f"/api/rules/recommended/dismissed?project_id={PID}", headers=auth)
    assert [s["id"] for s in gone.json()] == [sid]
    assert client.delete(base, headers=auth).status_code == 204
    assert sid in _ids(_rec(client, auth))
    assert client.get(f"/api/rules/recommended/dismissed?project_id={PID}", headers=auth).json() == []
    assert client.delete(base, headers=auth).status_code == 404


# ---- a level from the repo's own config (GRPH-2415) -------------------------------------------
from app.services import rule_pack as P  # noqa: E402
from app.services import rule_toggles as T  # noqa: E402
from app.services import rules as R  # noqa: E402

EFFORT = "review.sabotage_required"
BROKEN = "review.tests_broken"
DONE = T.DONE_PREDICATES_RULE
CLAUDE = ".claude/settings.json"
CURSOR = ".cursor/rules/review.mdc"


@pytest.fixture()
def pack(client, monkeypatch):
    """Three library rules and the pack's three levels, loosest first."""
    from app.services import rule_proposals as RP
    monkeypatch.setattr(RP, "FILE_READER", lambda repo, path, commit: True)
    monkeypatch.setattr(T, "LIBRARY", {})
    for rid, params in ((EFFORT, {"min_effort": 0}), (BROKEN, {"min_tests_failed": 0}),
                        (DONE, {"predicates": []})):
        T.register(T.LibraryRule(id=rid, stage="review", title=rid, summary="s",
                                 enforcement="enforced", enforcer=R.Enforcer("doc", "x"),
                                 default_on=False, default_params=params))
    monkeypatch.setattr(P, "CURRENT", P.Pack(
        "t", "1.0.0", "1.0.0", "0.0.0",
        {EFFORT: {"primitive": "sabotage_receipt"}, BROKEN: {"primitive": "sabotage_receipt"}},
        {},
        {"exploratory": {"id": "exploratory", "title": "Exploratory", "version": "1",
                         "rules": {EFFORT: {"state": "on", "params": {"min_effort": 1}}}},
         "standard": {"id": "standard", "title": "Standard", "version": "1",
                      "rules": {EFFORT: {"state": "on", "params": {"min_effort": 3}},
                                DONE: {"state": "on", "params": {"predicates": ["suite_green"]}}}},
         "regulated": {"id": "regulated", "title": "Regulated", "version": "1",
                       "rules": {EFFORT: {"state": "on", "params": {"min_effort": 5}},
                                 DONE: {"state": "on", "params": {
                                     "predicates": ["suite_green", "review_signed"]}},
                                 BROKEN: {"state": "on", "params": {"min_tests_failed": 1}}}}},
        []))


def _finding(rule_id, params, path=CLAUDE, lines="3-4"):
    return {"bucket": "proposed", "stage": "Review", "quote": f"{rule_id} {params}",
            "source": {"path": path, "lines": lines},
            "proposal": {"kind": "tighten", "rule_id": rule_id, "params": params,
                         "citations": [{"kind": "file", "ref": {"path": path, "commit": "abc123",
                                                                 "lines": lines}}]}}


def _run(client, auth, findings, name="Repo"):
    pid = client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]
    r = client.post(f"/api/projects/{pid}/rules/import-runs",
                    json={"commit": "abc123", "findings": findings}, headers=auth)
    assert r.status_code == 201, r.text
    assert not any(f["refused"] for f in r.json()["findings"]), r.json()["findings"]
    rec = client.get(f"/api/projects/{pid}/rules/recommendation", headers=auth)
    assert rec.status_code == 200, rec.text
    return pid, rec.json()


@pytest.mark.parametrize("findings,level", [
    ([_finding(EFFORT, {"min_effort": 1})], "exploratory"),
    ([_finding(EFFORT, {"min_effort": 3}), _finding(DONE, {"predicates": ["suite_green"]})],
     "standard"),
    ([_finding(EFFORT, {"min_effort": 5}),
      _finding(DONE, {"predicates": ["suite_green", "review_signed"]}),
      _finding(BROKEN, {"min_tests_failed": 1})], "regulated"),
])
def test_a_repo_matching_a_profile_is_recommended_that_profile(client, auth, pack, findings, level):
    _, rec = _run(client, auth, findings)
    assert rec["level"]["profile"] == level
    assert rec["level"]["profile"] in P.CURRENT.profiles
    held = {h["rule_id"] for h in rec["level"]["held"]}
    pins = {rid for rid, p in P.CURRENT.profiles[level]["rules"].items()}
    assert held == pins and rec["level"]["missing"] == []
    assert rec["tightenings"] == []


def test_a_tie_goes_to_the_looser_profile_and_names_what_it_lacks(client, auth, pack):
    # min_effort 3 holds exploratory's one pin and one of standard's two: 1 against 1.
    _, rec = _run(client, auth, [_finding(EFFORT, {"min_effort": 3})])
    scores = {s["profile"]: s["score"] for s in rec["scores"]}
    assert scores == {"exploratory": 1, "standard": 1, "regulated": 0}
    assert rec["level"]["profile"] == "exploratory"
    std = next(s for s in rec["scores"] if s["profile"] == "standard")
    assert [m["rule_id"] for m in std["missing"]] == [DONE]


def test_a_value_tighter_than_the_level_is_a_tightening_with_its_file(client, auth, pack):
    _, rec = _run(client, auth, [
        _finding(EFFORT, {"min_effort": 3}), _finding(DONE, {"predicates": ["suite_green"]}),
        _finding(BROKEN, {"min_tests_failed": 2}, path="lefthook.yml", lines="7-7")])
    assert rec["level"]["profile"] == "standard"
    [t] = rec["tightenings"]
    assert (t["rule_id"], t["params"]["min_tests_failed"]) == (BROKEN, 2)
    assert t["level_value"] is None  # the level leaves it off; turning it on tightens
    assert [(c["path"], c["lines"]) for c in t["citations"]] == [("lefthook.yml", "7-7")]


def test_a_recommendation_never_loosens_a_rule(client, auth, pack, db):
    pid = client.post("/api/projects", json={"name": "Tight"}, headers=auth).json()["id"]
    from tests.test_rule_toggles import _owner
    T.set_project_toggles(db, pid, [{"rule_id": BROKEN, "on": True,
                                     "params": {"min_tests_failed": 9}}],
                          actor=_owner(db), reason="already strict")
    r = client.post(f"/api/projects/{pid}/rules/import-runs", headers=auth, json={
        "commit": "abc123", "findings": [_finding(BROKEN, {"min_tests_failed": 2})]})
    assert r.status_code == 201, r.text
    rec = client.get(f"/api/projects/{pid}/rules/recommendation", headers=auth).json()
    assert rec["tightenings"] == []
    # The repo's 2 holds regulated's pin of 1, but the project already holds 9: the level is
    # named with that rule kept at its current value, never recommended down to 1.
    assert rec["level"]["profile"] == "regulated"
    assert rec["level"]["keep_current"] == [
        {"rule_id": BROKEN, "pin": {"min_tests_failed": 1}, "current": {"min_tests_failed": 9}}]


def test_sources_that_disagree_take_the_stricter_value_and_list_both_files(client, auth, pack):
    _, rec = _run(client, auth, [
        _finding(EFFORT, {"min_effort": 3}, path=CLAUDE, lines="5-6"),
        _finding(EFFORT, {"min_effort": 5}, path=CURSOR, lines="2-3")])
    [c] = rec["conflicts"]
    assert c["rule_id"] == EFFORT and c["chosen"]["min_effort"] == 5
    assert {(f["path"], f["lines"], f["params"]["min_effort"]) for f in c["findings"]} == {
        (CLAUDE, "5-6", 3), (CURSOR, "2-3", 5)}
    # The stricter value is what is scored: 5 holds every level's min_effort pin.
    assert all(any(h["rule_id"] == EFFORT for h in s["held"]) for s in rec["scores"])
    # Same order the other way round: the stricter wins whichever source came first.
    _, rec = _run(client, auth, [_finding(EFFORT, {"min_effort": 5}, path=CURSOR),
                                 _finding(EFFORT, {"min_effort": 3}, path=CLAUDE)], name="B")
    assert rec["conflicts"][0]["chosen"]["min_effort"] == 5


def test_external_and_guidance_findings_are_kept_outside_and_named(client, auth, pack):
    _, rec = _run(client, auth, [
        {"bucket": "external", "stage": "Merge", "quote": "main requires checks: ci",
         "source": {"path": ".github/branch-protection", "lines": "1-1"},
         "label": "required checks", "text": "GitHub blocks merge"},
        {"bucket": "gap", "stage": "Review", "quote": "3 CODEOWNERS entries",
         "source": {"path": "CODEOWNERS", "lines": "1-3"}, "label": "review ownership",
         "text": "no primitive binds a reviewer to a path",
         "citations": [{"kind": "file", "ref": {"path": "CODEOWNERS", "commit": "abc123",
                                                 "lines": "1-3"}}]}])
    assert {(k["bucket"], k["path"]) for k in rec["kept_outside"]} == {
        ("external", ".github/branch-protection"), ("guidance", "CODEOWNERS")}
    assert {d["bucket"] for d in rec["detected"]} == {"external", "guidance"}
    # Nothing held: every level ties at 0 and the loosest is named.
    assert rec["level"]["profile"] == "exploratory"


def test_no_run_and_no_pack_name_no_level(client, auth, pack, monkeypatch):
    pid = client.post("/api/projects", json={"name": "Empty"}, headers=auth).json()["id"]
    rec = client.get(f"/api/projects/{pid}/rules/recommendation", headers=auth).json()
    assert rec["level"] is None and rec["detected"] == [] and "no import run" in rec["reason"]
    _, rec = _run(client, auth, [_finding(EFFORT, {"min_effort": 3})], name="NoPack")
    monkeypatch.setattr(P, "CURRENT", None)
    rec = client.get(f"/api/projects/{_}/rules/recommendation", headers=auth).json()
    assert rec["level"] is None and rec["scores"] == [] and rec["pack_loaded"] is False


def test_a_run_of_another_project_is_not_found(client, auth, pack):
    pid, _rec = _run(client, auth, [_finding(EFFORT, {"min_effort": 1})])
    other = client.post("/api/projects", json={"name": "Other"}, headers=auth).json()["id"]
    run_id = _rec["run_id"]
    r = client.get(f"/api/projects/{other}/rules/recommendation",
                   params={"run_id": run_id}, headers=auth)
    assert r.status_code == 404

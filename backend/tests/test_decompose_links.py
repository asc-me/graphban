"""decompose_prd links a section to one whose heading its body names outright (GRPH-2011).

GRPH-P105's sections head themselves "7. S1 — Per-job decider resolution", and S2 and S3
open with "Depends on 7. S1 — Per-job decider resolution." The heading pattern joined
words on spaces, hyphens, underscores and slashes only, so the em dash between "S1" and
"Per" stopped the match and both came back with `depends_on: []`.
"""
from app.services import prds as prd_svc

_S1 = "7. S1 — Per-job decider resolution"
_S2 = "8. S2 — Grill grading on the decider"


def _body(s2_text: str) -> str:
    return (
        "# Decider\n\n"
        f"## {_S1}\nEach job resolves its own decider.\n\n"
        f"## {_S2}\n{s2_text}\n\n"
        "## Acceptance\n"
        f"### {_S1}\n- a job resolves its decider\n"
        f"### {_S2}\n- a grill answer is graded\n"
    )


def _dry(client, auth, body):
    prd = client.post("/api/prds", json={"title": "Decider", "body": body},
                      headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    return {p["section"]: p for p in dry["proposals"]}


def test_a_body_naming_a_numbered_em_dash_heading_depends_on_it(client, auth):
    by = _dry(client, auth, _body(f"Depends on {_S1}. The decider grades each grill answer."))
    deps = by[_S2]["depends_on"]
    assert [d["section"] for d in deps] == [_S1]
    assert deps[0]["matched"] == "S1 — Per-job decider resolution"
    assert "heading" in deps[0]["why"]
    assert by[_S1]["depends_on"] == []


def test_the_same_prd_without_the_heading_links_nothing(client, auth):
    by = _dry(client, auth, _body("The decider grades each grill answer."))
    assert by[_S2]["depends_on"] == []
    assert by[_S1]["depends_on"] == []


def test_the_matcher_joins_en_and_em_dashes():
    matcher = prd_svc._heading_matcher(_S1)
    assert matcher.search("see S1 – Per-job decider resolution")
    assert matcher.search("see S1—Per-job decider resolution")
    assert not matcher.search("see S1 Per job decider")


# ── GRPH-2045: a decisions list with no acceptance owned a create ────────────────────────
#
# GRPH-P106's "Scope and decisions" (D1..D7) has no clause, so decompose files it blocked.
# Its D2 mentions `gban harness serve` and it came first, so it owned
# `cli/src/gban/harness.py` and Bridge and Settings UI waited on an item sign-off refuses.
# Bridge is the section that says where the command lives.
_SCOPE = "Scope and decisions"
_HARNESS = "cli/src/gban/harness.py"
_P106_CREATE = f"""\
# Local harnesses

## {_SCOPE}
- **D2 — A host-side bridge, not exec from the container.** `gban harness serve` runs on
  the host and exposes the harness to the server.

## Bridge
`gban harness serve` lives in `{_HARNESS}`, as {_SCOPE} D2 says. It refuses a request
without its token.

## Settings UI
The AI settings page lists detected harnesses. When nothing answers it names
`gban harness serve`, the command that starts it.

## Acceptance
### Bridge
- a request without the token is refused
### Settings UI
- with nothing answering, AI settings names `gban harness serve`
"""
_P106_GRAPH = [
    {"path": "cli/src/gban/cli.py", "kind": "file", "name": "cli.py",
     "summary": "The `gban` command line: one act, one module."},
    {"path": "cli/src/gban/machine.py", "kind": "file", "name": "machine.py",
     "summary": "`gban setup` machine report."},
]


def _create(path, name):
    return {"path": path, "evidence": "create: x", "create": True, "creates": name}


def test_a_clauseless_section_never_owns_a_create_nor_is_depended_on():
    order = [_SCOPE, "Bridge", "Settings UI"]
    ev = {s: [_create(_HARNESS, "gban harness")] for s in order}
    texts = {_SCOPE: "`gban harness serve` runs on the host.",
             "Bridge": "`gban harness serve` lives somewhere.",
             "Settings UI": "names `gban harness serve`."}
    edges = prd_svc.propose_creation_links(order, ev, texts, [], {_SCOPE})
    # It may still depend on the owner; nothing depends on it.
    assert {(e["section"], e["depends_on"]) for e in edges} == {
        ("Settings UI", "Bridge"), (_SCOPE, "Bridge")}
    assert ev["Bridge"][0]["create"] is True
    assert ev[_SCOPE][0]["create"] is False and ev[_SCOPE][0]["created_by"] == "Bridge"
    # Without the exclusion the old document-order owner comes back: the pin is the set.
    old = {s: [_create(_HARNESS, "gban harness")] for s in order}
    first = prd_svc.propose_creation_links(order, old, texts, [])
    assert {e["depends_on"] for e in first} == {_SCOPE}


def test_the_section_saying_where_it_lives_owns_the_create_over_document_order():
    order = ["Detection", "Bridge"]
    ev = {s: [_create(_HARNESS, "gban harness")] for s in order}
    texts = {"Detection": "Probe through `gban harness serve`.",
             "Bridge": f"`gban harness serve` lives in `{_HARNESS}`."}
    edges = prd_svc.propose_creation_links(order, ev, texts, [])
    assert [(e["section"], e["depends_on"]) for e in edges] == [("Detection", "Bridge")]
    assert ev["Bridge"][0]["create"] is True and ev["Detection"][0]["create"] is False


def test_p106_shape_bridge_owns_the_harness_create_and_nothing_waits_on_scope(
        client, auth, monkeypatch):
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Harness", "body": _P106_CREATE},
                      headers=auth).json()
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=_P106_GRAPH, edges=[])
    finally:
        db.close()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = {p["section"]: p for p in dry["proposals"]}
    # GRPH-2433: carried as framing, not filed blocked.
    assert _SCOPE not in by and dry["framing_carried"] == [_SCOPE]
    assert "D2 — A host-side bridge" in by["Bridge"]["description"]
    # Bridge names the heading outright; the edge is reported skipped, not written.
    skipped = [e for e in dry["links_skipped"] if e.get("depends_on") == _SCOPE]
    assert ("Bridge", _SCOPE) in {(e["section"], e["depends_on"]) for e in skipped}
    assert all("no acceptance clause" in e["reason"] for e in skipped)
    for section, proposal in by.items():
        assert _SCOPE not in [d["section"] for d in proposal["depends_on"]], section
    bridge = {e["path"]: e for e in by["Bridge"]["touchpoint_evidence"]}
    assert bridge[_HARNESS]["create"] is True
    assert "Bridge" in [d["section"] for d in by["Settings UI"]["depends_on"]]


# ── GRPH-2049: every creator clause-less, the owner fell through to rows[0] ──────────────
#
# `(named or eligible or rows)[0]`: with every section creating `x/y.py` clause-less,
# `eligible` was empty and A got `create: True` for a file no drainable item makes.


def test_a_path_only_clauseless_sections_create_has_no_owner_and_is_reported():
    order = ["A", "B"]
    ev = {s: [_create("x/y.py", "gban widget")] for s in order}
    texts = {"A": "`gban widget` runs.", "B": "names `gban widget`."}
    unowned: list[dict] = []
    edges = prd_svc.propose_creation_links(order, ev, texts, [], {"A", "B"}, unowned)
    assert edges == []
    for s in order:
        entry = ev[s][0]
        assert entry["create"] is False and entry["unowned"] is True, s
        assert "created_by" not in entry and "creates" not in entry
        assert "no drainable item owns" in entry["evidence"]
    assert [(u["path"], u["creates"], u["sections"]) for u in unowned] == [
        ("x/y.py", "gban widget", ["A", "B"])]
    assert "no acceptance clause" in unowned[0]["reason"]


def test_a_clauseless_definer_still_yields_to_a_drainable_creator():
    # One clause-less creator and one with acceptance: the drainable one owns it, nothing
    # is reported unowned.
    order = ["A", "B"]
    ev = {s: [_create("x/y.py", "gban widget")] for s in order}
    texts = {"A": "`gban widget` runs.", "B": "names `gban widget`."}
    unowned: list[dict] = []
    prd_svc.propose_creation_links(order, ev, texts, [], {"A"}, unowned)
    assert ev["B"][0]["create"] is True and ev["A"][0]["created_by"] == "B"
    assert unowned == []


def test_a_clauseless_record_introducer_is_never_depended_on():
    # Pins the `target in no_acceptance` term of link(): a new record's introducer is any
    # section listing it, so a clause-less one still reaches link() as a target.
    order = ["Scope", "Threads"]
    ev = {"Scope": [{"path": "backend/app/models.py", "evidence": "x",
                     "records": ["messages"]}],
          "Threads": [{"path": "backend/app/services/threads.py", "evidence": "x"}]}
    texts = {"Scope": "Messages are new records.", "Threads": "A thread holds messages."}
    assert prd_svc.propose_creation_links(order, ev, texts, [], {"Scope"}) == []
    # Without the exclusion the edge is proposed: the pin is the set.
    edges = prd_svc.propose_creation_links(order, ev, texts, [])
    assert [(e["section"], e["depends_on"]) for e in edges] == [("Threads", "Scope")]


_UNOWNED_PRD = """\
# Widgets

## Scope and decisions
- **D1 — A widget command.** `gban widget` lives in `cli/src/gban/widget.py`.

## Notes
`gban widget` lives in `cli/src/gban/widget.py` too.

## Other
Unrelated work on the board.

## Acceptance
### Other
- the board shows unrelated work
"""


def test_decompose_reports_an_unowned_create_rather_than_assigning_it(
        client, auth, monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    created = [_create("cli/src/gban/widget.py", "gban widget")]
    real = prd_svc.propose_touchpoints

    def fake(db, prd, section, body):
        if section in ("Scope and decisions", "Notes"):
            return [dict(e) for e in created]
        return real(db, prd, section, body)
    monkeypatch.setattr(prd_svc, "propose_touchpoints", fake)
    prd = client.post("/api/prds", json={"title": "Widgets", "body": _UNOWNED_PRD},
                      headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    assert {"Scope and decisions", "Notes"} <= set(dry["no_acceptance"])
    assert [(u["path"], sorted(u["sections"])) for u in dry["unowned_creates"]] == [
        ("cli/src/gban/widget.py", ["Notes", "Scope and decisions"])]
    for p in dry["proposals"]:
        for e in p["touchpoint_evidence"]:
            assert not e.get("create"), (p["section"], e)


# ── GRPH-2061: the caller must hand `clauseless` to propose_creation_links ───────────────
#
# When the clause-less section is the one stating the path, `_path_stating_section` would
# make it the owner on its own merits. Only the `no_acceptance` set decompose passes stops
# that, so this fixture is the one that goes red if the argument is dropped at the caller.
_P106_SCOPE_STATES = f"""\
# Local harnesses

## {_SCOPE}
- **D2 — A host-side bridge.** `gban harness serve` lives in `{_HARNESS}`.

## Bridge
`gban harness serve` runs on the host. It refuses a request without its token.

## Settings UI
The AI settings page lists detected harnesses. When nothing answers it names
`gban harness serve`, the command that starts it.

## Acceptance
### Bridge
- a request without the token is refused
### Settings UI
- with nothing answering, AI settings names `gban harness serve`
"""


def test_a_clauseless_section_stating_the_path_still_never_owns_the_create(
        client, auth, monkeypatch):
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Harness", "body": _P106_SCOPE_STATES},
                      headers=auth).json()
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=_P106_GRAPH[:1], edges=[])
    finally:
        db.close()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = {p["section"]: p for p in dry["proposals"]}
    # GRPH-2433: a clause-less decisions list the other sections build is carried as
    # framing, never filed, so it cannot own the create either.
    assert _SCOPE not in by and dry["framing_carried"] == [_SCOPE]
    owners = [s for s, p in by.items()
              for e in p["touchpoint_evidence"] if e["path"] == _HARNESS and e.get("create")]
    assert owners == ["Bridge"]
    for section, proposal in by.items():
        assert _SCOPE not in [d["section"] for d in proposal["depends_on"]], section
    assert "Bridge" in [d["section"] for d in by["Settings UI"]["depends_on"]]


# ── GRPH-2047: every clause filtered as already built is clause-less too ─────────────────
#
# A section whose standing items were built against an earlier text is filed for its
# `uncovered_clauses` only (GRPH-2036). When none of those is a clause decompose maps to
# the section, the filter leaves it nothing and it is filed blocked for no acceptance. The
# clause-less set used to be read BEFORE that filter, so the same section still owned the
# widget create and Reader waited on it: GRPH-2045's deadlock by another road.
_STORE = "Store"
_WIDGET = "cli/src/gban/widget.py"
_BUILT_PRD = f"""\
# Widgets

## {_STORE}
`gban widget` lives in `{_WIDGET}`. It writes each widget.

## Reader
Reads what the {_STORE} section writes, through `gban widget`.

## Acceptance
### {_STORE}
- a widget is written
### Reader
- a widget is read back
"""


def test_a_section_whose_clauses_were_all_built_is_clauseless_for_links(
        client, auth, monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    real_tps = prd_svc.propose_touchpoints

    def fake_tps(db, prd, section, body):
        if section in (_STORE, "Reader"):
            return [_create(_WIDGET, "gban widget")]
        return real_tps(db, prd, section, body)
    monkeypatch.setattr(prd_svc, "propose_touchpoints", fake_tps)
    real_cov = prd_svc.coverage

    def built_cov(db, prd):
        # Store's items are done against an earlier text; the one clause they lack is no
        # longer a clause of the section, so the follow-up filter keeps nothing.
        cov = real_cov(db, prd)
        for p in cov["sections"]:
            if p["section"] == _STORE:
                p.update(covering_count=1, uncovered_clauses=["a widget was archived"])
        return cov
    monkeypatch.setattr(prd_svc, "coverage", built_cov)

    prd = client.post("/api/prds", json={"title": "Widgets", "body": _BUILT_PRD},
                      headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = {p["section"]: p for p in dry["proposals"]}
    assert set(by) == {_STORE, "Reader"}
    assert by[_STORE]["blocked"] is True
    assert dry["no_acceptance"] == [_STORE]
    # It owns no create, and nothing waits on it.
    owners = [s for s, p in by.items()
              for e in p["touchpoint_evidence"] if e["path"] == _WIDGET and e.get("create")]
    assert owners == ["Reader"]
    for section, proposal in by.items():
        assert _STORE not in [d["section"] for d in proposal["depends_on"]], section
    assert any(s["depends_on"] == _STORE for s in dry["links_skipped"])


# ── GRPH-2079: a role name reaches no module through a test that names it ─────────────

_DELEGATION = "backend/app/services/delegation.py"
_TIER_TEST = "backend/tests/test_tier_decider.py"
_SCORER = "8. S3 — Settings shows a scorer pointer"


def _p107_s3(client, auth, monkeypatch, s3_text):
    """P107's S3 shape: a web slice whose one backend word is a role name."""
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = (f"# Scorers\n\n## {_SCORER}\n\n{s3_text}\n\nAcceptance:\n\n"
            "- the settings page lists a scorer pointer per role.\n\n"
            "## Acceptance\n- each role shows its scorer\n")
    prd = client.post("/api/prds", json={"title": "Scorers", "body": body},
                      headers=auth).json()
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=[
            {"path": _DELEGATION, "kind": "file", "summary": "delegation tier suggestion"},
            {"path": _TIER_TEST, "kind": "file",
             "summary": "the delegation.tier decider resolves and scores a tier"},
            {"path": "web/src/features/settings/CredentialsPanel.tsx", "kind": "file",
             "summary": "AI providers settings page"},
        ], edges=[{"src": _TIER_TEST, "dst": _DELEGATION, "type": "imports"}])
    finally:
        db.close()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    return {p["section"]: p for p in dry["proposals"]}[_SCORER]


def test_a_role_name_places_no_module_through_a_test_that_names_it(client, auth, monkeypatch):
    """`delegation.tier` is a role; the test naming it imports delegation.py, which is not work.

    Sabotage: dropping the role-name guard on the mention route puts delegation.py back,
    with the evidence "the code graph's entry for `backend/tests/test_tier_decider.py`".
    """
    s3 = _p107_s3(client, auth, monkeypatch,
                  "Settings → AI providers lists scorers for the `delegation.tier` role.")
    paths = set(s3["touchpoints"]) | {e["path"] for e in s3["touchpoint_evidence"]}
    assert _DELEGATION not in paths, s3["touchpoint_evidence"]
    assert not [e for e in s3["touchpoint_evidence"]
                if _DELEGATION in e["evidence"] or "delegation.tier" in e["evidence"]], \
        s3["touchpoint_evidence"]


def test_a_section_naming_the_module_by_path_still_gets_it(client, auth, monkeypatch):
    s3 = _p107_s3(client, auth, monkeypatch,
                  "Settings lists scorers for the `delegation.tier` role; "
                  f"`{_DELEGATION}` gains the scorer list.")
    paths = {e["path"] for e in s3["touchpoint_evidence"]}
    assert _DELEGATION in paths, s3["touchpoint_evidence"]


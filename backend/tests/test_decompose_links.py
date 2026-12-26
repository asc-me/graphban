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


# ── GRPH-2681: a first section every later one builds on introduced no dependencies ──────
#
# A dry run of GRPH-P2 (Diagrams in specs) returned `depends_on: []` for all seven sections.
# Diagram blocks introduces the diagram block and the sketch scene; every later section acts
# on "a diagram", but none names the heading or a record it defines, so nothing linked and
# the drain would build the visual editor and the citation resolver in parallel with the
# block renderer they depend on. Sabotage: drop the `propose_introduced_links` call from
# `decompose`; both replay tests go red.

_P2_BODY = """\
## Problem

Specs in Graphban are text only. A PRD, the preamble, a contract or a reference document can describe a logic flow, a data flow, an infrastructure layout or a user flow only in prose. The shared renderer (`web/src/lib/markdown.tsx`) draws headings, lists, code fences and emphasis, and nothing else, so a Mermaid block an agent writes today shows as raw code. Readers rebuild the picture in their heads, reviewers cannot see whether the flow a PRD describes matches its acceptance, and a person sketching an idea has nowhere to put the sketch.

A picture kept outside the spec (a whiteboard photo, a separate drawing tool) has the opposite problem: agents cannot read it, it is not covered by the body hash, and it goes stale without anyone noticing.

## Goals

- A spec can carry structured diagrams (flowchart, sequence, state, ER, user journey, architecture) as Mermaid text, rendered wherever specs are read.
- A spec can carry freeform sketches (shapes, arrows, text placed anywhere) in the same spirit as the Ideas board, stored as text.
- A diagram node can cite something real in the project (a code path, an item, a PRD section, a Stack component), and a diagram whose citation no longer resolves says so.
- A person can edit a diagram three ways: as text, in a visual editor, or by asking the in-app assistant in chat. Agents edit the same text through the existing tools.
- A diagram that cannot be drawn says so and shows its source. It never renders as an empty box.

## Non-goals

- Pixel-precise layout control for Mermaid diagrams. Mermaid lays them out; the visual editor changes structure, not positions.
- Importing from or exporting to other drawing tools.
- Building the Ideas board itself. The sketch format is the one the board will use when it is built.
- Diagrams as acceptance. Decompose and sign-off read only `## Acceptance`; a diagram illustrates a section, it does not replace its acceptance list.
- Real-time co-editing of one diagram by several people at once.

## Diagram blocks

A Mermaid diagram is a fenced block (` ```mermaid `) inside a document body. A freeform sketch is a fenced block (` ```sketch `) holding a text scene. The sketch block holds a JSON scene with two arrays: `shapes`, each with id, kind (rectangle, ellipse, diamond, text or freehand), x, y, w, h, label and style, and `arrows`, each with from, to and an optional label, where from and to are shape ids. A custom scene is used because Mermaid lays out its own diagrams and a freeform sketch needs positions, and raw SVG is neither editable by meaning nor safe to render as-is. Both kinds live in the body, so they are covered by the body hash, frozen with an approved baseline, versioned with the document and read by agents through `get_prd` and `get_document` with no new storage.

Every surface that renders a body through the shared Markdown component draws both kinds: PRD bodies, the Spec reader (preamble, design-set constraints, reference documents, contracts) and item descriptions.

## Citations

A node label in either kind may carry citation tokens of the form `@code:<path>`, `@item:<id>`, `@prd:<id>#<section heading>` and `@stack:<component>`. A rendered citation links to that thing in the app. A citation that does not resolve on the box (a moved file in the code graph, a missing item, a renamed section, a removed component) is drawn marked as unresolved with the reason, and the document lists its unresolved citations above the diagram. Unresolved is never shown as resolved.

A diagram renders at once with each citation shown as checking, and all of a document's citations are resolved in one batched request. A request that fails marks each citation as could not check, which is distinct from unresolved and never shown as resolved. There is no per-page budget: one request per document, however many diagrams it holds.

## Rendering and failure states

Diagrams render in the browser. The Mermaid renderer is loaded only when a page holds a Mermaid block. Rendering runs in Mermaid's strict security mode: no HTML labels, no click callbacks, no script. A sketch is drawn as SVG from its scene with every label escaped.

A block that does not parse is shown as its source with a line saying it did not render and the parser's reason. A renderer that fails to load says so. A block with no content says it is empty. None of these is drawn as a blank diagram.

## Editing as text

In any editor that edits a document body (the PRD editor, the preamble editor), a diagram block can be opened beside a live preview that redraws as the text changes and shows the parse error in place when it does not parse. Saving writes the body as today.

## Visual editor

Opening a diagram block offers a visual editor. For a Mermaid flowchart, state or ER diagram it adds, renames and deletes nodes and edges and changes a node's shape; layout stays automatic. Diagram types the visual editor does not support open in the text editor with a note saying so. For a sketch it is a freeform canvas: place, move, resize and style shapes, draw arrows that stay attached when shapes move, freehand lines, and text. Both write back to the block's text, and only to that block.

A diagram block is open in one mode at a time, text or visual, and switching modes re-parses the current text. A block the visual editor cannot parse opens in the text editor with a note, as an unsupported type does. The visual editor keeps node ids and leaves every line it did not change byte for byte, and the round-trip test asserts the exact expected text, not an equivalent render.

## Chat editing

The in-app assistant (the panel scoped to an item or PRD) can create or change a diagram on request ("add the retry path", "turn this sketch into a flowchart"). It proposes the change as an approve/reject card showing the diagram before and after and the text diff, under the existing propose-then-approve guarantee: nothing changes until a person approves. Converting a sketch to Mermaid (or back) is a proposal like any other.

## Approved specs

A diagram in an approved PRD is part of its frozen baseline. Every editor, visual and chat included, refuses to change it and says the PRD needs a rebaseline, linking to that action, rather than failing silently or editing a copy.

## Acceptance

### Diagram blocks
- The shared Markdown component renders a ` ```mermaid ` block as a diagram and a ` ```sketch ` block as an SVG drawing. A component test renders one of each in a PRD body, an item description and a Spec reader document.
- A sketch scene with rectangle, ellipse, diamond, text and freehand shapes and labelled arrows round-trips: parse, render and serialise back to identical text. A unit test asserts it.
- A sketch block whose JSON is missing `shapes`, names an unknown kind, or has an arrow whose from or to is not a shape id renders as its source with the reason it did not render. A test asserts each.

### Citations
- `@code:`, `@item:`, `@prd:…#…` and `@stack:` tokens in a node label render as links to the matching app route. A test asserts each.
- A citation that does not resolve renders marked unresolved with its reason, and the document lists it above the diagram. A test with one resolving and one missing citation of each kind asserts both.
- A document with several diagrams resolves all its citations in one request, and the diagrams draw before that request answers, with citations shown as checking. A test counts the requests and asserts the checking state.
- When the resolve request fails, every citation shows could not check, none shows resolved or unresolved. A test asserts it, and a sabotage that treats a failed request as resolved fails it.

### Rendering and failure states
- A Mermaid block that does not parse renders its source plus "did not render" and the parser's reason, never an empty element. A test asserts it, and a sabotage that renders nothing on error fails it.
- The Mermaid renderer is not in the main bundle and loads only on a page with a Mermaid block. A build test asserts the main chunk does not contain it.
- Mermaid runs with strict security: a block containing an HTML label, a click callback or a script tag renders none of them. A test asserts it.

### Editing as text
- Opening a diagram block in the PRD editor shows the text beside a preview that redraws on change and shows the parse error in place. A component test asserts redraw and error.

### Visual editor
- For a Mermaid flowchart, adding a node, renaming it, connecting it and deleting an edge in the visual editor writes the exact expected Mermaid text into that block, keeps existing node ids and unchanged lines byte for byte, and changes no other byte of the body. A test asserts the resulting body byte for byte.
- A diagram type the visual editor does not support opens in the text editor with a note naming the type. A test asserts it.
- A Mermaid block the visual editor cannot parse opens in the text editor with a note saying so. A test asserts it.
- A block is open in one mode at a time, and switching from text to visual re-parses the current text. A test edits in text, switches, and asserts the visual editor shows the edit.
- For a sketch, moving a shape keeps its arrows attached and writes the new position into the scene text. A test asserts the scene.

### Chat editing
- An assistant reply that changes a diagram arrives as an approve/reject card with before and after renders and the text diff, and the body is unchanged until approval. A test asserts the body hash before and after approve and reject.
- A request to convert a sketch to a Mermaid flowchart produces a proposal whose Mermaid text has a node per shape and an edge per arrow. A test with a fixed assistant reply asserts the proposal shape.

### Approved specs
- On an approved PRD, the text editor, the visual editor and an approved chat proposal each refuse to change a diagram and name the rebaseline action. A test asserts all three and that the body hash is unchanged.
"""

_P2_LATER = ["Citations", "Rendering and failure states", "Editing as text",
             "Visual editor", "Chat editing", "Approved specs"]


#: GRPH-2731. Approved specs names the three editors by role ("the text editor, the
#: visual editor and an approved chat proposal", in its clause) and must wait on each,
#: not only on Diagram blocks. Visual editor and Chat editing name "the text editor" /
#: "the text diff" and depend on Editing as text.
_P2_EXPECTED = {
    "Citations": ["Diagram blocks"],
    # GRPH-2751. Rendering shares `web/src/lib/markdown.tsx` with Citations and
    # neither already depended on the other, so the later section waits.
    "Rendering and failure states": ["Diagram blocks", "Citations"],
    "Editing as text": ["Diagram blocks", "Citations", "Rendering and failure states"],
    "Visual editor": ["Editing as text", "Diagram blocks"],
    "Chat editing": ["Editing as text", "Diagram blocks", "Visual editor"],
    # GRPH-2894. "the visual editor" in lowercase prose is not a reference to the section,
    # so Visual editor is waited on through Chat editing, which depends on it.
    "Approved specs": ["Editing as text", "Chat editing", "Diagram blocks"],
}


def test_p2_every_later_section_depends_on_diagram_blocks(client, auth, monkeypatch):
    """Replay GRPH-P2: each section acting on a diagram block depends on Diagram blocks,
    and Approved specs also waits on the three editor sections it builds on.
    Sections that share a file and were otherwise unordered also wait on the earlier
    one (GRPH-2751)."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Diagrams in specs", "body": _P2_BODY},
                      headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = {p["section"]: p for p in dry["proposals"]}
    assert "Diagram blocks" in by
    assert by["Diagram blocks"]["depends_on"] == []
    for section in _P2_LATER:
        deps = by[section]["depends_on"]
        assert [d["section"] for d in deps] == _P2_EXPECTED[section], (section, deps)
        blocks = next(d for d in deps if d["section"] == "Diagram blocks")
        assert "introduces" in blocks["why"], blocks
    approved = {d["section"]: d for d in by["Approved specs"]["depends_on"]}
    assert "subject" in approved["Editing as text"]["why"]
    assert "subject" in approved["Chat editing"]["why"]
    assert dry["link_cycles"] == []


_INTRO_PRD = """\
# Diagrams

## Diagram blocks
A diagram block is a fenced region of a document body that draws a picture. A sketch scene is a JSON document of shapes and arrows that a sketch block holds.

## Citations
A citation token in a diagram block links to a real thing in the project, and a token that no longer resolves says so.

## Visual editor
The visual editor edits the sketch scene: it moves shapes and keeps every arrow attached when a shape moves.

## Acceptance
### Diagram blocks
- a diagram block renders as a picture
### Citations
- a citation token in a diagram block links to its thing
### Visual editor
- the visual editor writes the sketch scene back to the block
"""


def test_a_first_section_introducing_a_name_links_every_later_section(client, auth, monkeypatch):
    """The first section introduces 'a diagram block' and 'the sketch scene'; each later
    section's proposal depends on it, and create writes the dependency onto the items."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Item, Link
    from tests.prd_approve import approve_id

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Diagrams", "body": _INTRO_PRD},
                      headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = {p["section"]: p for p in dry["proposals"]}
    assert by["Diagram blocks"]["depends_on"] == []
    for section in ("Citations", "Visual editor"):
        deps = by[section]["depends_on"]
        assert [d["section"] for d in deps] == ["Diagram blocks"], (section, deps)
        assert "introduces" in deps[0]["why"], deps[0]
    assert dry["link_cycles"] == []

    approve_id(prd["id"])
    db = SessionLocal()
    try:
        prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True)
        items = {it.prd_section: it.key for it in db.scalars(
            select(Item).where(Item.prd_id == prd["id"]))}
        base = items["Diagram blocks"]
        for section in ("Citations", "Visual editor"):
            rows = list(db.scalars(select(Link).where(
                Link.type == "dependency", Link.a == items[section], Link.b == base)))
            assert rows, (section, items)
    finally:
        db.close()


def test_introduced_links_need_a_multiword_name_and_skip_records_and_clauseless():
    """Unit pins: a single ordinary word is not a name (GRPH-1895), a record definition is
    left to propose_section_links, a clause-less section is never a target, and a pair
    already in `existing` is not repeated."""
    order = ["Framing", "Blocks", "Editor", "Model", "Build", "Run book", "Replay"]
    bodies = {
        "Framing": "A widget block is a fenced region.",
        "Blocks": "A diagram block is a fenced region that draws a picture.",
        "Editor": "The editor opens a diagram block beside a preview.",
        "Model": "An item is a record with a status.",
        "Build": "The builder claims an item and moves it on.",
        "Run book": "An import run is a record: project and commit.",
        "Replay": "Replay reads the item and files into the import run.",
    }
    proposed = {"Blocks", "Editor", "Model", "Build", "Run book", "Replay"}
    edges = prd_svc.propose_introduced_links(order, bodies, proposed, [], {"Framing"})
    pairs = {(e["section"], e["depends_on"]) for e in edges}
    assert ("Editor", "Blocks") in pairs
    assert ("Build", "Model") not in pairs
    assert ("Replay", "Run book") not in pairs
    assert all(e["depends_on"] != "Framing" for e in edges)
    again = prd_svc.propose_introduced_links(
        order, bodies, proposed, [{"section": "Editor", "depends_on": "Blocks"}], {"Framing"})
    assert ("Editor", "Blocks") not in {(e["section"], e["depends_on"]) for e in again}


def test_everyday_prose_does_not_introduce_a_head_noun_dependency():
    """GRPH-2681 bounce. "The <adj> <noun> is a ..." must not make a later bare noun,
    or the full phrase of a generic modifier, depend on the definer.

    The repro: Sync says "The retry limit is a constant of five. The default value is
    a string." Export says "limit" and Search says "default value". Neither depends on
    Sync. "The main goal is a faster loop" does not make a later "goal" depend on it,
    including when the heading is "Goals".

    A denoting name still links on its full phrase ("retry limit"), and the head noun
    still links when the heading carries it ("Diagram blocks" carries "diagram").
    Sabotage: always match the head noun, or stop skipping a generic modifier — the
    repro edges come back.
    """
    order = ["Sync", "Export", "Search", "Intent", "Pace", "Goals", "Finish"]
    bodies = {
        "Sync": "The retry limit is a constant of five. The default value is a string.",
        "Export": "a file over the size limit is refused.",
        "Search": "returns the default value of each field.",
        "Intent": "The main goal is a faster loop.",
        "Pace": "the drain meets the goal.",
        "Goals": "The main goal is a faster loop.",
        "Finish": "the drain meets the goal.",
    }
    edges = prd_svc.propose_introduced_links(order, bodies, set(order), [], set())
    pairs = {(e["section"], e["depends_on"]) for e in edges}
    assert ("Export", "Sync") not in pairs, edges
    assert ("Search", "Sync") not in pairs, edges
    assert ("Pace", "Intent") not in pairs, edges
    assert ("Finish", "Goals") not in pairs, edges
    assert pairs == set()

    named = prd_svc.propose_introduced_links(
        ["Sync", "Export"],
        {
            "Sync": "The retry limit is a constant of five.",
            "Export": "honours the retry limit when a file is over the size limit.",
        },
        {"Sync", "Export"}, [], set())
    assert {(e["section"], e["depends_on"]) for e in named} == {("Export", "Sync")}
    assert named[0]["matched"].lower() == "retry limit"

    carried = prd_svc.propose_introduced_links(
        ["Diagram blocks", "Citations"],
        {
            "Diagram blocks": "A Mermaid diagram is a fenced block.",
            "Citations": "a citation sits above the diagram.",
        },
        {"Diagram blocks", "Citations"}, [], set())
    assert {(e["section"], e["depends_on"]) for e in carried} == {
        ("Citations", "Diagram blocks")}
    assert carried[0]["matched"].lower() == "diagram"


# ── GRPH-2731: a section named by role, not by its heading's title word ─────────────────
#
# P2's Approved specs builds on the three editors, but its body says "Every editor,
# visual and chat included" and only its clause writes "the text editor, the visual
# editor and an approved chat proposal". Decompose linked only Diagram blocks (the
# introduced "diagram"), so the drain delegated Approved specs before any editor
# existed and its builder released it blocked. Sabotage: drop the subject route from
# `_reference`, or pass bodies without the clauses at the decompose caller — the P2
# replay goes red.


def test_heading_subject_is_the_noun_a_gerund_heading_is_built_from():
    assert prd_svc._heading_subject("Chat editing") == "chat"
    assert prd_svc._heading_subject("Editing as text") == "text"
    assert prd_svc._heading_subject("Rendering and failure states") == "failure states"
    assert prd_svc._heading_subject("7. Draining the line") == "line"
    # A plain noun heading's subject is the heading itself, which _heading_matcher
    # already matches; no bare noun leaks from it.
    assert prd_svc._heading_subject("Visual editor") is None
    assert prd_svc._heading_subject("Approved specs") is None
    assert prd_svc._heading_subject("Diagram blocks") is None
    assert prd_svc._heading_subject("Citations") is None
    assert prd_svc._heading_subject("Something else") is None
    assert prd_svc._heading_subject("The thing") is None


def test_a_body_naming_a_gerund_headings_subject_depends_on_it():
    order = ["Chat editing", "Approved specs"]
    bodies = {"Chat editing": "The assistant proposes a diagram change.",
              "Approved specs": "Every editor, visual and chat included, refuses to "
                                "change a frozen diagram."}
    edges, _ = prd_svc.propose_section_links(order, bodies, set(order))
    assert [(e["section"], e["depends_on"]) for e in edges] == [
        ("Approved specs", "Chat editing")]
    assert edges[0]["matched"].lower() == "chat"
    assert "subject" in edges[0]["why"]


def test_a_plain_noun_heading_does_not_leak_its_bare_noun():
    order = ["Approved specs", "Rebaseline"]
    bodies = {"Approved specs": "A frozen baseline.",
              "Rebaseline": "The specs change after a rebaseline."}
    edges, _ = prd_svc.propose_section_links(order, bodies, set(order))
    assert edges == []


def test_the_subject_route_only_links_a_later_section_to_an_earlier_one():
    # Diagram blocks' own "text scene" is not a dependency on the later Editing as
    # text; without the document-order gate the edge appears and cycles with the
    # introduced "diagram" edge pointing the other way.
    order = ["Diagram blocks", "Editing as text"]
    bodies = {"Diagram blocks": "A sketch holds a text scene.",
              "Editing as text": "The editor redraws as the text changes."}
    edges, _ = prd_svc.propose_section_links(order, bodies, set(order))
    assert edges == []


def test_a_heading_inside_a_longer_heading_names_the_longer_section():
    # "Issue Auth tokens to each caller" names Auth tokens, not the shorter siblings
    # "Auth" / "Tokens" whose headings sit inside it. Without longest-match-wins those
    # false edges appear and GRPH-2433 carries the clause-less siblings as framing.
    order = ["Auth", "Auth tokens", "Tokens"]
    bodies = {"Auth": "Who may enter.",
              "Auth tokens": "Issue Auth tokens to each caller.",
              "Tokens": "A credential's lifetime."}
    edges, _ = prd_svc.propose_section_links(order, bodies, set(order))
    assert edges == []
    # A standalone mention of the shorter heading still links.
    bodies["Auth tokens"] = "Issue Auth tokens to each caller, after Auth approves."
    edges, _ = prd_svc.propose_section_links(order, bodies, set(order))
    assert [(e["section"], e["depends_on"]) for e in edges] == [("Auth tokens", "Auth")]



# GRPH-2808. GRPH-P136's connector sections are headed GitHub, GitLab and Origin.

def _p136(client, auth, monkeypatch, edit=lambda body: body):
    from pathlib import Path

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    path = Path(__file__).resolve().parent / "fixtures" / "prds" / "GRPH-P136.md"
    body = edit(path.read_text(encoding="utf-8").split("\n\n", 1)[1])
    prd = client.post("/api/prds", json={"title": "P136", "body": body}, headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    return dry, {p["section"]: {d["section"]: d["why"] for d in p["depends_on"]}
                 for p in dry["proposals"]}


def test_p136_a_connector_named_in_passing_is_not_a_dependency(client, auth, monkeypatch):
    """Sabotage: match a product heading with `_heading_matcher` again, and
    "Publishing and pulling" depends on all three connectors with four cycles cut."""
    dry, deps = _p136(client, auth, monkeypatch)
    connectors = {"GitHub", "GitLab", "Origin"}
    assert not connectors & set(deps["Publishing and pulling"]), deps
    for section, on in deps.items():
        named = {t for t, why in on.items() if t in connectors and "heading" in why}
        assert not named, (section, on)
    assert dry["link_cycles"] == []
    # "This section seats that App on the installation record" is lowercase prose, so it is
    # not a reference to the section headed `The installation` either (GRPH-2894).
    assert "The installation" not in deps["GitHub"]


def test_p136_a_reference_to_the_connector_section_still_links(client, auth, monkeypatch):
    def edit(body):
        old = "`gbfleet` and `ci_pull` are the callers."
        assert old in body
        return body.replace(old, f"{old} They use the token from the GitLab section.")

    _dry_run, deps = _p136(client, auth, monkeypatch, edit)
    assert deps["Drains and CI"]["GitLab"] == 'body names the section heading "GitLab"'
    assert "Origin" not in deps["Drains and CI"]


def _section_targets(texts):
    edges, _skipped = prd_svc.propose_section_links(list(texts), texts, set(texts))
    return {(e["section"], e["depends_on"]) for e in edges}


def test_a_product_heading_links_only_where_the_section_is_cited():
    base = {"Record": "The connector is `github` or `origin`.", "GitHub": "An App.",
            "Origin": "A key.", "Auth tokens": "Issue them."}
    for text in ("GitHub and Origin mint for one hour.", "It verifies, as GitHub does.",
                 "The Origin API is called.", "`github` is the connector."):
        assert not {t for s, t in _section_targets({**base, "Use": text}) if s == "Use"}, text
    for text in ("It follows the GitHub section.", "The token is cached, as in GitHub.",
                 "See GitHub.", 'It extends "GitHub".', "The App from GitHub above mints."):
        got = {t for s, t in _section_targets({**base, "Use": text}) if s == "Use"}
        assert got == {"GitHub"}, text
    listed = _section_targets({**base, "Use": "See the GitHub, Origin and Auth tokens sections."})
    assert {t for s, t in listed if s == "Use"} == {"GitHub", "Origin", "Auth tokens"}
    assert not {t for s, t in listed if s == "Record"}


def test_a_one_word_heading_that_is_no_product_still_links_on_its_name():
    texts = {"Rendering": "Draw it.", "Export": "Export runs after Rendering."}
    assert ("Export", "Rendering") in _section_targets(texts)
    # GRPH-2894. In lowercase it is the ordinary word.
    texts["Export"] = "Export runs after rendering."
    assert _section_targets(texts) == set()


# GRPH-2811. From a dry run of GRPH-P142.
def test_a_bare_directory_shared_by_two_sections_orders_nothing():
    """P142's "Stored layout", "Storage port" and "Contracts for people" were chained on
    `web/src/features/` alone. A directory is where a file goes, not a file both edit.

    Sabotage: count a path ending in `/` as a shared file in `propose_shared_file_links`.
    """
    order = ["Contracts for people", "Storage port", "Stored layout"]
    touchpoints = {
        "Contracts for people": ["web/src/features/"],
        "Storage port": ["backend/app/services/sync_storage.py", "web/src/features/"],
        "Stored layout": ["web/src/features/"],
    }
    assert prd_svc.propose_shared_file_links(order, touchpoints, []) == []
    # The control: a real file shared still orders the later section.
    touchpoints["Stored layout"] = ["backend/app/services/sync_storage.py",
                                    "web/src/features/"]
    edges = prd_svc.propose_shared_file_links(order, touchpoints, [])
    assert [(e["section"], e["depends_on"]) for e in edges] == [
        ("Stored layout", "Storage port")]
    assert "web/src/features/" not in edges[0]["matched"]


def test_a_route_path_is_not_a_use_of_an_introduced_name():
    """P142's "Contracts for people" says `PUT /project-links/{link_id}/contract`, and
    "project-links" was read as "project link", which an earlier section introduces.

    Sabotage: stop blanking route paths in `propose_introduced_links`.
    """
    order = ["Citations", "Contracts"]
    bodies = {
        "Citations": "A project link is a row on the same box.",
        "Contracts": "`PUT /project-links/{link_id}/contract` stores a new version.",
    }
    assert prd_svc.propose_introduced_links(order, bodies, set(order), []) == []
    # The control: the name in prose is still a use.
    bodies["Contracts"] = "Each project link carries one contract."
    edges = prd_svc.propose_introduced_links(order, bodies, set(order), [])
    assert [(e["section"], e["depends_on"]) for e in edges] == [("Contracts", "Citations")]


def test_a_name_the_problem_already_uses_is_not_introduced_later():
    """P142's Problem says "the one live project link". A grill note under "Citations in
    every body" ("A project link is a row on the same box") describes that existing
    thing, so "the project links panel" under "Contracts for people" does not wait on it.
    Goals are not read: P2's Goals say "Mermaid diagrams" before Diagram blocks defines one.
    """
    order = ["Citations", "Contracts"]
    bodies = {
        "Citations": "A project link is a row on the same box.",
        "Contracts": "The project links panel shows whether each link has a contract.",
    }
    problem = "The one live project link carries no contract."
    assert prd_svc.propose_introduced_links(
        order, bodies, set(order), [], framing=problem) == []
    edges = prd_svc.propose_introduced_links(order, bodies, set(order), [])
    assert [(e["section"], e["depends_on"]) for e in edges] == [("Contracts", "Citations")]


def test_p142_contracts_does_not_wait_on_citations(client, auth, monkeypatch):
    """Through `decompose`: the Problem is what passes `framing`.

    Sabotage: pass no `framing` from `decompose` and the edge comes back on
    "project links".
    """
    from pathlib import Path

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    path = Path(__file__).resolve().parent / "fixtures" / "prds" / "GRPH-P142.md"
    body = path.read_text(encoding="utf-8").split("\n\n", 1)[1]
    prd = client.post("/api/prds", json={"title": "P142", "body": body}, headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = {p["section"]: p for p in dry["proposals"]}
    deps = [d["section"] for d in by["Contracts for people"]["depends_on"]]
    assert "Citations in every body" not in deps, by["Contracts for people"]["depends_on"]


# GRPH-3167. GRPH-P152's S1 adds the four categories; S2 writes a record per category and
# S3 sends each new category. Neither names S1's heading, so both started beside it.
def test_p152_sections_that_act_on_the_added_categories_depend_on_s1(client, auth):
    """Sabotage: stop filling `added` in `propose_introduced_links` and S2 and S3 come back
    with no dependency on S1 (asserted below)."""
    from pathlib import Path

    from tests.test_decompose_corpus import read_corpus

    path = Path(__file__).resolve().parent / "fixtures" / "prds" / "GRPH-P152.md"
    _prd_id, _version, body = read_corpus(path)
    by = _dry(client, auth, body)
    s1 = "S1. Categories and the scan record"
    for section in ("S2. Scanner scripts", "S3. Scan health in the stack report"):
        deps = {d["section"]: d for d in by[section]["depends_on"]}
        assert s1 in deps, by[section]["depends_on"]
        assert "adds the categories" in deps[s1]["why"], deps[s1]
    assert {d["section"] for d in by[s1]["depends_on"]} == set(), by[s1]["depends_on"]


def test_an_added_noun_needs_the_heading_and_the_add_clause():
    order = ["Categories", "Scripts", "Other"]
    bodies = {"Categories": "- Add the four categories to `CATEGORIES`.",
              "Scripts": "One script per category.",
              "Other": "Nothing relevant here."}
    edges = prd_svc.propose_introduced_links(order, bodies, set(order), [])
    assert [(e["section"], e["depends_on"]) for e in edges] == [("Scripts", "Categories")]
    # A heading that does not carry the noun adds nothing a later section waits on.
    bodies2 = {**bodies}
    edges = prd_svc.propose_introduced_links(["Setup", "Scripts"],
                                             {"Setup": bodies2["Categories"],
                                              "Scripts": bodies2["Scripts"]},
                                             {"Setup", "Scripts"}, [])
    assert edges == []
    assert prd_svc._added_nouns("Add the categories as rows.") == []

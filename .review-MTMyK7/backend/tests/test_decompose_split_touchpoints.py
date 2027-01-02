"""A section's caller-supplied touchpoints reach every piece of its split.

GRPH-2123, found decomposing GRPH-P110 on 2026.12.8 (dry run, 2026-12-02). With
`touchpoints={"Install command": [...], "Failure modes": [...]}` only the remainder got
the paths; every named piece ("The env file is never rewritten once it exists", "Binds
to this computer only", "What counts as an existing install") came back with
`touchpoints: []`. Without the override the same pieces inherited the inferred section
paths, so passing touchpoints made the pieces worse: a piece with no touchpoints cannot
open a PR. And a clause the remainder carried was still listed in `unplaced_clauses`.
"""
from app.services import prds as prd_svc
from tests.test_decompose_split_clauses import _FAILURES, _INSTALL, _P110_BODY

_GIVEN = {
    _INSTALL: ["cli/src/gban/server.py", "cli/tests/test_server_install.py"],
    _FAILURES: ["cli/src/gban/server.py", "cli/tests/test_server_failures.py"],
}


def _proposals(client, auth, monkeypatch, touchpoints):
    from app.db import SessionLocal

    # No embedder in the test: the semantic touchpoint tier proposes nothing.
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "P110", "body": _P110_BODY},
                      headers=auth).json()
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), touchpoints=touchpoints)
    finally:
        db.close()
    return {p["section"]: p for p in out["proposals"]}


def test_every_piece_of_a_split_inherits_the_given_section_touchpoints(client, auth, monkeypatch):
    """Named pieces and the remainder all carry the caller's paths, marked inherited."""
    props = _proposals(client, auth, monkeypatch, _GIVEN)
    for section in (_INSTALL, _FAILURES):
        p = props[section]
        subs = p["sub_items"]
        assert subs, (section, p["split_refused"])
        named = [s for s in subs if not s.get("remainder")]
        assert named and any(s.get("remainder") for s in subs), subs
        for sub in subs:
            assert sub["touchpoints"] == _GIVEN[section], (section, sub["heading"])
            assert "no touchpoints" not in sub["blocker"], (section, sub["heading"])
        for sub in named:
            assert sub["touchpoints_inherited"] is True, (section, sub["heading"])
            # GRPH-2512. Borrowed, so blocked naming the paths to confirm.
            assert sub["touchpoints_inherited_paths"] == _GIVEN[section]
            assert "touchpoints inherited from the section" in sub["blocker"]
        # GRPH-2512. No piece named a given path, so each is reported for the caller to
        # key to a piece, even though the pieces carry them.
        assert p["unassigned_touchpoints"] == _GIVEN[section]


def test_a_split_with_named_pieces_and_a_remainder_gives_each_the_override(
        client, auth, monkeypatch):
    """The item's shape: two named pieces plus a remainder, all with the given paths."""
    p = _proposals(client, auth, monkeypatch, _GIVEN)[_INSTALL]
    assert [s["heading"] for s in p["sub_items"]] == [
        "The env file is never rewritten once it exists",
        "Binds to this computer only",
        "remainder",
    ]
    for sub in p["sub_items"]:
        assert sub["touchpoints"] == _GIVEN[_INSTALL], sub["heading"]
        if sub.get("remainder"):
            assert sub["blocker"] == "", (sub["heading"], sub["blocker"])
        else:
            # GRPH-2512. A piece that borrowed the section's paths is blocked naming them.
            assert sub["blocker"] == prd_svc._inherited_blocker(_GIVEN[_INSTALL]), \
                (sub["heading"], sub["blocker"])


def test_no_clause_is_both_on_a_piece_and_unplaced(client, auth, monkeypatch):
    """A clause on any piece, the remainder included, is not listed as unplaced."""
    for given in (_GIVEN, None):
        props = _proposals(client, auth, monkeypatch, given)
        for section in (_INSTALL, _FAILURES):
            p = props[section]
            if not p["sub_items"]:
                continue
            on_pieces = {c for s in p["sub_items"] for c in s["clauses"]}
            assert any(s.get("remainder") for s in p["sub_items"]), section
            assert p["unplaced_clauses"] is not None
            assert not on_pieces & set(p["unplaced_clauses"]), \
                (section, "a clause is both placed and unplaced")


# GRPH-2510, found filing GRPH-P127 (2026-12-14). With the section's touchpoints given,
# every paragraph piece of "Directory-resolved agent config" came back with exactly that
# list: the `gban whoami` part and the `gbfleet mcp` part both carried only
# `cli/src/gban/setup.py` and `cli/src/gban/mcp.py`. A piece that named none of the given
# paths inherited all of them and was never proposed on by its own text.
_AGENT = "Agent config"
_AGENT_BODY = """\
# Agents

## Agent config

Whoami follows the directory: update `cli/src/gban/cli.py` so `gban whoami` prints the \
project the directory resolves to and says it came from the directory.

The harness entry resolves too: `gbfleet mcp` resolves its repository and project from the \
directory it starts in and refuses an unresolved one.

Keys stay one per project and setting up a second repository leaves the first key in place.

## Acceptance

### Agent config
- `gban whoami` prints the project the directory resolves to
- `gbfleet mcp` resolves its repository and project from the directory
- Keys stay one per project and setting up a second repository leaves the first key
"""
_AGENT_GIVEN = {_AGENT: ["cli/src/gban/setup.py", "cli/src/gban/mcp.py"]}
_PART_CLI = "part 1: Whoami follows the directory: update cli/src/gban/cli.py"
_PART_MCP = "part 2: The harness entry resolves too: gbfleet"
_PART_KEYS = "part 3: Keys stay one per project and"


def _agent_decompose(client, auth, monkeypatch, approve=False, **kw):
    from app.db import SessionLocal
    from app.services import code_graph
    from tests.prd_approve import approve_id

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Agents", "body": _AGENT_BODY},
                      headers=auth).json()
    if approve:
        approve_id(prd["id"])
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=[
            {"path": p, "kind": "file", "summary": s} for p, s in (
                ("cli/src/gban/cli.py", "gban command line entry"),
                ("cli/src/gban/setup.py", "gban setup writes harness config"),
                ("cli/src/gban/mcp.py", "gban mcp stdio proxy"),
                ("fleet/src/gbfleet/cli.py", "gbfleet command line entry"),
                ("fleet/src/gbfleet/mcp.py", "gbfleet mcp server"),
            )])
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), **kw)
    finally:
        db.close()
    [p] = [p for p in out["proposals"] if p["section"] == _AGENT]
    return prd["id"], p


def test_split_pieces_get_their_own_touchpoints_not_the_sections(client, auth, monkeypatch):
    """Two pieces naming disjoint files get different lists, each with its own file."""
    _prd, p = _agent_decompose(client, auth, monkeypatch, touchpoints=_AGENT_GIVEN)
    by = {s["heading"]: s for s in p["sub_items"]}
    assert _PART_CLI in by and _PART_MCP in by, (list(by), p["split_refused"])
    cli_tps, mcp_tps = by[_PART_CLI]["touchpoints"], by[_PART_MCP]["touchpoints"]
    assert cli_tps != mcp_tps
    assert "cli/src/gban/cli.py" in cli_tps, cli_tps
    assert "fleet/src/gbfleet/mcp.py" in mcp_tps, mcp_tps
    assert "fleet/src/gbfleet/mcp.py" not in cli_tps
    for heading in (_PART_CLI, _PART_MCP):
        assert set(by[heading]["touchpoints"]) - set(_AGENT_GIVEN[_AGENT]), heading
        assert by[heading]["touchpoints_inherited"] is False, heading


def test_a_backticked_command_places_its_file_on_the_piece(client, auth, monkeypatch):
    """`gbfleet mcp` is placed by the code graph on the piece that names it."""
    for given in (_AGENT_GIVEN, None):
        _prd, p = _agent_decompose(client, auth, monkeypatch, touchpoints=given)
        by = {s["heading"]: s for s in p["sub_items"]}
        assert "fleet/src/gbfleet/mcp.py" in by[_PART_MCP]["touchpoints"], (
            given, by[_PART_MCP]["touchpoints"])


def test_a_piece_that_places_nothing_inherits_and_is_named(client, auth, monkeypatch):
    """Nothing of its own: the section's list, and the proposal says which piece borrowed."""
    _prd, p = _agent_decompose(client, auth, monkeypatch, touchpoints=_AGENT_GIVEN)
    by = {s["heading"]: s for s in p["sub_items"]}
    keys = by[_PART_KEYS]
    assert keys["touchpoints"] == _AGENT_GIVEN[_AGENT]
    assert keys["touchpoints_inherited"] is True
    assert p["touchpoints_inherited_pieces"] == [_PART_KEYS]


def test_an_unsplit_section_names_no_inherited_pieces(client, auth, monkeypatch):
    """Null when nothing was split, not an empty list that reads as 'all proposed'."""
    props = _proposals(client, auth, monkeypatch, None)
    for p in props.values():
        if not p["sub_items"]:
            assert p["touchpoints_inherited_pieces"] is None, p["section"]


def test_a_split_piece_title_matches_its_body_heading(client, auth, monkeypatch):
    """The item titled part N carries `### part N` for its own text."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Item

    prd_id, p = _agent_decompose(client, auth, monkeypatch, approve=True,
                                 touchpoints=_AGENT_GIVEN)
    for sub in p["sub_items"]:
        if sub.get("remainder"):
            continue
        assert f"### {sub['heading']}\n" in sub["description"], sub["heading"]
    _prd2, _p2 = _agent_decompose(client, auth, monkeypatch, approve=True, create=True,
                                  touchpoints=_AGENT_GIVEN)
    db = SessionLocal()
    try:
        rows = list(db.scalars(select(Item).where(
            Item.prd_id == _prd2, Item.prd_section == _AGENT)))
        parts = [r for r in rows if " — part " in r.title]
        assert len(parts) >= 2, [r.title for r in rows]
        for row in parts:
            heading = row.title.split(" — ", 1)[1]
            assert f"### {heading}\n" in row.description, row.title
            n = heading.split(":", 1)[0]
            own = [ln for ln in row.description.splitlines() if ln.startswith(f"### {n}:")]
            assert own == [f"### {heading}"], (row.title, own)
    finally:
        db.close()


# GRPH-2512, found reviewing merge f792e153 (GRPH-1910 against GRPH-1906). A piece that
# named none of the given paths received ALL of them, its sibling's included, and a path
# no piece named was not reported; and the paths a piece borrowed from its section left
# no trace on the filed item, so GRPH-P127's pieces read as having resolved their own.
_ALERT = "Alert"
_ALERT_GIVEN = ["backend/app/alert.py", "web/src/Counter.tsx", "docs/alert.md"]
_ALERT_BODY = """\
# Alerts

## Alert

### Server
The server raises the alert in `backend/app/alert.py` when a drain stalls and records \
when it was raised.

### Bell
The bell shows how many alerts are open and clears them once somebody reads them.

## Acceptance

### Alert
- The server raises the alert when a drain stalls
- The server records when the alert was raised
- The bell shows how many alerts are open
"""


def _alert_decompose(client, auth, monkeypatch, body=_ALERT_BODY, **kw):
    from app.db import SessionLocal
    from tests.prd_approve import approve_id

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Alerts", "body": body},
                      headers=auth).json()
    approve_id(prd["id"])
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), **kw)
    finally:
        db.close()
    [p] = [p for p in out["proposals"] if p["section"] == _ALERT]
    return out, p


def test_an_unnamed_piece_gets_no_siblings_path_and_the_leftover_is_reported(
        client, auth, monkeypatch):
    """Bell names nothing: it does not get Server's path, and an unnamed path is listed."""
    _out, p = _alert_decompose(client, auth, monkeypatch,
                               touchpoints={_ALERT: _ALERT_GIVEN})
    by = {s["heading"]: s for s in p["sub_items"]}
    assert {"Server", "Bell"} <= set(by), (list(by), p["split_refused"])
    assert by["Server"]["touchpoints"] == ["backend/app/alert.py"]
    assert by["Server"]["touchpoints_inherited"] is False
    assert "backend/app/alert.py" not in by["Bell"]["touchpoints"], by["Bell"]["touchpoints"]
    assert by["Bell"]["touchpoints"] == ["web/src/Counter.tsx", "docs/alert.md"]
    assert by["Bell"]["touchpoints_inherited"] is True
    assert "docs/alert.md" in p["unassigned_touchpoints"], p["unassigned_touchpoints"]
    assert "backend/app/alert.py" not in p["unassigned_touchpoints"]


def _filed(out, section=_ALERT):
    from app.db import SessionLocal
    from app.models import Item

    db = SessionLocal()
    try:
        rows = [db.get(Item, i) for i in out["created"]]
        return {r.title.split(" — ", 1)[-1]: (r.status, r.blocker, list(r.evidence or []),
                                              list(r.touchpoints or []))
                for r in rows if r.prd_section == section}
    finally:
        db.close()


def test_a_filed_piece_that_borrowed_paths_says_so_and_is_blocked(client, auth, monkeypatch):
    """create=true: the borrowed paths are on the item as a note and a blocker."""
    out, _p = _alert_decompose(client, auth, monkeypatch, create=True,
                               touchpoints={_ALERT: _ALERT_GIVEN})
    rows = _filed(out)
    status, blocker, evidence, tps = rows["Bell"]
    assert tps == ["web/src/Counter.tsx", "docs/alert.md"]
    assert status == "blocked"
    assert blocker == prd_svc._inherited_blocker(tps), blocker
    notes = [e["detail"] for e in evidence if e.get("kind") == "note"]
    assert prd_svc._inherited_note(tps) in notes, notes


def test_a_filed_piece_that_resolved_its_own_paths_carries_no_such_note(
        client, auth, monkeypatch):
    """Server named its path: no inherited note, no inherited blocker."""
    out, _p = _alert_decompose(client, auth, monkeypatch, create=True,
                               touchpoints={_ALERT: _ALERT_GIVEN})
    status, blocker, evidence, tps = _filed(out)["Server"]
    assert tps == ["backend/app/alert.py"]
    assert "inherited" not in blocker, blocker
    assert status == "backlog", (status, blocker)
    assert not [e for e in evidence if "inherited" in (e.get("detail") or "")], evidence


def test_a_touches_line_path_a_piece_did_not_name_is_marked_inherited(
        client, auth, monkeypatch):
    """GRPH-2380's `Touches:` line is borrowed by every piece that did not name the path."""
    body = _ALERT_BODY.replace(
        "clears them once somebody reads them.\n",
        "clears them once somebody reads them.\n\n"
        "Touches: `backend/app/alert.py`, `docs/alert.md`\n")
    _out, p = _alert_decompose(client, auth, monkeypatch, body=body,
                               touchpoints={_ALERT: _ALERT_GIVEN[:2]})
    by = {s["heading"]: s for s in p["sub_items"]}
    assert {"Server", "Bell"} <= set(by), (list(by), p["split_refused"])
    # Server named `alert.py` itself; only the docs path is borrowed.
    assert by["Server"]["touchpoints_inherited"] is True
    assert by["Server"]["touchpoints_inherited_paths"] == ["docs/alert.md"]
    assert prd_svc._inherited_blocker(["docs/alert.md"]) in by["Server"]["blocker"]
    assert "docs/alert.md" in by["Bell"]["touchpoints_inherited_paths"]
    assert "backend/app/alert.py" in by["Bell"]["touchpoints_inherited_paths"]
    assert by["Bell"]["touchpoints_inherited"] is True


# GRPH-2654, found filing GRPH-P135 (2026-12-17). "What is published" was given
# backend/app/services/bench_snapshot.py. Two pieces inherited that list. The third
# says "the page shows", which the code graph reads as a view and places on
# `web/src/features/`. That guess was the piece's own touchpoints, so the override
# never landed and the item was filed unblocked in the web app.
_PUBLISHED = "What is published"
_PUBLISHED_OVERRIDE = [
    "backend/app/services/bench_snapshot.py",
    "backend/tests/test_bench_snapshot.py",
]
_PUBLISHED_BODY = """\
# Benchmarks

## What is published

Each published row is one bench rollup naming its vendor, its model and its adapter.

A cell whose sample count sits below the floor renders as insufficient, and a plumbing \
outcome counts as excluded.

Every row shows its run date and the page shows the snapshot date, and a superseded \
harness is labelled stale.

## Acceptance

### What is published
- Each published row is one bench rollup naming its vendor, its model and its adapter
- A cell whose sample count sits below the floor renders as insufficient, and a plumbing \
outcome counts as excluded
- Every row shows its run date and the page shows the snapshot date, and a superseded \
harness is labelled stale
"""


def _published_decompose(client, auth, monkeypatch, **kw):
    from app.db import SessionLocal
    from app.services import code_graph
    from tests.prd_approve import approve_id

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Benchmarks", "body": _PUBLISHED_BODY},
                      headers=auth).json()
    approve_id(prd["id"])
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=[
            {"path": "web/src/features/rules/RulesView.tsx", "kind": "file",
             "summary": "rules page"},
            {"path": "web/src/features/bench/BenchView.tsx", "kind": "file",
             "summary": "benchmarks page"},
        ])
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), **kw)
    finally:
        db.close()
    [p] = [p for p in out["proposals"] if p["section"] == _PUBLISHED]
    return out, p


def _page_piece(proposal):
    """The piece whose text says "the page shows" — the one the graph places itself."""
    hits = [s for s in proposal["sub_items"]
            if "the page shows" in (s.get("description") or "")]
    assert len(hits) == 1, ([s["heading"] for s in proposal["sub_items"]],
                            proposal["split_refused"])
    return hits[0]


def test_a_graph_guess_does_not_outrank_the_sections_touchpoints(
        client, auth, monkeypatch):
    """Every filed piece carries the override, including the one the graph placed.

    Sabotage: count a view guess as the piece's own path (apply the override only
    when the piece inherited, i.e. when the graph proposed nothing). The page piece
    keeps `web/src/features/` and this test fails.
    """
    _out, bare = _published_decompose(client, auth, monkeypatch)
    page = _page_piece(bare)
    graph_paths = [t for t in page["touchpoints"] if "web/src/features" in t]
    assert graph_paths, page["touchpoints"]
    assert page["touchpoints_inherited"] is False

    out, proposed = _published_decompose(
        client, auth, monkeypatch, create=True,
        touchpoints={_PUBLISHED: _PUBLISHED_OVERRIDE})
    assert proposed["sub_items"], proposed["split_refused"]
    assert _page_piece(proposed)["heading"]
    for sub in proposed["sub_items"]:
        assert sub["touchpoints"] == _PUBLISHED_OVERRIDE, (sub["heading"], sub["touchpoints"])
        assert not set(sub["touchpoints"]) & set(graph_paths), sub["heading"]
    filed = _filed(out, _PUBLISHED)
    assert len(filed) == len(proposed["sub_items"]), filed
    for heading, (_status, _blocker, _evidence, tps) in filed.items():
        assert tps == _PUBLISHED_OVERRIDE, (heading, tps)
        assert not set(tps) & set(graph_paths), heading

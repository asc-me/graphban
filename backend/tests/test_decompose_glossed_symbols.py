"""decompose of GRPH-P143 places the review hold, the sign-off, and the fleet view's file.

GRPH-2821. A dry run of GRPH-P143 on the box gave "Spawning through a review hold" no
touchpoints (Problem glosses the hold as `_occupy_review_globs`; the section only says
"review hold"), gave "Re-review of conflicted hunks" `fleet/src/gbfleet/matrix.py` and
`fleet/src/gbfleet/harnesses.py` (which define the classes `Evidence` and `Entry`) and
no backend path, and gave "Telemetry" the bare directory `web/src/features/fleet/`.

The body is GRPH-P143's corpus export (`fixtures/prds/GRPH-P143.md`, body_hash
7727582618808ce0). The corpus graph has no `owns` edges, so this file supplies them: its
graph is the slice of this repository's code map those sections reach, with the `owns`
edges `gban codemap` sends (private names included, GRPH-2817).
"""
from pathlib import Path
from types import SimpleNamespace

from app.services import prds as prd_svc
from tests.decompose_call import decompose

# GRPH-P143, approved v1.0: the corpus export, header removed.
_P143_FILE = Path(__file__).resolve().parent / "fixtures" / "prds" / "GRPH-P143.md"
_P143 = _P143_FILE.read_text(encoding="utf-8").split("\n\n", 1)[1]

_COLLISION = "backend/app/services/collision.py"
_FLEET = "backend/app/services/fleet.py"
_DELEGATION = "backend/app/services/delegation.py"
_MATRIX = "fleet/src/gbfleet/matrix.py"
_HARNESSES = "fleet/src/gbfleet/harnesses.py"
_UNTIL_REVIEW = "fleet/src/gbfleet/until_review.py"
_FLEET_VIEW = "web/src/features/fleet/FleetView.tsx"

_NODES = [
    {"path": _COLLISION, "kind": "file",
     "summary": "Collision-aware clustering (PRD-10 v2 core, AL-192)."},
    {"path": _FLEET, "kind": "file",
     "summary": "Agents as first-class, and the one clock that governs them (PRD-17 / GRPH-331)."},
    {"path": _DELEGATION, "kind": "file", "summary": "Delegation and the item brief."},
    {"path": "backend/app/services/items.py", "kind": "file", "summary": "Items."},
    {"path": "backend/alembic/versions/0001_init.py", "kind": "file", "summary": "migrations"},
    {"path": _MATRIX, "kind": "file",
     "summary": "The preference matrix and the resolver (PRD-37 D2, D5-D8, D14-D19)."},
    {"path": _HARNESSES, "kind": "file",
     "summary": "The one list of harnesses this fleet can start (GRPH-2760)."},
    {"path": _UNTIL_REVIEW, "kind": "file",
     "summary": "Review staffing and holds for `gbfleet until` (split from `until.py`, GRPH-2455)."},
    {"path": "fleet/src/gbfleet/until.py", "kind": "file", "summary": "gbfleet until."},
    {"path": "fleet/src/gbfleet/until_delegate.py", "kind": "file",
     "summary": "Spawning for `gbfleet until`."},
    {"path": "fleet/tests/test_review_after_green.py", "kind": "file",
     "summary": "A reviewer starts only once the ledger has a passing `suite_green` on the head (GRPH-2486)."},
    {"path": "web/src/features/fleet/FleetPage.tsx", "kind": "file", "summary": "Fleet page tabs."},
    {"path": _FLEET_VIEW, "kind": "file", "summary": "The fleet view."},
    {"path": "web/src/features/fleet/FleetV2View.tsx", "kind": "file", "summary": "Fleet v2."},
    {"path": "web/src/features/fleet/WatchersPanel.tsx", "kind": "file", "summary": "Watchers."},
    {"path": "web/src/features/fleet/WatchersPanel.test.tsx", "kind": "file", "summary": "test"},
    {"path": "web/src/features/fleet/wave.ts", "kind": "file", "summary": "Wave helpers."},
    {"path": "web/src/features/rules/RulesPage.tsx", "kind": "file", "summary": "The Rules page."},
    {"path": "web/src/features/tracker/Tracker.tsx", "kind": "file", "summary": "The board."},
]


def _owns(path, *names):
    return [{"src": path, "dst": f"{path}::{n}", "type": "owns"} for n in names]


_EDGES = [
    *_owns(_COLLISION, "_occupy_review_globs", "collision_clusters", "_area_holds"),
    *_owns(_FLEET, "sign_off", "bounce", "claim_review"),
    *_owns(_DELEGATION, "brief", "delegate"),
    *_owns(_MATRIX, "Evidence", "Evidence.note", "Evidence.outcome", "Row", "Row.tier"),
    *_owns(_HARNESSES, "Entry", "Entry.name", "entries"),
    *_owns(_UNTIL_REVIEW, "review_holds"),
    {"src": "fleet/tests/test_review_after_green.py", "dst": _UNTIL_REVIEW, "type": "imports"},
]

_SPAWN = "Spawning through a review hold"
_REBASE = "Rebase after the reviewed item merges"
_RECHECK = "Re-review of conflicted hunks"
_TELEMETRY = "Telemetry"


def _quiet_search(monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _describe(prd_id):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd_id).project_id
        code_graph.describe_code(db, project_id=pid, nodes=_NODES, edges=_EDGES)
    finally:
        db.close()


def _dry(client, auth):
    prd = client.post("/api/prds", json={"title": "Build through review", "body": _P143},
                      headers=auth).json()
    _describe(prd["id"])
    dry = decompose(client, auth, prd["id"])
    return dry, {p["section"]: p for p in dry["proposals"]}


def _paths(proposal):
    """Every path the proposal would hand a builder, including a split's pieces."""
    paths = list(proposal["touchpoints"])
    for sub in proposal.get("sub_items") or []:
        paths.extend(sub.get("touchpoints") or [])
    return paths


def _files(proposal):
    return {p.split("::", 1)[0] for p in _paths(proposal)}


def test_p143_places_the_review_hold_the_sign_off_and_the_fleet_view(client, auth, monkeypatch):
    """The four acceptance readings of one dry run of GRPH-P143.

    Sabotage: drop the `_glossed_symbol_files` loop in `propose_touchpoints` and
    "Spawning through a review hold" is back in `no_touchpoints`. Drop the
    `_hyphen_compound_files` loop and "Re-review" has no backend path. Drop the
    `_feature_screen_file` call in `_view_homes` and Telemetry gets the directory.
    """
    _quiet_search(monkeypatch)
    dry, by = _dry(client, auth)

    spawn = by[_SPAWN]
    assert _COLLISION in _files(spawn), spawn["touchpoint_evidence"]
    assert _SPAWN not in dry["no_touchpoints"], dry["no_touchpoints"]
    assert not spawn.get("blocker"), spawn.get("blocker")

    recheck = _files(by[_RECHECK])
    assert _MATRIX not in recheck and _HARNESSES not in recheck, recheck
    assert any(p.startswith("backend/") for p in recheck), by[_RECHECK]["touchpoint_evidence"]
    assert _FLEET in recheck, by[_RECHECK]["touchpoint_evidence"]

    for proposal in dry["proposals"]:
        dirs = [p for p in _paths(proposal) if p.split("::", 1)[0].endswith("/")]
        assert not dirs, (proposal["section"], dirs)
    assert _FLEET_VIEW in _files(by[_TELEMETRY]), by[_TELEMETRY]["touchpoint_evidence"]

    # The gloss is the hold's; the section about rebasing names no hold.
    assert _COLLISION not in _files(by[_REBASE]), by[_REBASE]["touchpoint_evidence"]


def _ns(path, kind="file", name="", summary=""):
    return SimpleNamespace(path=path, kind=kind, name=name, summary=summary)


def _es(src, dst, type_="owns"):
    return SimpleNamespace(src=src, dst=dst, type=type_)


def test_a_backticked_private_name_resolves_to_the_file_that_defines_it():
    """`_occupy_review_globs` places `collision.py`, from an `owns` edge or a symbol node.

    Sabotage: skip names that start with "_" in `_named_things`; both reads place nothing.
    """
    nodes = [_ns(_COLLISION), _ns(_FLEET)]
    text = "A review member's hold (`_occupy_review_globs`) no longer stops a sibling."
    out = prd_svc._resolve_named_things(
        nodes, text, [_es(_COLLISION, f"{_COLLISION}::_occupy_review_globs")])
    assert [(p, c) for _o, p, _e, c in out] == [(_COLLISION, False)], out
    as_node = [*nodes, _ns(f"{_COLLISION}::_occupy_review_globs", kind="symbol",
                           name="_occupy_review_globs")]
    out = prd_svc._resolve_named_things(as_node, text, [])
    assert [p.split("::", 1)[0] for _o, p, _e, _c in out] == [_COLLISION], out


def test_a_framing_gloss_places_only_a_heading_that_names_both_halves():
    nodes = [_ns(_COLLISION)]
    edges = [_es(_COLLISION, f"{_COLLISION}::_occupy_review_globs")]
    body = ("## Problem\n\nOnce an item is in `review`, it holds its files "
            "(`_occupy_review_globs`).\n\n## Spawning through a review hold\n\nSpawn.\n\n"
            "## Rebase after the reviewed item merges\n\nRebase.\n")
    placed = prd_svc._glossed_symbol_files(nodes, edges, _SPAWN, body)
    assert [p for p, _e in placed] == [f"{_COLLISION}::_occupy_review_globs"], placed
    assert prd_svc._glossed_symbol_files(nodes, edges, _REBASE, body) == []
    # "files" alone is the gloss's word but not the name's.
    assert prd_svc._glossed_symbol_files(nodes, edges, "Shared files", body) == []
    # A symbol two files define names no one file.
    two = [*edges, _es("fleet/src/gbfleet/x.py", "fleet/src/gbfleet/x.py::_occupy_review_globs")]
    assert prd_svc._glossed_symbol_files([*nodes, _ns("fleet/src/gbfleet/x.py")], two,
                                         _SPAWN, body) == []


def test_a_hyphenated_compound_places_its_one_definer_only_when_repeated():
    edges = [_es(_FLEET, f"{_FLEET}::sign_off"),
             _es(_MATRIX, f"{_MATRIX}::Row.dry_run"),
             _es("a/one.py", "a/one.py::follow_up"), _es("b/two.py", "b/two.py::follow_up")]
    twice = "The sign-off names the hunks. A sign-off without them is a full review."
    assert [p for p, _e in prd_svc._hyphen_compound_files(twice, edges)] == [
        f"{_FLEET}::sign_off"]
    assert prd_svc._hyphen_compound_files("The sign-off names the hunks.", edges) == []
    # A field, and a name two files define, place nothing however often they are said.
    assert prd_svc._hyphen_compound_files("A dry-run, then a dry-run.", edges) == []
    assert prd_svc._hyphen_compound_files("A follow-up and a follow-up.", edges) == []
    # Backticked or quoted is not prose.
    assert prd_svc._hyphen_compound_files('`sign-off` and "sign-off" once more', edges) == []


def test_a_view_in_a_feature_directory_is_its_screen_file():
    nodes = [_ns(n["path"]) for n in _NODES]
    homes = prd_svc._view_homes(nodes, "The fleet status view shows items building.")
    assert [(p, c) for p, _e, c in homes] == [(_FLEET_VIEW, False)], homes
    pages = [_ns("web/src/features/settings/form.tsx"),
             _ns("web/src/features/settings/page.tsx"), _ns("web/src/features/rules/x.tsx")]
    assert prd_svc._feature_screen_file(
        pages, "web/src/features/settings", "settings", "page") == \
        "web/src/features/settings/page.tsx"

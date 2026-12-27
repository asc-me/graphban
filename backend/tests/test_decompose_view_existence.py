"""decompose never proposes a view file the repository does not have (GRPH-2700).

Seen on GRPH-P127 "Connected repositories view": the section became an item whose only
touchpoint was `web/src/features/project/ProjectView.tsx`, a path origin/main does not
have. The project page is `web/src/features/projecthome/ProjectHome.tsx`; the view tier
fabricated a new `ProjectView.tsx` beside it instead of placing the page the graph already
holds, and the machine-report half (Settings → Machines) was not proposed at all. Nothing
surfaced it: `no_touchpoints` and every other warning were empty, so the dry run read clean.

Two rules, each with its own sabotage:
- A view the graph already holds a file for is that file, never a fabricated sibling.
  Sabotage: drop the `_existing_view_file` preference in `_view_homes`; the P127 test
  proposes `project/ProjectView.tsx` and fails.
- A view create is never proposed at a path the repository no longer has; a section whose
  only candidate is such a path reports `no_touchpoints`. Sabotage: drop the `path in gone`
  check in `_view_homes`; the deleted file is re-proposed and the test fails.
"""
from app.services import prds as prd_svc
from tests.decompose_call import decompose

_PROJECT_PAGE = "web/src/features/projecthome/ProjectHome.tsx"
_REPOS_PANEL = "web/src/features/settings/ProjectReposPanel.tsx"
_FABRICATED = "web/src/features/project/ProjectView.tsx"
_MACHINES_ROUTER = "backend/app/routers/machines.py"
_MACHINES_SERVICE = "backend/app/services/machines.py"

# P127's "Connected repositories view" section, verbatim in the parts that place files.
_P127_VIEW = (
    "Each `gban setup` / `gban adopt` report (Settings → Machines) carries the repository "
    "path and remote it set up. The project page shows, per repository, the machines that "
    "have it connected and when each last reported, and a repository on the project's list "
    "that no machine has connected shows as \"not connected\" with the `gban adopt` command."
)


def _quiet_search(monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _describe(prd_id, nodes, stale=()):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd_id).project_id
        code_graph.describe_code(db, project_id=pid, nodes=nodes)
        if stale:
            code_graph.describe_code(db, project_id=pid, nodes=[], stale=list(stale))
    finally:
        db.close()


def _make(client, auth, body):
    return client.post("/api/prds", json={"title": "P127 view", "body": body},
                       headers=auth).json()


def _section(client, auth, prd, section):
    dry = decompose(client, auth, prd["id"])
    return dry, {p["section"]: p for p in dry["proposals"]}[section]


def _p127_graph():
    return [
        {"path": _PROJECT_PAGE, "kind": "file", "name": "project home",
         "summary": "The project page: an overview of the project."},
        {"path": _REPOS_PANEL, "kind": "file", "name": "ProjectReposPanel.tsx",
         "summary": "The project's connected repositories list."},
        {"path": "web/src/features/rules/RulesPage.tsx", "kind": "file",
         "summary": "The Rules page."},
        {"path": "web/src/features/tracker/Tracker.tsx", "kind": "file",
         "summary": "The tracker board."},
        {"path": _MACHINES_ROUTER, "kind": "file", "summary": "Machine report routes."},
        {"path": _MACHINES_SERVICE, "kind": "file", "summary": "Machine reports."},
    ]


def test_a_named_page_places_the_existing_view_and_the_api_report(client, auth, monkeypatch):
    """Acceptance: the existing view and router files, not a fabricated ProjectView.tsx.

    Sabotage: drop the `_existing_view_file` preference in `_view_homes`; the view tier
    fabricates `project/ProjectView.tsx` and this test fails on both assertions.
    """
    _quiet_search(monkeypatch)
    body = (f"# Connected repositories\n\n## Connected repositories view\n{_P127_VIEW}\n\n"
            "## Acceptance\n"
            "- The project page lists each repository with the machines that reported it\n")
    prd = _make(client, auth, body)
    _describe(prd["id"], _p127_graph())
    _dry, view = _section(client, auth, prd, "Connected repositories view")
    tps = view["touchpoints"]
    assert _PROJECT_PAGE in tps, view["touchpoint_evidence"]
    assert _MACHINES_ROUTER in tps, view["touchpoint_evidence"]
    assert _FABRICATED not in tps, view["touchpoint_evidence"]
    assert not any(t.startswith("web/src/features/project/") for t in tps), tps
    # The existing view is an edit, not a create.
    ev = {e["path"]: e for e in view["touchpoint_evidence"]}
    assert ev[_PROJECT_PAGE]["create"] is False, ev[_PROJECT_PAGE]


def test_a_view_whose_only_match_is_a_deleted_file_reports_no_touchpoints(
        client, auth, monkeypatch):
    """Acceptance: a proposal whose every path is absent reports no_touchpoints.

    The provider view's file is one the repository no longer has. The view tier must not
    re-propose the deleted path as a create; the section reports no touchpoint instead.

    Sabotage: drop the `path in gone` check in `_view_homes`; the deleted ProviderView.tsx
    is fabricated as a create and this test fails.
    """
    _quiet_search(monkeypatch)
    gone = "web/src/features/provider/ProviderView.tsx"
    body = ("# Deciders\n\n## Provider view\nThe provider page shows each job's decider.\n\n"
            "## Acceptance\n- the provider page shows the decider\n")
    prd = _make(client, auth, body)
    _describe(prd["id"], [
        {"path": gone, "kind": "file", "summary": "the provider view"},
        {"path": "web/src/features/rules/RulesPage.tsx", "kind": "file",
         "summary": "The Rules page."},
        {"path": "web/src/features/tracker/Tracker.tsx", "kind": "file",
         "summary": "The tracker board."},
    ], stale=[gone])
    dry, view = _section(client, auth, prd, "Provider view")
    assert gone not in view["touchpoints"], view["touchpoint_evidence"]
    assert not any(t.startswith("web/src/features/provider") for t in view["touchpoints"])
    assert "Provider view" in dry["no_touchpoints"], dry["no_touchpoints"]


def test_a_live_view_file_is_still_proposed(client, auth, monkeypatch):
    """The control: with the provider file live, the same section places it. The gone test
    is empty because the file is deleted, not because the view phrase stops placing."""
    _quiet_search(monkeypatch)
    live = "web/src/features/provider/ProviderView.tsx"
    body = ("# Deciders\n\n## Provider view\nThe provider page shows each job's decider.\n\n"
            "## Acceptance\n- the provider page shows the decider\n")
    prd = _make(client, auth, body)
    _describe(prd["id"], [
        {"path": live, "kind": "file", "summary": "the provider view"},
        {"path": "web/src/features/rules/RulesPage.tsx", "kind": "file",
         "summary": "The Rules page."},
        {"path": "web/src/features/tracker/Tracker.tsx", "kind": "file",
         "summary": "The tracker board."},
    ])
    dry, view = _section(client, auth, prd, "Provider view")
    assert any(t.startswith("web/src/features/provider") for t in view["touchpoints"]), \
        view["touchpoint_evidence"]
    assert "Provider view" not in dry["no_touchpoints"], dry["no_touchpoints"]


def test_a_genuinely_new_view_is_still_a_create(client, auth, monkeypatch):
    """The control for the fabrication: a view the graph has no file for is still created
    (GRPH-1980/1988), so the existence check does not suppress legitimate new screens."""
    _quiet_search(monkeypatch)
    body = ("# Oversight\n\n## Oversight\n- **The oversight view.** An org-level view lists "
            "every pending request.\n\n"
            "## Acceptance\n- the oversight view lists every pending request\n")
    prd = _make(client, auth, body)
    _describe(prd["id"], [
        {"path": "web/src/features/rules/RulesPage.tsx", "kind": "file",
         "summary": "The Rules page."},
        {"path": "web/src/features/tracker/Tracker.tsx", "kind": "file",
         "summary": "The tracker board."},
    ])
    _dry, view = _section(client, auth, prd, "Oversight")
    assert "web/src/features/oversight/OversightView.tsx" in view["touchpoints"], \
        view["touchpoint_evidence"]

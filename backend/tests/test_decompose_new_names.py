"""A name a section introduces is not an unresolved noun (GRPH-2634).

Decomposing GRPH-P134's "Seeing the GitHub budget" listed `github_rate_limited` under
"the code graph placed none of", and proposed a new HostsView for "the hosts view" while
the section cites an open item for that view. The name is what the item creates. The
view is the open item's work.

Sabotage: in `decompose`, skip `separate_introduced` and leave every unplaced name on
the proposal. The GitHub-budget test goes red.
"""
from app.services import prds as prd_svc

_SECTION = "Seeing the GitHub budget"


def _budget_body(hosts_key: str) -> str:
    return f"""# Drains act as the org's own GitHub App

## {_SECTION}
1. When a GitHub call fails on a primary or secondary rate limit, gbfleet reads the reset time from the response and records one `github_rate_limited` event naming the limit (GraphQL or REST), the identity (App installation or person) and the reset time. It does not retry GitHub calls for that identity before the reset. Building continues.
2. The drain record carries the last rate-limit event per identity, so the hosts view shows "waiting on GitHub's GraphQL limit for <identity> until <time>" on every host it affects.
3. A drain notice is raised the first time a drain is held by a rate limit in a run, and clears when the reset passes.
4. Settings → GitHub shows, for the App and for the person's token where a host reports it, the remaining allowance at the last call and when it resets.

Code today: drain notices (GRPH-P99), the hosts view ({hosts_key}), drain records in `backend/app/services/drains.py`.

## Acceptance

### {_SECTION}
- A GitHub rate-limit failure records one `github_rate_limited` event with limit, identity and reset time, and no further GitHub call for that identity is made before the reset.
- The hosts view shows the rate-limit wait and its reset time on each affected host, and a drain notice is raised once per run and cleared after the reset.
- A build that needs no GitHub call continues while its drain is rate-limited.
"""


def _quiet(monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _graph(client, prd_id):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd_id).project_id
        code_graph.describe_code(db, project_id=pid, nodes=[
            {"path": "backend/app/services/drains.py", "kind": "file",
             "summary": "Drain records and the notices a drain raises."},
            {"path": "web/src/features/settings/SettingsView.tsx", "kind": "file",
             "summary": "Settings screens."},
            {"path": "web/src/features/rules/RulesView.tsx", "kind": "file",
             "summary": "The rules view."},
        ])
    finally:
        db.close()


def _all_paths(proposal: dict) -> list[str]:
    paths = list(proposal["touchpoints"])
    for sub in proposal["sub_items"]:
        paths.extend(sub.get("touchpoints") or [])
    return paths


def _section(dry: dict) -> dict:
    return {p["section"]: p for p in dry["proposals"]}[_SECTION]


def test_a_name_the_section_introduces_is_not_a_blocker_and_a_cited_view_is_not_created(
        client, auth, monkeypatch):
    """GRPH-P134's budget section. Sabotage: treat every backticked name as existing."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Link
    from tests.prd_approve import approve_id

    _quiet(monkeypatch)
    hosts = client.post("/api/items", json={"title": "Hosts view"}, headers=auth).json()
    prd = client.post("/api/prds", json={"title": "GitHub budget",
                                         "body": _budget_body(hosts["id"])},
                      headers=auth).json()
    _graph(client, prd["id"])
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    section = _section(dry)
    assert "placed none of" not in (section["blocker"] or ""), section["blocker"]
    assert "github_rate_limited" in section["introduced_names"], section["introduced_names"]
    assert "github_rate_limited" not in section["unresolved_nouns"], section["unresolved_nouns"]
    assert not [p for p in _all_paths(section) if p.endswith("HostsView.tsx")], _all_paths(section)
    assert hosts["id"] in [d["item"] for d in section["depends_on_items"]], section["depends_on_items"]
    assert "backend/app/services/drains.py" in section["touchpoints"], section["touchpoints"]

    approve_id(prd["id"])
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True)
        rows = list(db.scalars(select(Link).where(
            Link.type == "dependency", Link.b == hosts["id"])))
        assert rows, out["links"]
        assert {row.a for row in rows} <= set(out["created"])
        assert all(row.b == hosts["id"] for row in rows)
    finally:
        db.close()


def test_a_call_to_an_unknown_existing_function_still_blocks(client, auth, monkeypatch):
    """`calls` an unplaced name is still "the code graph placed none of", as before."""
    _quiet(monkeypatch)
    body = (
        "# Hook\n\n## Drain hook\n"
        "The drain in `backend/app/services/drains.py` calls `missing_hook` before it waits.\n\n"
        "## Acceptance\n### Drain hook\n- the drain calls the hook it already has\n")
    prd = client.post("/api/prds", json={"title": "Hook", "body": body}, headers=auth).json()
    _graph(client, prd["id"])
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    section = {p["section"]: p for p in dry["proposals"]}["Drain hook"]
    assert "missing_hook" in section["unresolved_nouns"], section["unresolved_nouns"]
    assert "missing_hook" not in section["introduced_names"], section["introduced_names"]
    assert "placed none of" in (section["blocker"] or ""), section["blocker"]
    assert "missing_hook" in section["blocker"]


def test_a_done_item_cited_for_a_view_does_not_take_the_surface(client, auth, monkeypatch):
    """An open item is the one that owns the surface. A done item is not that work."""
    from app.db import SessionLocal
    from app.models import Item

    _quiet(monkeypatch)
    hosts = client.post("/api/items", json={"title": "Hosts view, shipped"},
                        headers=auth).json()
    db = SessionLocal()
    try:
        row = db.get(Item, hosts["id"])
        row.status = "done"
        db.commit()
    finally:
        db.close()
    prd = client.post("/api/prds", json={"title": "GitHub budget done",
                                         "body": _budget_body(hosts["id"])},
                      headers=auth).json()
    _graph(client, prd["id"])
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    section = _section(dry)
    assert section["depends_on_items"] == [], section["depends_on_items"]
    created = [e for e in section["touchpoint_evidence"]
               if e["path"].endswith("HostsView.tsx")]
    assert created and created[0]["create"] is True, section["touchpoint_evidence"]

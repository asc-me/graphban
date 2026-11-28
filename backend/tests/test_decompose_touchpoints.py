"""decompose_prd never proposes a touchpoint the repository no longer has (GRPH-2012).

Seen on GRPH-P105 S1: the section named `web/src/features/settings/CredentialsPanel.tsx`
and the proposal came back with `web/src/features/provider/ProviderView.tsx`, a path
origin/main does not have. The server holds no checkout; a node `describe_code` marked
stale (`fresh=False`) is the graph saying the file is gone, and decompose must read it.
"""
from types import SimpleNamespace

from app.services import prds as prd_svc

_GONE = "web/src/features/provider/ProviderView.tsx"
_NAMED = "web/src/features/settings/CredentialsPanel.tsx"


def test_a_stale_node_is_never_proposed_and_a_named_live_path_is(client, auth, monkeypatch):
    from app.db import SessionLocal
    from app.services import code_graph

    # Search still ranks the gone file's old summary highest, over the floor.
    def fake_search(_db, _query, _project_id, top_k=5):
        return [(SimpleNamespace(path=_GONE, fresh=False), 0.95)][:top_k]

    monkeypatch.setattr("app.services.code_graph.search_code", fake_search)

    body = (
        "# Providers\n\n## 7. S1 — Per-job decider resolution\n"
        # Names both: the gone file verbatim, as a stale PRD would, and the live one.
        f"The decider is chosen per job. Update `{_NAMED}` to show it; "
        f"it used to live in `{_GONE}`.\n\n"
        "## Acceptance\n- each job resolves its own decider\n"
    )
    prd = client.post("/api/prds", json={"title": "Deciders", "body": body},
                      headers=auth).json()
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd["id"]).project_id
    code_graph.describe_code(db, project_id=pid, nodes=[
        {"path": _GONE, "kind": "file", "summary": "the provider view"},
        {"path": f"{_GONE}::ProviderView", "kind": "symbol", "summary": "provider view"},
        {"path": _NAMED, "kind": "file", "summary": "credentials panel"},
    ])
    # The describing agent no longer sees the file or its symbol.
    code_graph.describe_code(db, project_id=pid, nodes=[],
                             stale=[_GONE, f"{_GONE}::ProviderView"])
    db.close()

    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    s1 = {p["section"]: p for p in dry["proposals"]}["7. S1 — Per-job decider resolution"]
    assert _NAMED in s1["touchpoints"]
    assert _GONE not in s1["touchpoints"]
    assert not any(t.startswith("web/src/features/provider") for t in s1["touchpoints"])


def test_a_fresh_symbol_keeps_its_file():
    """`gone` is files with no live node at all, so a stale symbol does not drop its file."""
    nodes = [
        SimpleNamespace(path="a/b.py", fresh=True),
        SimpleNamespace(path="a/b.py::old", fresh=False),
        SimpleNamespace(path="a/c.py", fresh=False),
    ]
    live, gone = prd_svc._live_nodes(nodes)
    assert [n.path for n in live] == ["a/b.py"]
    assert gone == {"a/c.py"}

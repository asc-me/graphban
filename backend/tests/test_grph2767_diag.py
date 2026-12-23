"""Temporary diagnostic for GRPH-2767. Deleted after the reading."""
import json

from tests.prd_approve import approve_id
from tests.test_decompose_p138 import _NODES, _P138, _quiet_search


def test_diag(client, auth, monkeypatch):
    from app.db import SessionLocal
    from app.services import code_graph, prds as prd_svc

    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": "Harnesses", "body": _P138},
                      headers=auth).json()
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=_NODES)
        row = prd_svc.get_prd(db, prd["id"])
        dry = prd_svc.decompose(db, row, create=False)
    finally:
        db.close()
    approve_id(prd["id"])
    db = SessionLocal()
    try:
        row = prd_svc.get_prd(db, prd["id"])
        made = prd_svc.decompose(db, row, create=True)
    finally:
        db.close()

    def brief(out):
        rows = []
        for p in out["proposals"]:
            if p["section"] not in ("Test", "Signed-in state for every harness",
                                    "The web page", "One harness roster",
                                    "Terminal list"):
                continue
            rows.append({
                "section": p["section"],
                "oversized": p["oversized"],
                "reason": p["oversized_reason"],
                "refused": p["split_refused"],
                "size": p["size"],
                "tps": p["touchpoints"],
                "deps": [d["section"] for d in p["depends_on"]],
                "dep_why": [(d["section"], d["why"], d["matched"]) for d in p["depends_on"]],
                "subs": [{
                    "heading": s["heading"],
                    "title": s["title"],
                    "tps": s["touchpoints"],
                    "inherited": s.get("touchpoints_inherited"),
                    "inherited_paths": s.get("touchpoints_inherited_paths"),
                    "acceptance": s.get("acceptance"),
                } for s in p["sub_items"]],
            })
        return rows

    print("DRY")
    print(json.dumps(brief(dry), indent=2))
    print("CREATE created", len(made["created"]))
    print(json.dumps(brief(made), indent=2))
    from app.services import items as items_svc
    db = SessionLocal()
    try:
        for iid in made["created"]:
            it = db.get(items_svc.Item, iid)
            if it and "Test" in (it.title or ""):
                print("ITEM", it.key, it.title, it.touchpoints, it.prd_section)
    finally:
        db.close()

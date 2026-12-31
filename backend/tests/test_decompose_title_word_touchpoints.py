"""GRPH-3479: decompose proposed folders nobody would edit.

Each test is one small PRD body from the dry runs of GRPH-P165 and GRPH-P160.
"""
from __future__ import annotations

from app.db import SessionLocal
from app.services import prds as prd_svc
from tests.decompose_call import decompose
from tests.prd_approve import approve_id
from tests.test_decompose_example_symbols import _describe, _quiet_search
from tests.test_decompose_list_split import _CLAUSES, _LIST

_PROJECT = "agentledger"


def _file(path, summary=""):
    return {"path": path, "kind": "file", "summary": summary}


def _prd(client, auth, monkeypatch, title, body, nodes, edges=()):
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": title, "body": body}, headers=auth).json()
    _describe(prd["id"], list(nodes), list(edges))
    return prd["id"]


def _paths(prd_id, section, body):
    db = SessionLocal()
    try:
        return [e["path"] for e in prd_svc.propose_touchpoints(
            db, db.get(prd_svc.Prd, prd_id), section, body)]
    finally:
        db.close()


def _dry(client, auth, prd_id, **kw):
    out = decompose(client, auth, prd_id, **kw)
    return out, {p["section"]: p for p in out["proposals"]}


def test_a_word_in_the_prd_title_places_nothing(client, auth, monkeypatch):
    """Sabotage: let `program_home` read the title when the section says nothing."""
    text = "The reviewer reads the spec and records a result."
    body = f"## Review\n\n{text}\n\n## Acceptance\n\n- `security check` records a result.\n"
    prd_id = _prd(client, auth, monkeypatch, "Spec security checks", body,
                  [_file("backend/app/security/tokens.py")])
    assert _paths(prd_id, "Review", text) == []
    out, by = _dry(client, auth, prd_id)
    assert by["Review"]["touchpoints"] == []
    assert "Review" in out["no_touchpoints"]


def test_the_product_name_in_prose_places_no_file(client, auth, monkeypatch):
    """Sabotage: drop the `product` check in `_prose_subsystem_files`."""
    client_py = "fleet/src/gbfleet/client.py"
    text = "Graphban records the specs a project marks."
    prd_id = _prd(client, auth, monkeypatch, "Reviewed specs", f"## Which\n\n{text}\n",
                  [_file(client_py)],
                  [{"src": client_py, "dst": f"{client_py}::Graphban", "type": "owns"}])
    assert _paths(prd_id, "Which", text) == []


_STACK = [_file("web/src/features/stack/StackView.tsx"),
          _file("web/src/features/stack/StackMap.tsx"),
          _file("backend/app/services/stack.py")]


def test_a_backend_only_section_gets_no_web_path(client, auth, monkeypatch):
    """Sabotage: drop the `_backend_only` filter at the end of `propose_touchpoints`."""
    text = ("Repo: agentledger (backend)\n\nA page lists the checks. Change "
            "`web/src/features/stack/StackView.tsx` and `backend/app/services/stack.py`.")
    body = f"## Checks\n\n{text}\n\n## Acceptance\n\n- The page lists the checks.\n"
    prd_id = _prd(client, auth, monkeypatch, "Checks", body, _STACK)
    assert not [p for p in _paths(prd_id, "Checks", text) if p.startswith("web/")]
    _out, by = _dry(client, auth, prd_id)
    assert not [p for p in by["Checks"]["touchpoints"] if p.startswith("web/")]


def test_check_syntax_is_not_a_command_to_create(client, auth, monkeypatch):
    """Sabotage: create in `dirs[0]` again, web or not, filter word or not."""
    text = "A check is written `stack no react` or `stack only fastapi`."
    prd_id = _prd(client, auth, monkeypatch, "Checks", f"## Syntax\n\n{text}\n", _STACK)
    assert not [p for p in _paths(prd_id, "Syntax", text)
                if p.rsplit("/", 1)[-1].split(".")[0] in ("no", "only")]


def test_design_first_is_listed_as_ui_without_a_design(client, auth, monkeypatch):
    """Sabotage: drop `_says_design_first` from the `ui_items` and `ui_without_design` rules."""
    body = ("## Picker\n\nDesign first. A person picks the checks to run.\n\n"
            "## Acceptance\n\n- A person picks the checks to run.\n")
    prd_id = _prd(client, auth, monkeypatch, "Checks", body, _STACK)
    out, _by = _dry(client, auth, prd_id)
    assert "Picker" in [u["section"] for u in out["ui_items"]]
    assert "Picker" in out["ui_without_design"]


def test_the_word_design_alone_is_not_high_fidelity():
    """Sabotage: drop the `set(terms) == {"design"}` rule in `fidelity_reading`."""
    low = prd_svc.fidelity_reading("A second agent reads the spec.", heading="The design review")
    assert low == {"fidelity": "low", "terms": []}
    screen = prd_svc.fidelity_reading("The screen shows it.", heading="The design review")
    assert screen["fidelity"] == "high"


def test_the_offered_remainder_takes_its_own_touchpoints(client, auth, monkeypatch):
    """Sabotage: drop the remainder heading from `resolve_touchpoint_keys`."""
    body = (f"# Output\n\n## Commands\n\n{_LIST}\n\n## Acceptance\n\n### Commands\n"
            + "".join(f"- {c}\n" for c in _CLAUSES))
    prd_id = _prd(client, auth, monkeypatch, "Output", body, [])
    approve_id(prd_id)
    mine = ["cli/gban/shared.py"]
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd_id), touchpoints={
            "Commands": ["cli/gban/out.py"], "Commands — remainder": mine})
    finally:
        db.close()
    assert not out["touchpoints_ignored"]
    proposal = next(p for p in out["proposals"] if p["section"] == "Commands")
    rem = [s for s in proposal["sub_items"] if s.get("remainder")]
    assert rem[0]["touchpoints"] == mine

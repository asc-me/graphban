"""A PRD-limited key can report a stall that is about the machine, not a ticket (GRPH-3534).

The fleet client names `adapter` or `push` in `open_items[].item`. Those two words are let
through on that field only; any other value there is still held to the key's own tickets.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models import Alert
from app.security import authz
from app.services import keys, push, runs
from tests.test_api_key_prd_scope import (  # noqa: F401  (fixtures)
    _item, db, other_proj, proj,
)
from tests.test_prd_key_allowlist import (  # noqa: F401  (fixtures)
    two_drains,
)

ROUTE = ("POST", "/fleet/drain-notices")
WORDS = authz.PRD_KEY_FLEET_ROUTES[ROUTE].words["body:open_items[].item"]
FLEET_SRC = Path(__file__).resolve().parents[2] / "fleet" / "src" / "gbfleet"


def _post(client, d, **body):
    return client.post("/api/fleet/drain-notices", headers=d["limited_hdr"],
                       json={"prd": d["own"], "drain": "own", "outcome": "stalled", **body})


def _rows(*items):
    return [{"item": i, "reason": "r"} for i in items]


@pytest.mark.parametrize("word", ["adapter", "push"])
def test_a_machine_stall_raises_the_alert(client, two_drains, word):
    r = _post(client, two_drains, open_items=_rows(word))
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True
    unlimited = client.post(
        "/api/fleet/drain-notices", headers=two_drains["planner_hdr"],
        json={"prd": two_drains["other"], "drain": "other", "outcome": "stalled",
              "open_items": _rows(word)})
    assert unlimited.status_code == 200, unlimited.text
    assert r.json()["alerts"] == unlimited.json()["alerts"] > 0


def test_only_the_exact_words_pass(client, two_drains):
    d = two_drains
    outside = _item(client, d["planner_key"], "other PRD's work", ["b.py"], prd_id=d["other"])
    assert WORDS == {"adapter", "push"}
    for value in ("", "   ", "Adapter", " push", "adapter ", "pushed", "?", outside):
        r = _post(client, d, open_items=_rows("adapter", value))
        assert r.status_code == 403, (value, r.text)


def test_the_words_pass_in_open_items_only(client, two_drains):
    d = two_drains
    for word in sorted(WORDS):
        r = _post(client, d, open_items=_rows(word), held=[{"item": word, "detail": "busy"}])
        assert r.status_code == 403, (word, r.text)
    for key, route in authz.PRD_KEY_FLEET_ROUTES.items():
        assert key == ROUTE or not route.words, key
    assert set(authz.PRD_KEY_FLEET_ROUTES[ROUTE].words) == {"body:open_items[].item"}


# ---- the client's own source -------------------------------------------------------------------

def _fixed(node, loops) -> set[str]:
    """The literal strings an expression can evaluate to, following comprehension variables."""
    if isinstance(node, ast.Constant):
        return {node.value} if isinstance(node.value, str) else set()
    if isinstance(node, ast.BoolOp):
        return set().union(*(_fixed(v, loops) for v in node.values))
    if isinstance(node, ast.IfExp):
        return _fixed(node.body, loops) | _fixed(node.orelse, loops)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return set().union(set(), *(_fixed(v, loops) for v in node.elts))
    if isinstance(node, ast.Name) and node.id in loops:
        return _fixed(loops[node.id], {k: v for k, v in loops.items() if k != node.id})
    return set()


def _open_item_words(source: str) -> set[str]:
    """The fixed words put in an `item` of anything named or passed as `open_items`."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "open_items" for t in node.targets):
            value = node.value
        elif isinstance(node, ast.keyword) and node.arg == "open_items":
            value = node.value
        else:
            continue
        loops = {c.target.id: c.iter for c in ast.walk(value)
                 if isinstance(c, ast.comprehension) and isinstance(c.target, ast.Name)}
        for row in ast.walk(value):
            if not isinstance(row, ast.Dict):
                continue
            for k, v in zip(row.keys, row.values):
                if isinstance(k, ast.Constant) and k.value == "item":
                    found |= _fixed(v, loops)
    return found - {""}


def test_the_client_sends_no_fixed_word_the_server_does_not_hold():
    found = set().union(*(_open_item_words(p.read_text(encoding="utf-8"))
                          for p in FLEET_SRC.rglob("*.py")))
    assert WORDS <= found, f"the scan no longer sees the words: {found}"
    assert found - WORDS == set()


def test_the_scan_sees_a_new_word():
    src = 'open_items = [{"item": i, "reason": r} for i in sorted(x) or ["disk"]]'
    assert _open_item_words(src) == {"disk"}


@pytest.fixture
def planner(client, two_drains, monkeypatch):
    """Send the client's actual payload through the PRD-limited REST route."""
    monkeypatch.syspath_prepend(str(FLEET_SRC.parent))

    def post_drain_notice(**payload):
        r = _post(client, two_drains, **payload)
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["changed"] is True and result["alerts"] > 0, r.text
        return result

    return SimpleNamespace(post_drain_notice=post_drain_notice)


def test_no_ticket_worktree_failure_raises_a_stall(planner, two_drains, db):
    from gbfleet import until_notices

    notice = until_notices.notify_worktree_unavailable(
        planner, item="", path="/x", prd=two_drains["own"])
    assert notice["outcome"] == "stalled"
    alert = db.query(Alert).filter(Alert.cleared_at.is_(None)).one()
    assert alert.kind == "drain_stalled"
    assert "no worktree: /x" in alert.body


def test_no_ticket_model_hold_alerts_without_closing_the_run(planner, two_drains, db):
    from gbfleet import until_delegate

    prd = two_drains["own"]
    run = runs.open_for_seat(
        db, project_id=two_drains["proj"], wave="own", minted_by=two_drains["planner"],
        issued_by=None, prd_id=keys.resolve_prd(db, prd), line_id=None)
    db.commit()
    hooks = []
    hold = SimpleNamespace(display="some-model", adapter="claude", reset_at=None, reset_text="")
    until_delegate.notify_model_limited(
        planner, None, prd, hold, item="", on_notice=hooks.append)

    db.refresh(run)
    assert run.closed_at is None and run.outcome is None
    [notice] = hooks
    assert notice["outcome"] == "waiting"
    alert = db.query(Alert).filter(Alert.cleared_at.is_(None)).one()
    assert alert.kind == "drain_waiting"
    assert alert.title == f"{prd} waiting on a model limit"
    assert "some-model" in notice["reason"]
    assert notice["reason"] in alert.body
    payload = json.loads(push._payload(db, alert))
    assert payload["title"] == alert.title
    assert "stalled" not in payload["title"]

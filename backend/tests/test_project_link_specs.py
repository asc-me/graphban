"""A link carries a contract the providing project owns, and a rule that only narrows
what the link already allows (GRPH-2580, GRPH-P130).

B writes the contract. A reads it and, to change it, files an item on B. A new
version holds items that started against the old one, including an item A filed
into B, and closes nothing. A person-adopted link rule drops acts; it never adds
one the default reach did not already allow.
"""
from tests.test_project_link_reach import (
    _err, _file, _fix, _key, _ok, _register, world,
)

V1 = "Routes: GET /teal returns {ok: true}. A missing gate is 404."
V2 = "Routes: GET /teal returns {ok: true, gate: open}. A missing gate is 404."
V3 = "Routes: GET /teal returns {ok: true, gate: open, hue: teal}. A missing gate is 404."
ACTS = ["read", "file", "dependency", "edit", "withdraw", "note"]
# File and dependency dropped. Read, edit, withdraw and note stay.
NARROW = ["read", "edit", "withdraw", "note"]


def _side(client, auth, project_id):
    key, _key_id = _key(client, auth, project_id)
    return key, _register(client, key, "worker")


def _put(client, key, agent, other, body):
    """Store a version as the owner does once both have signed (`put_contract` only proposes)."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import ProjectLink
    from app.services import project_links as links_svc

    with SessionLocal() as db:
        link = db.scalars(select(ProjectLink).where(
            ProjectLink.from_project_id == other, ProjectLink.removed_at.is_(None))).first()
        return links_svc.store_contract(
            db, home_project_id=link.to_project_id, counterparty_project_id=other, body=body,
            agent_id=agent)


def _get(client, key, agent, other):
    return _ok(client, key, "get_contract", {
        "counterparty_project_id": other, "agent_id": agent,
    })


def _start(client, key, agent, title):
    made = _ok(client, key, "create_item", {
        "title": title, "kind": "feature", "agent_id": agent,
    })
    return _ok(client, key, "update_item", {
        "id": made["id"], "status": "in_progress", "agent_id": agent,
    })


def _details(client, key, agent, item_id):
    return _ok(client, key, "get_item_details", {"id": item_id, "agent_id": agent})


def _hold(item):
    hold = item.get("intent_hold")
    assert hold is not None, item
    assert hold["reason_type"] == "contract"
    assert hold["sections_changed"] == []
    assert hold["section_affected"] is False
    assert item["status"] != "done"
    return hold


def _cite(client, w):
    made = _ok(client, w.worker_key, "create_item", {
        "title": "Why the link should narrow", "kind": "feature", "agent_id": w.worker,
    })
    return made["id"]


def _propose(client, w, cite, *, slug, allow, kind="new_rule", rule_id=None):
    if kind == "new_rule":
        draft = {
            "slug": slug, "primitive": "link_reach", "title": "Narrow the link",
            "why": "filing across this link is the relay we are removing",
            "params": {"allow": allow, "to_project_id": w.target},
        }
    else:
        draft = {"rule_id": rule_id, "params": {"allow": allow, "to_project_id": w.target}}
    return _ok(client, w.worker_key, "propose_rule", {
        "kind": kind, "draft": draft, "citations": [{"kind": "item", "ref": cite}],
        "agent_id": w.worker,
    })


def _adopt(client, auth, project_id, proposal_id, reason):
    r = client.post(
        f"/api/projects/{project_id}/rules/proposals/adopt",
        headers=auth, json={"proposal_ids": [proposal_id], "reason": reason},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_both_ends_read_one_contract_and_a_filed_brief_says_what_it_found(client, auth):
    w = world(client, auth, source="Contract Source", target="Contract Target")
    b_key, b_agent = _side(client, auth, w.target)

    for key, agent, other in (
        (w.worker_key, w.worker, w.target),
        (b_key, b_agent, w.source),
    ):
        empty = _get(client, key, agent, other)
        assert empty["attached"] is False
        assert empty["body"] is None
        assert empty["version"] is None
        assert "no contract" in empty["reason"]
        assert empty["project_id"] == w.target
        assert empty["link_id"]

    code, text = _err(client, b_key, "put_contract", {
        "counterparty_project_id": w.source, "body": "   ", "agent_id": b_agent,
    })
    assert code == "validation", text
    assert "body is empty" in text

    # Filed before any contract exists. The brief looked: it says there is none.
    # A later first version is not a hold, because this item started against nothing.
    early = _file(client, w, **_fix("Filed before the contract", "backend/app/services/project_links.py"))
    early_brief = _details(client, w.worker_key, w.worker, early["id"])["brief"]
    assert early_brief["contract"]["attached"] is False
    assert "no contract" in early_brief["contract"]["reason"]
    assert "Contract: " in early_brief["text"]
    assert "no contract" in early_brief["text"]

    wrote = _put(client, b_key, b_agent, w.source, V1)
    assert wrote["edited"] is True
    assert wrote["filed"] is None
    assert "wrote contract version 1" in wrote["reason"]
    contract = wrote["contract"]
    assert contract["attached"] is True
    assert contract["version"] == 1
    assert contract["project_id"] == w.target
    assert V1 in contract["body"]

    seen_a = _get(client, w.worker_key, w.worker, w.target)
    seen_b = _get(client, b_key, b_agent, w.source)
    assert seen_a["id"] == seen_b["id"] == contract["id"]
    assert seen_a["content_hash"] == seen_b["content_hash"] == contract["content_hash"]
    assert seen_a["body"] == seen_b["body"]
    assert V1 in seen_a["body"]

    again = _put(client, b_key, b_agent, w.source, V1)
    assert again["edited"] is False
    assert again["filed"] is None
    assert again["reason"] == "the contract is unchanged"
    assert again["contract"]["version"] == 1
    assert _get(client, w.worker_key, w.worker, w.target)["version"] == 1

    reread = _details(client, w.worker_key, w.worker, early["id"])
    assert V1 in reread["brief"]["text"]
    assert reread["brief"]["contract"]["attached"] is True
    assert "intent_hold" not in reread

    ordinary = _ok(client, w.worker_key, "create_item", {
        "title": "Ordinary at home", "kind": "feature", "agent_id": w.worker,
    })
    home = _details(client, w.worker_key, w.worker, ordinary["id"])
    assert "contract" not in home["brief"]
    assert "Contract:" not in home["brief"]["text"]


def test_the_linking_side_files_a_change_and_does_not_write_the_contract(client, auth):
    w = world(client, auth, source="Propose Source", target="Propose Target")
    b_key, b_agent = _side(client, auth, w.target)
    _put(client, b_key, b_agent, w.source, V1)

    code, text = _err(client, w.worker_key, "put_contract", {
        "counterparty_project_id": w.target, "body": "   ", "agent_id": w.worker,
    })
    assert code == "validation", text
    assert "body is empty" in text
    assert _get(client, b_key, b_agent, w.source)["version"] == 1

    proposed = V1 + "\n\n- A also wants POST /teal."
    sent = _ok(client, w.worker_key, "put_contract", {
        "counterparty_project_id": w.target, "body": proposed, "agent_id": w.worker,
    })
    assert sent["edited"] is False
    assert sent["filed"] is None
    assert sent["sent"] is True
    assert sent["needs_signatures"] is True
    assert sent["negotiation"]["id"].startswith("neg_")
    assert sent["contract"]["version"] == 1
    assert "needs both owners' signatures" in sent["reason"]
    assert _get(client, b_key, b_agent, w.source)["version"] == 1
    assert "POST /teal" not in (_get(client, w.worker_key, w.worker, w.target)["body"] or "")

    same = _ok(client, w.worker_key, "put_contract", {
        "counterparty_project_id": w.target, "body": V1, "agent_id": w.worker,
    })
    assert same["edited"] is False
    assert same["filed"] is None
    assert same["negotiation"] is not None  # the one the proposal above opened
    assert _get(client, b_key, b_agent, w.source)["version"] == 1


def test_a_new_version_holds_work_started_against_the_old_one(client, auth):
    w = world(client, auth, source="Hold Source", target="Hold Target")
    b_key, b_agent = _side(client, auth, w.target)
    _put(client, b_key, b_agent, w.source, V1)

    home = _start(client, w.worker_key, w.worker, "Started on A against v1")
    filed = _file(client, w, **_fix("Filed into B against v1", "backend/app/security/authz.py"))
    theirs = _start(client, b_key, b_agent, "B's own item, not filed through the link")

    _put(client, b_key, b_agent, w.source, V2)

    held_home = _hold(_details(client, w.worker_key, w.worker, home["id"]))
    held_filed = _hold(_details(client, b_key, b_agent, filed["id"]))
    for hold in (held_home, held_filed):
        assert hold["started_against"] == "1"
        assert hold["baseline_version"] == "2"
        assert "moved from version 1 to 2" in hold["reason"]
        assert hold["contracts"][0]["from_project_id"] == w.source
        assert hold["contracts"][0]["to_project_id"] == w.target
    assert _details(client, w.worker_key, w.worker, home["id"])["status"] == "in_progress"
    assert _details(client, b_key, b_agent, filed["id"])["status"] != "done"

    # Stamped only after v2, so this version is the one it started against.
    later = _start(client, w.worker_key, w.worker, "Started on A against v2")
    assert "intent_hold" not in _details(client, w.worker_key, w.worker, later["id"])
    # B's own work does not stamp A's outbound link.
    assert "intent_hold" not in _details(client, b_key, b_agent, theirs["id"])

    acked = _ok(client, w.worker_key, "update_item", {
        "id": home["id"], "ack_section_drift": True, "agent_id": w.worker,
    })
    assert "intent_hold" not in acked
    assert acked["status"] == "in_progress"

    _put(client, b_key, b_agent, w.source, V3)
    again = _hold(_details(client, w.worker_key, w.worker, home["id"]))
    assert again["started_against"] == "1"
    assert again["baseline_version"] == "3"
    assert "moved from version 1 to 3" in again["reason"]
    still = _details(client, b_key, b_agent, filed["id"])
    assert still["status"] != "done"
    assert still["intent_hold"]["baseline_version"] == "3"


def test_an_adopted_link_rule_narrows_and_names_itself(client, auth):
    w = world(client, auth, source="Rule Source", target="Rule Target")
    cite = _cite(client, w)
    filed = _file(client, w, **_fix("Filed before the rule", "backend/app/services/items.py"))
    ours = _ok(client, w.worker_key, "create_item", {
        "title": "Waiting at home", "kind": "feature", "agent_id": w.worker,
    })

    proposal = _propose(client, w, cite, slug="nofile", allow=NARROW)
    assert proposal["rule_id"] == "custom.nofile"
    _adopt(client, auth, w.source, proposal["id"], "filing across this link is the relay")

    rules = client.get(f"/api/projects/{w.source}/rules/custom", headers=auth).json()
    rule = next(row for row in rules if row["rule_id"] == "custom.nofile")
    assert rule["state"] == "active"
    links = _ok(client, w.worker_key, "list_project_links", {"agent_id": w.worker})
    attached = [row for row in links["results"] if row["to_project_id"] == w.target]
    assert attached and "custom.nofile" in attached[0]["rule_spec_ids"]

    code, text = _err(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        **_fix("Filed after the rule", "backend/app/services/delegation.py"),
    })
    assert "custom.nofile" in text, text
    assert "does not allow file" in text

    code, text = _err(client, w.worker_key, "link_items", {
        "a": ours["id"], "b": filed["id"], "type": "dependency", "agent_id": w.worker,
    })
    assert "custom.nofile" in text, text
    assert "does not allow dependency" in text

    # Read, and a note, are still inside the allow list.
    read = _details(client, w.worker_key, w.worker, filed["id"])
    assert read["id"] == filed["id"]
    noted = _ok(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker,
        "evidence": [{"kind": "note", "detail": "still watching from the linking project"}],
    })
    assert any(row.get("detail") == "still watching from the linking project"
               for row in noted.get("evidence") or [])

    code, text = _err(client, w.worker_key, "propose_rule", {
        "kind": "new_rule", "agent_id": w.worker,
        "citations": [{"kind": "item", "ref": cite}],
        "draft": {
            "slug": "everything", "primitive": "link_reach", "title": "All of it",
            "why": "name every act and the link is unchanged",
            "params": {"allow": ACTS, "to_project_id": w.target},
        },
    })
    assert "narrows" in text, text

    code, text = _err(client, w.worker_key, "propose_rule", {
        "kind": "new_rule", "agent_id": w.worker,
        "citations": [{"kind": "item", "ref": cite}],
        "draft": {
            "slug": "deploy", "primitive": "link_reach", "title": "Deploy too",
            "why": "an act the link never allowed",
            "params": {"allow": ["read", "deploy"], "to_project_id": w.target},
        },
    })
    assert "cannot widen" in text, text

    code, text = _err(client, w.worker_key, "propose_rule", {
        "kind": "tighten", "agent_id": w.worker,
        "citations": [{"kind": "item", "ref": cite}],
        "draft": {
            "rule_id": "custom.nofile",
            "params": {"allow": NARROW + ["file"], "to_project_id": w.target},
        },
    })
    assert "loosen" in text, text

    for slug, allow, needle in (
        ("person-all", ACTS, "narrows"),
        ("person-deploy", ["read", "deploy"], "cannot widen"),
    ):
        r = client.post(f"/api/projects/{w.source}/rules/proposals", headers=auth, json={
            "kind": "new_rule", "primitive": "link_reach", "slug": slug,
            "title": "Person tries to widen", "why": "the default is already the ceiling",
            "params": {"allow": allow, "to_project_id": w.target},
            "citations": [{"kind": "item", "ref": cite}],
        })
        assert r.status_code == 422, r.text
        assert needle in r.text

    # `file` is outside NARROW. A proposal is that act, and the rule names itself.
    # Read stays, so A still sees the body. B still owns the write.
    b_key, b_agent = _side(client, auth, w.target)
    _put(client, b_key, b_agent, w.source, V1)
    sent = _ok(client, w.worker_key, "put_contract", {
        "counterparty_project_id": w.target, "body": V2, "agent_id": w.worker,
    })
    assert sent["filed"] is None and sent["sent"] is True
    seen = _get(client, w.worker_key, w.worker, w.target)
    assert seen["attached"] is True
    assert seen["version"] == 1
    assert V2 not in (seen["body"] or "")
    wrote = _put(client, b_key, b_agent, w.source, V2)
    assert wrote["edited"] is True
    assert wrote["filed"] is None


def test_an_empty_allow_list_is_a_narrowing_that_refuses_the_read(client, auth):
    w = world(client, auth, source="Silent Source", target="Silent Target")
    b_key, b_agent = _side(client, auth, w.target)
    _put(client, b_key, b_agent, w.source, V1)
    cite = _cite(client, w)
    filed = _file(client, w, **_fix("Filed before silence", "backend/app/services/prds.py"))
    proposal = _propose(client, w, cite, slug="silent", allow=[])
    _adopt(client, auth, w.source, proposal["id"], "this link allows nothing")
    rules = client.get(f"/api/projects/{w.source}/rules/custom", headers=auth).json()
    assert next(row for row in rules if row["rule_id"] == "custom.silent")["state"] == "active"

    code, text = _err(client, w.worker_key, "get_item_details", {
        "id": filed["id"], "agent_id": w.worker,
    })
    assert "custom.silent" in text, text
    assert "does not allow read" in text
    code, text = _err(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        **_fix("Filed into silence", "docs/mcp.md"),
    })
    assert "custom.silent" in text, text
    assert "does not allow file" in text

    # The linking side's read of the contract is the same narrowing. The owning
    # side still reads the body it wrote.
    code, text = _err(client, w.worker_key, "get_contract", {
        "counterparty_project_id": w.target, "agent_id": w.worker,
    })
    assert "custom.silent" in text, text
    assert "does not allow read" in text
    code, text = _err(client, w.worker_key, "put_contract", {
        "counterparty_project_id": w.target, "body": V1, "agent_id": w.worker,
    })
    assert "custom.silent" in text, text
    assert "does not allow read" in text
    owned = _get(client, b_key, b_agent, w.source)
    assert owned["attached"] is True
    assert owned["version"] == 1
    assert V1 in owned["body"]

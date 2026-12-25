"""GRPH-2639. `collision_clusters` filters by line, and a hold search is one light page.

`line_id` is advertised to fleet keys only and still applied for a key that was
never told. An unknown line is a validation error, not the whole project.

`search_items(hold=true)` returns status, line, the review claim and `blocked_by`
from one prioritization context, and does not build a brief.

`get_item_details` times the brief. `include_brief: false` skips it, including the
tier decider. The default still builds the brief.
"""
import json

from app.db import SessionLocal
from app.services import items as items_svc
from app.services import lines as lines_svc
from app.services import links as links_svc


def _key(client, auth, project_id, *, fleet=False):
    body = {"name": "cycle-reads", "project_id": project_id}
    if fleet:
        body["tool_tiers"] = ["fleet"]
    minted = client.post("/api/api-keys", json=body, headers=auth)
    assert minted.status_code == 201, minted.text
    return minted.json()["plaintext"]


def _project(client, auth, name):
    got = client.post("/api/projects", json={"name": name}, headers=auth)
    assert got.status_code == 201, got.text
    return got.json()["id"]


def _call(client, key, name, arguments):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": arguments}},
        headers={"X-API-Key": key},
    ).json()["result"]


def _ok(client, key, name, arguments):
    reply = _call(client, key, name, arguments)
    assert reply.get("isError") is not True, reply
    if reply.get("structuredContent") is not None:
        return reply["structuredContent"]
    return json.loads(reply["content"][0]["text"])


def _manifest(client, key):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers={"X-API-Key": key})
    return {t["name"]: t for t in r.json()["result"]["tools"]}


def _props(manifest):
    return set(manifest["collision_clusters"]["inputSchema"].get("properties", {}))


_ACCEPT = "Do it.\n\n## Acceptance\n- it works\n"


def test_line_id_is_filtered_before_the_partition(client, auth):
    """Two items share a file. Scoped to the line, the other one is not in the cluster.

    A line item with no acceptance clause is unready and never enters the pool
    (GRPH-1685), so the on-line row carries one. The off-line row does not, and
    the filter drops it before the partition, leaving a one-member cluster.
    """
    proj = _project(client, auth, "Line clusters")
    key = _key(client, auth, proj)
    with SessionLocal() as db:
        line = lines_svc.create_line(db, proj)
        on_line = items_svc.create_item(
            db, title="on the line", project_id=proj, status="next", kind="fix",
            description=_ACCEPT, line_id=line.id, touchpoints=["shared.py"])
        items_svc.create_item(
            db, title="not on the line", project_id=proj, status="next", kind="feature",
            touchpoints=["shared.py"])
        line_key, on_key = line.key, on_line.key

    got = _ok(client, key, "collision_clusters", {"line_id": line_key})
    members = [i for c in got["clusters"] for i in c["items"]]
    assert members == [on_key], got
    assert len(got["clusters"][0]["items"]) == 1


def test_an_unknown_line_does_not_return_the_project(client, auth):
    proj = _project(client, auth, "Unknown line clusters")
    key = _key(client, auth, proj)
    with SessionLocal() as db:
        items_svc.create_item(
            db, title="work", project_id=proj, status="next", touchpoints=["a.py"])
    reply = _call(client, key, "collision_clusters", {"line_id": "NO-SUCH"})
    assert reply.get("isError") is True, reply
    err = reply["structuredContent"]["error"]
    assert err["code"] == "validation"
    assert "unknown line" in err["message"]


def test_a_fleet_key_is_told_line_id_and_an_ordinary_key_is_not(client, auth):
    proj = _project(client, auth, "Line advert")
    fleet = _key(client, auth, proj, fleet=True)
    plain = _key(client, auth, proj)
    assert "line_id" in _props(_manifest(client, fleet))
    assert "line_id" not in _props(_manifest(client, plain))
    assert "line_id" not in _props(_manifest(client, plain)), "the widener mutated TOOLS"


def test_an_ordinary_key_can_still_send_line_id(client, auth):
    """Advertisement is not the boundary. A key that was not told the filter still
    has it applied, and does not receive the rest of the project."""
    proj = _project(client, auth, "Line still filters")
    key = _key(client, auth, proj)
    with SessionLocal() as db:
        line = lines_svc.create_line(db, proj)
        on_line = items_svc.create_item(
            db, title="on the line", project_id=proj, status="next", kind="fix",
            description=_ACCEPT, line_id=line.id, touchpoints=["a.py"])
        items_svc.create_item(
            db, title="other", project_id=proj, status="next", touchpoints=["b.py"])
        line_key, on_key = line.key, on_line.key
    assert "line_id" not in _props(_manifest(client, key))
    got = _ok(client, key, "collision_clusters", {"line_id": line_key})
    assert [i for c in got["clusters"] for i in c["items"]] == [on_key]


def test_hold_is_one_page_without_a_brief(client, auth, monkeypatch):
    from app.services import delegation
    from app.services import prioritization

    proj = _project(client, auth, "Hold page")
    key = _key(client, auth, proj)
    with SessionLocal() as db:
        line = lines_svc.create_line(db, proj)
        dep = items_svc.create_item(db, title="not done", project_id=proj, status="backlog")
        holder = items_svc.create_item(
            db, title="in review", project_id=proj, status="next", kind="fix",
            line_id=line.id)
        sibling = items_svc.create_item(
            db, title="sibling", project_id=proj, status="next", kind="fix", line_id=line.id)
        holder.status = "review"
        db.commit()
        links_svc.create_link(
            db, a=holder.id, b=dep.id, type_="dependency", project_id=proj)
        line_key = line.key
        holder_key, sibling_key, dep_key = holder.key, sibling.key, dep.key

    calls = {"n": 0}
    real = prioritization.context

    def counting(db, project_id, **kwargs):
        calls["n"] += 1
        return real(db, project_id, **kwargs)

    def boom(*_a, **_k):
        raise AssertionError("a hold search must not build a brief")

    monkeypatch.setattr(prioritization, "context", counting)
    monkeypatch.setattr(delegation, "brief", boom)

    page = _ok(client, key, "search_items", {
        "line_id": line_key, "hold": True,
        "statuses": ["next", "backlog", "in_progress", "review"],
        "limit": 100,
    })
    assert calls["n"] == 1
    assert page["fields"] == [
        "id", "status", "line_id", "review_claimed_by", "review_claim_lapse", "blocked_by",
        "version"]
    by_id = {row["id"]: row for row in page["results"]}
    assert set(by_id) == {holder_key, sibling_key}
    assert by_id[holder_key]["blocked_by"] == [dep_key]
    assert by_id[sibling_key]["blocked_by"] == []
    assert "brief" not in by_id[holder_key]
    assert by_id[holder_key]["status"] == "review"
    assert by_id[holder_key]["line_id"] == line_key


def test_brief_timing_skips_the_decider_only_when_asked(client, auth, monkeypatch):
    from app.services import delegation

    proj = _project(client, auth, "Brief timing")
    key = _key(client, auth, proj)
    with SessionLocal() as db:
        item = items_svc.create_item(
            db, title="timed", project_id=proj, status="next", touchpoints=["a.py"])
        item_key = item.key

    built = {"n": 0}
    real = delegation.brief

    def counting(db, item, **kw):
        built["n"] += 1
        return real(db, item, **kw)

    monkeypatch.setattr(delegation, "brief", counting)
    full = _ok(client, key, "get_item_details", {"id": item_key})
    assert built["n"] == 1
    assert "brief" in full
    timed = full["brief_ms"]
    assert timed["skipped"] is False
    assert set(timed) == {"total", "decider", "measured", "other", "skipped"}
    assert timed["total"] >= 0
    assert timed["decider"] >= 0 and timed["measured"] >= 0
    # The stub decider gate is closed on an empty project, so the decider phase is
    # the gate check, not an LLM call. Recorded so a later read can see the split.
    assert timed["decider"] <= timed["total"]
    assert timed["measured"] <= timed["total"]

    skipped = _ok(client, key, "get_item_details", {"id": item_key, "include_brief": False})
    assert built["n"] == 1
    assert "brief" not in skipped
    assert skipped["brief_ms"] == {
        "total": 0.0, "decider": 0.0, "measured": 0.0, "other": 0.0, "skipped": True}

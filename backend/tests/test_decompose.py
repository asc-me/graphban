"""decompose_prd answers inside the proxy's timeout, or says how to resume (GRPH-2377).

GRPH-P121 — 4 implementable sections, 14 pieces — took 125–290 s on the box: the MCP
client timed out and the proxy returned 504. Every `propose_touchpoints` (one per section
and one per piece) reloaded the whole code graph, and asked `_is_read_only_path` about
every node, which rescanned the section's text for verbs each time. Cost grew as nodes ×
(sections + pieces) × text length.
"""
import logging
import threading
import time

from app.db import SessionLocal
from app.services import code_graph
from app.services import decompose as decompose_svc
from app.services import prds as prd_svc
from tests.prd_approve import approve_id

#: Seconds the fixture decompose below must finish in. Measured on an M-series laptop
#: against SQLite with the stub embedder: 4-5 s here, 60+ s before GRPH-2377 at the
#: same graph size. Wide enough for a loaded CI runner, well under the 45 s inline wait.
BUDGET_SECONDS = 20.0

_SECTIONS = ["Import runs", "Rescan drift", "The skill", "Reports"]
_PIECES = [4, 4, 3, 3]  # 14 bold pieces over 4 implementable sections


def _body() -> str:
    """4 implementable sections, 14 bold pieces, each long enough to be oversized."""
    parts, acceptance = [], []
    for si, (section, count) in enumerate(zip(_SECTIONS, _PIECES)):
        lines = [f"## {section}",
                 f"The {section.lower()} section changes `backend/app/services/mod_0.py`."]
        for k in range(count):
            lines.append(
                f"- **Piece {si}{k}.** reads the store, writes "
                f"`backend/app/services/mod_{si}{k}.py`, and the router calls the "
                "service. " + "The run records what it found and reports it. " * 30)
            acceptance.append(f"### Piece {si}{k}\n- piece {si}{k} stores its record")
        parts.append("\n".join(lines))
    return ("# Wide\n\n## Problem\nDecompose is slow.\n\n" + "\n\n".join(parts)
            + "\n\n## Acceptance\n" + "\n".join(acceptance) + "\n")


def _seed_graph(project_id: str, files: int = 1500, symbols: int = 4) -> int:
    """A repository-sized code map: `files` files, `symbols` symbols on each."""
    nodes, edges = [], []
    for i in range(files):
        top = ("backend/app/services", "backend/app/routers", "web/src/features",
               "fleet/gbfleet", "backend/tests")[i % 5]
        ext = "tsx" if top.startswith("web") else "py"
        path = f"{top}/d{i % 37}/mod_{i}.{ext}"
        nodes.append({"path": path, "kind": "file", "summary": f"module {i}"})
        nodes.extend({"path": f"{path}::fn_{i}_{k}", "kind": "symbol", "summary": "fn"}
                     for k in range(symbols))
        if i:
            edges.append({"src": path, "dst": nodes[0]["path"], "type": "imports"})
    db = SessionLocal()
    try:
        code_graph.describe_code(db, project_id=project_id, nodes=nodes, edges=edges)
        db.commit()
    finally:
        db.close()
    return len(nodes)


def _prd(client, auth, body: str | None = None) -> dict:
    return client.post("/api/prds", json={"title": "Wide", "body": body or _body(),
                                          "project_id": "core"}, headers=auth).json()


def test_a_four_section_fourteen_piece_decompose_finishes_inside_its_budget(
        client, auth, monkeypatch, caplog):
    """THE CALL. The fixture decompose answers under `BUDGET_SECONDS`, and the graph is
    read once per decompose rather than once per section and piece."""
    prd = _prd(client, auth)
    assert _seed_graph("core") >= 7000
    edge_reads = []
    real_list_edges = code_graph.list_edges
    monkeypatch.setattr(code_graph, "list_edges",
                        lambda *a, **k: edge_reads.append(1) or real_list_edges(*a, **k))

    db = SessionLocal()
    try:
        row = prd_svc.get_prd(db, prd["id"])
        started = time.perf_counter()
        with caplog.at_level(logging.INFO, logger="graphban.prds"):
            out = prd_svc.decompose(db, row)
        elapsed = time.perf_counter() - started
    finally:
        db.close()

    assert {p["section"] for p in out["proposals"]} == set(_SECTIONS)
    assert sum(len(p["sub_items"]) for p in out["proposals"]) == 14
    assert elapsed < BUDGET_SECONDS, (
        f"decompose took {elapsed:.1f}s, budget {BUDGET_SECONDS}s; phases: {out['timings']}")
    # One graph read for 4 sections and 14 pieces: 18 reads was the bug.
    assert len(edge_reads) == 1


def test_the_log_line_names_each_phase(client, auth, caplog):
    """The next slow call names its phase: graph lookups, link inference, the split."""
    prd = _prd(client, auth)
    db = SessionLocal()
    try:
        with caplog.at_level(logging.INFO, logger="graphban.prds"):
            out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]))
    finally:
        db.close()
    lines = [r.getMessage() for r in caplog.records
             if r.name == "graphban.prds" and r.getMessage().startswith("decompose prd=")]
    assert len(lines) == 1
    line = lines[0]
    for phase in ("graph", "links", "split", "touchpoints", "search", "coverage"):
        assert f'"{phase}":' in line, line
    assert "sections=4 pieces=14" in line and "total_ms=" in line
    # The reply carries the same numbers.
    assert set(out["timings"]["phases"]) >= {"graph", "links", "split"}
    assert out["timings"]["total_ms"] > 0


def _slow_decompose(monkeypatch, gate: threading.Event, calls: list):
    real = prd_svc.decompose

    def slow(db, prd, create=False, **kwargs):
        calls.append(create)
        gate.wait(10)
        return real(db, prd, create=create, **kwargs)

    monkeypatch.setattr(prd_svc, "decompose", slow)
    monkeypatch.setattr(decompose_svc, "INLINE_SECONDS", 0.2)


def test_a_decompose_past_the_inline_wait_answers_pending_and_resumes(
        client, auth, monkeypatch):
    """Not done in time: `pending` with a job, not a 504. The GET reads it without waiting,
    and the same call sent again returns the result. A resent create files once."""
    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n\n## Transform\nnormalize\n")
    approve_id(prd["id"])
    gate, calls = threading.Event(), []
    _slow_decompose(monkeypatch, gate, calls)
    url = f"/api/prds/{prd['id']}/decompose?create=true"

    first = client.post(url, headers=auth)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["pending"] is True and body["status"] == "running"
    assert body["created"] == [] and body["create"] is True
    assert "same decompose_prd call again" in body["resume"]
    job = body["job"]

    polled = client.get(f"/api/prds/{prd['id']}/decompose/jobs/{job}", headers=auth).json()
    assert polled["pending"] is True and polled["job"] == job
    again = client.post(url, headers=auth).json()
    assert again["pending"] is True and again["job"] == job  # joined, not restarted

    gate.set()
    deadline = time.time() + 20
    while True:
        done = client.post(url, headers=auth).json()
        if not done.get("pending") or time.time() > deadline:
            break
    assert done.get("pending") is None, done
    assert done["job"] == job and len(done["created"]) == 2
    assert calls == [True]  # one create, however many resends
    items = client.get("/api/items?project_id=core", headers=auth).json()
    assert len([i for i in items if i.get("prd_id") == prd["id"]]) == 2

    # The GET still reads the finished result; a job id from another PRD is not found.
    read = client.get(f"/api/prds/{prd['id']}/decompose/jobs/{job}", headers=auth).json()
    assert len(read["created"]) == 2
    other = _prd(client, auth, "# O\n\n## One\nthing\n")
    assert client.get(f"/api/prds/{other['id']}/decompose/jobs/{job}",
                      headers=auth).status_code == 404


def test_mcp_decompose_past_the_inline_wait_answers_pending(client, auth, monkeypatch):
    """Through MCP the client gets an answer it can act on before its own timeout."""
    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n")
    gate, calls = threading.Event(), []
    _slow_decompose(monkeypatch, gate, calls)
    key = client.post("/api/api-keys", json={"name": "planner", "project_id": "core"},
                      headers=auth).json()["plaintext"]

    def call():
        r = client.post("/api/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "decompose_prd", "arguments": {"prd_id": prd["id"]}}},
            headers={"X-API-Key": key})
        return r.json()["result"]["structuredContent"]

    first = call()
    assert first["pending"] is True and first["job"]
    gate.set()
    deadline = time.time() + 20
    while True:
        done = call()
        if not done.get("pending") or time.time() > deadline:
            break
    assert done["job"] == first["job"]
    assert [p["section"] for p in done["proposals"]] == ["Ingest"]
    assert calls == [False]


def test_create_on_a_draft_is_refused_before_any_job(client, auth, monkeypatch):
    """The approval gate answers 409 at once, not from a job the caller has to poll."""
    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n")
    gate, calls = threading.Event(), []
    _slow_decompose(monkeypatch, gate, calls)
    r = client.post(f"/api/prds/{prd['id']}/decompose?create=true", headers=auth)
    assert r.status_code == 409
    assert calls == []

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
from app.providers import llm_meter
from app.services import code_graph
from app.services import decompose as decompose_svc
from app.services import items as items_svc
from app.services import prds as prd_svc
from tests.decompose_call import decompose
from tests.prd_approve import approve_id

#: The fixture decompose's budget is a call count, not a duration (GRPH-2587).
#:
#: GRPH-2403 replaced a 20 s wall-clock cap with 40 units of one `list_nodes` plus an
#: in-memory cosine. That unit is not one SQLite `search_code`: on CI run 49770604011
#: the same tree did 18 searches and one graph read, and took 31.4 s — 52 of those
#: units — because sqlite search ran at about twice the cosine unit. The search count
#: and the graph read were already the thing the budget means. A higher multiple of
#: the cosine unit is the same false red. Timing a `search_code` and budgeting a
#: multiple of it hides a sleep inside search, because the unit grows with the call.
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
    # The seed is input, not the call under test: its 7,500 embeds still run (search reads
    # their vectors), but without one `llm_call_spans` row and commit each, which was most
    # of the seed's time and nothing here reads (GRPH-2968).
    db = SessionLocal()
    try:
        with llm_meter.spans_unpersisted():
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
    """THE CALL. The fixture decompose searches once per section and once per piece,
    and reads the graph once per decompose rather than once per section and piece.

    Runner speed is not part of the budget. A sqlite search that is slower than an
    in-memory cosine, past what 40 cosine-units would allow, leaves these counts
    where they are and this test stays green (GRPH-2587)."""
    prd = _prd(client, auth)
    assert _seed_graph("core") >= 7000
    edge_reads, searches = [], []
    real_list_edges = code_graph.list_edges
    monkeypatch.setattr(code_graph, "list_edges",
                        lambda *a, **k: edge_reads.append(1) or real_list_edges(*a, **k))
    real_search = code_graph.search_code
    monkeypatch.setattr(code_graph, "search_code",
                        lambda *a, **k: searches.append(1) or real_search(*a, **k))

    db = SessionLocal()
    try:
        row = prd_svc.get_prd(db, prd["id"])
        db.expire_all()
        with caplog.at_level(logging.INFO, logger="graphban.prds"):
            out = prd_svc.decompose(db, row)
    finally:
        db.close()

    assert {p["section"] for p in out["proposals"]} == set(_SECTIONS)
    assert sum(len(p["sub_items"]) for p in out["proposals"]) == 14
    # One search per section and per piece. This fixture sits on that ceiling, so one
    # extra search per section crosses it. A cosine-unit duration does not.
    allowed = len(_SECTIONS) + sum(_PIECES)
    assert len(searches) == allowed, (
        f"{len(searches)} code searches for {len(_SECTIONS)} sections and "
        f"{sum(_PIECES)} pieces; budget is {allowed}")
    # One graph read for 4 sections and 14 pieces: 18 reads was the bug.
    assert len(edge_reads) == 1, (
        f"{len(edge_reads)} graph reads; budget is 1")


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
    # `assemble` and `ui_scan` are the work after a section's split and after the loop:
    # their own phases, not time booked to `design`.
    for phase in ("graph", "links", "split", "touchpoints", "search", "coverage",
                  "design", "assemble", "ui_scan"):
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
    # The gate, not this wait, is what keeps a job pending: every POST before `gate.set()`
    # answers pending whatever the wait is, so a shorter one only stops each of them
    # sitting out 0.2 s (GRPH-2968).
    monkeypatch.setattr(decompose_svc, "INLINE_SECONDS", 0.05)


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


def test_a_result_read_through_the_job_route_is_not_handed_to_the_next_call(
        client, auth, monkeypatch):
    """GRPH-3172: a dry run read by the GET is collected. After a `create=true` files the
    sections, the same dry run again is a new decompose, not the proposals from before."""
    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n\n## Transform\nnormalize\n")
    approve_id(prd["id"])
    gate, calls = threading.Event(), []
    _slow_decompose(monkeypatch, gate, calls)
    url = f"/api/prds/{prd['id']}/decompose"

    first = client.post(url, headers=auth).json()
    assert first["pending"] is True
    job = first["job"]
    gate.set()
    read = _until(lambda: (lambda r: r if not r.get("pending") else None)(
        client.get(f"{url}/jobs/{job}", headers=auth).json()))
    assert read["job"] == job and len(read["proposals"]) == 2, read
    assert _job_row(job).live_key is None

    # A finished job nobody read still answers one resend, and says it is stored.
    gate.clear()
    unread = client.post(url, headers=auth).json()
    assert unread["pending"] is True and unread["job"] != job
    gate.set()
    _await_job(unread["job"], "the unread dry run")
    resent = client.post(url, headers=auth).json()
    assert resent["job"] == unread["job"] and resent["computed_seconds_ago"] >= 0, resent

    filed = _until(lambda: (lambda r: r if not r.get("pending") else None)(
        client.post(url + "?create=true", headers=auth).json()))
    assert len(filed["created"]) == 2, filed

    # The first reply is the one that shows a new decompose: a new job, and no stored
    # result. A later resend may find that job finished, and is then rightly told
    # `computed_seconds_ago`, so the polled reply is not asked about it.
    again = client.post(url, headers=auth).json()
    assert again["job"] not in {job, unread["job"], filed["job"]}, again
    assert "computed_seconds_ago" not in again, again
    new_job = again["job"]
    if again.get("pending"):
        again = _until(lambda: (lambda r: r if not r.get("pending") else None)(
            client.post(url, headers=auth).json()))
    assert again["job"] == new_job and again["proposals"] == [], again  # both covered now
    assert calls == [False, False, True, False]
    # The collected job is still readable by its id.
    assert client.get(f"{url}/jobs/{job}", headers=auth).json()["job"] == job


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


# -- another worker ---------------------------------------------------------------------
#
# On Postgres the API runs several worker PROCESSES, each with its own memory, and a resend
# or a poll lands on whichever is free. `_LOCAL.clear()` below is what any worker but the
# one running the job sees: the job's row and nothing else.

def _job_row(job_id: str):
    from app.models import DecomposeJob

    db = SessionLocal()
    try:
        return db.get(DecomposeJob, job_id)
    finally:
        db.close()


def _set_heartbeat(job_id: str, when) -> None:
    from app.models import DecomposeJob

    db = SessionLocal()
    try:
        db.get(DecomposeJob, job_id).heartbeat_at = when
        db.commit()
    finally:
        db.close()


def _until(read, timeout: float = 20.0):
    """`read()` once it is truthy. The wait is real: a thread has to finish."""
    deadline = time.time() + timeout
    while True:
        got = read()
        if got or time.time() > deadline:
            return got
        time.sleep(0.05)


def _await_job(job_id: str, what: str, status: str = "done"):
    """The job row once it reads `status`.

    A fresh heartbeat means the writer is still inside a locked outcome update
    (GRPH-2789), so the wait is that write, not a wall clock that expires while
    the file is locked. A stale `running` row is the timeout, and it names the
    job status. It does not hand back false for the caller to subscript.
    """
    from datetime import datetime, timezone

    locked_since = None
    while True:
        try:
            row = _job_row(job_id)
        except Exception as exc:
            # The outcome writer holds the SQLite file: that is the write being waited
            # on, not an answer (GRPH-2949). Read again; a lock held past STALE_SECONDS
            # is not a shard hiccup and is raised.
            if not decompose_svc._sqlite_locked(exc):
                raise
            locked_since = locked_since or time.monotonic()
            if time.monotonic() - locked_since > decompose_svc.STALE_SECONDS:
                raise
            time.sleep(0.05)
            continue
        locked_since = None
        if row is None:
            raise AssertionError(f"{what} job {job_id} is gone; wanted {status}")
        got = row.status
        beat = row.heartbeat_at
        if got == status:
            return row
        if got != "running":
            raise AssertionError(f"{what} job {job_id} is {got}; wanted {status}")
        if beat is None:
            raise AssertionError(
                f"{what} timed out: job {job_id} is running with no heartbeat; wanted {status}")
        if beat.tzinfo is None:
            beat = beat.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - beat).total_seconds()
        if age > decompose_svc.STALE_SECONDS:
            raise AssertionError(
                f"{what} timed out: job {job_id} still {got}, heartbeat {age:.0f}s old; "
                f"wanted {status}")
        time.sleep(0.05)


def test_a_resend_and_a_poll_on_another_worker_find_the_job(client, auth, monkeypatch):
    """THE CALL, as the box makes it. A resent `create=true` that reaches a worker which
    does not run the job joins it and files nothing more, and the GET answers from every
    worker — not 404 from all but one."""
    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n\n## Transform\nnormalize\n")
    approve_id(prd["id"])
    gate, calls = threading.Event(), []
    _slow_decompose(monkeypatch, gate, calls)
    url = f"/api/prds/{prd['id']}/decompose?create=true"
    job_url = f"/api/prds/{prd['id']}/decompose/jobs/"

    job = client.post(url, headers=auth).json()["job"]

    decompose_svc._LOCAL.clear()
    again = client.post(url, headers=auth).json()
    assert again["pending"] is True and again["job"] == job
    decompose_svc._LOCAL.clear()
    polled = client.get(job_url + job, headers=auth)
    assert polled.status_code == 200, polled.text
    assert polled.json()["pending"] is True and polled.json()["status"] == "running"
    # Same wait as GRPH-2568: the worker may not have entered before the POST
    # returned. The resend must not have started a second create.
    assert _until(lambda: calls == [True])

    gate.set()
    decompose_svc._LOCAL.clear()
    read = _until(lambda: (r := client.get(job_url + job, headers=auth).json())
                  and not r.get("pending") and r)
    assert len(read["created"]) == 2 and read["job"] == job
    # Read through the GET is collected (GRPH-3172): the next identical call is a new
    # decompose, and that create finds both sections filed and files nothing more.
    assert _job_row(job).live_key is None
    # Only the first reply is asked about `computed_seconds_ago`: a later resend may find
    # the new job finished, and is then rightly told the result is stored.
    done = client.post(url, headers=auth).json()
    assert done["job"] != job and "computed_seconds_ago" not in done, done
    new_job = done["job"]
    if done.get("pending"):
        done = _until(lambda: (r := client.post(url, headers=auth).json())
                      and not r.get("pending") and r)
    assert done["job"] == new_job and done["created"] == [], done
    assert calls == [True, True]
    items = client.get("/api/items?project_id=core", headers=auth).json()
    assert len([i for i in items if i.get("prd_id") == prd["id"]]) == 2


def test_a_job_whose_worker_died_reads_lost_and_a_resend_claims_the_call(
        client, auth, monkeypatch):
    """A `running` row with no heartbeat is a process that died. It must not read as still
    running: the GET says `lost`, and the same call again starts a new decompose."""
    from datetime import datetime, timedelta, timezone

    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n")
    gate, calls = threading.Event(), []
    _slow_decompose(monkeypatch, gate, calls)
    url = f"/api/prds/{prd['id']}/decompose"

    job = client.post(url, headers=auth).json()["job"]
    decompose_svc._LOCAL.clear()
    _set_heartbeat(job, datetime.now(timezone.utc)
                   - timedelta(seconds=decompose_svc.STALE_SECONDS * 2))

    lost = client.get(f"{url}/jobs/{job}", headers=auth).json()
    assert lost["status"] == "lost" and lost["pending"] is False
    assert "Send the same decompose_prd call again" in lost["resume"]

    second = client.post(url, headers=auth).json()
    assert second["pending"] is True and second["job"] != job
    # `calls.append` runs on the worker, inside the patched decompose. The POST
    # returns when INLINE_SECONDS elapses, which on a loaded shard is before
    # that thread has entered (GRPH-2568). Wait for the entry; it is the work.
    assert _until(lambda: len(calls) >= 2)
    assert calls == [False, False]
    assert _job_row(job).status == "lost" and _job_row(job).live_key is None

    gate.set()
    done = _until(lambda: (r := client.post(url, headers=auth).json())
                  and not r.get("pending") and r)
    assert done["job"] == second["job"]
    assert [p["section"] for p in done["proposals"]] == ["Ingest"]
    # The thread that was retired finished too; its result is not the job's.
    assert _until(lambda: not any(t.name == f"decompose-{job}" for t in threading.enumerate()))
    assert _job_row(job).status == "lost" and _job_row(job).result is None


def test_the_running_worker_keeps_its_job_alive_for_the_others(client, auth, monkeypatch):
    """The heartbeat is what tells a slow job from a dead one. A stale heartbeat on a job
    whose worker is alive is rewritten, and the resend on another worker still joins it."""
    from datetime import datetime, timedelta, timezone

    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n")
    gate, calls = threading.Event(), []
    monkeypatch.setattr(decompose_svc, "BEAT_SECONDS", 0.05)
    _slow_decompose(monkeypatch, gate, calls)
    url = f"/api/prds/{prd['id']}/decompose"

    job = client.post(url, headers=auth).json()["job"]
    stale = datetime.now(timezone.utc) - timedelta(seconds=decompose_svc.STALE_SECONDS * 2)
    _set_heartbeat(job, stale)
    assert _until(lambda: _job_row(job).heartbeat_at.replace(tzinfo=timezone.utc)
                  > stale + timedelta(seconds=decompose_svc.STALE_SECONDS))

    decompose_svc._LOCAL.clear()
    again = client.post(url, headers=auth).json()
    assert again["pending"] is True and again["job"] == job
    # Same GRPH-2568 wait: the first worker may not have entered before the
    # POST returned. The resend joined that job, so it must not append again.
    assert _until(lambda: calls == [False])
    gate.set()
    assert _until(lambda: _job_row(job).status == "done")


def test_a_failure_on_another_worker_is_reported_not_swallowed(client, auth, monkeypatch):
    """The exception object cannot cross a process. Its type and text can: the resend
    raises a refusal of the same kind, and the GET says `failed` with them."""
    import pytest

    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n")
    gate = threading.Event()

    def broken(db, prd, create=False, **kwargs):
        gate.wait(10)
        raise ValueError("splits names a heading the section does not have")

    monkeypatch.setattr(prd_svc, "decompose", broken)
    monkeypatch.setattr(decompose_svc, "INLINE_SECONDS", 0.05)
    url = f"/api/prds/{prd['id']}/decompose"

    job = client.post(url, headers=auth).json()["job"]
    decompose_svc._LOCAL.clear()
    gate.set()
    assert _until(lambda: _job_row(job).status == "failed")

    # The resend goes first: a failed job read by the GET is collected (GRPH-3172), and
    # the resend would then be a new decompose, not the recorded error this test is about.
    db = SessionLocal()
    try:
        with pytest.raises(ValueError, match="splits names a heading"):
            decompose_svc.run(db, prd_svc.get_prd(db, prd["id"]),
                              create=False, include_prose=False)
    finally:
        db.close()
    assert _job_row(job).live_key is None

    read = client.get(f"{url}/jobs/{job}", headers=auth).json()
    assert read["status"] == "failed" and read["pending"] is False
    assert read["error"] == "ValueError: splits names a heading the section does not have"


def test_a_failure_read_through_the_job_route_is_not_raised_at_the_next_call(
        client, auth, monkeypatch):
    """GRPH-3172: a failed job read by the GET is collected, as a finished one is. The same
    call sent again starts a new decompose; it is not answered with the error already read."""
    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n")
    gate = threading.Event()

    def broken(db, prd, create=False, **kwargs):
        gate.wait(10)
        raise ValueError("splits names a heading the section does not have")

    monkeypatch.setattr(prd_svc, "decompose", broken)
    monkeypatch.setattr(decompose_svc, "INLINE_SECONDS", 0.05)
    url = f"/api/prds/{prd['id']}/decompose"

    job = client.post(url, headers=auth).json()["job"]
    gate.set()
    assert _until(lambda: _job_row(job).status == "failed")
    assert _job_row(job).live_key is not None  # failed, and nobody has read it
    read = client.get(f"{url}/jobs/{job}", headers=auth).json()
    assert read["status"] == "failed" and read["job"] == job
    assert _job_row(job).live_key is None

    # The gate is shut, so a new decompose is pending. Joining the failed job would
    # answer with its error instead.
    gate.clear()
    again = client.post(url, headers=auth)
    assert again.status_code == 200, again.text
    assert again.json()["pending"] is True and again.json()["job"] != job
    gate.set()
    assert _until(lambda: _job_row(again.json()["job"]).status == "failed")
    # The job already read stays readable by its id.
    assert client.get(f"{url}/jobs/{job}", headers=auth).json()["status"] == "failed"


def test_a_create_sent_while_a_dry_run_is_pending_is_its_own_job(client, auth, monkeypatch):
    """The job key holds the call's arguments (GRPH-2379). A `create=true` sent while a dry
    run of the same PRD is pending must not join the dry run's job — it would be handed the
    dry run's proposals with nothing filed — and the dry run must not join a create."""
    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n\n## Transform\nnormalize\n")
    approve_id(prd["id"])
    gate, calls = threading.Event(), []
    _slow_decompose(monkeypatch, gate, calls)
    dry_url = f"/api/prds/{prd['id']}/decompose"
    create_url = f"{dry_url}?create=true"

    dry = client.post(dry_url, headers=auth).json()
    assert dry["pending"] is True and dry["create"] is False
    created = client.post(create_url, headers=auth).json()
    assert created["pending"] is True and created["create"] is True
    assert created["job"] != dry["job"]
    # The rows, which each POST commits before it returns, so there is nothing to wait
    # for. Not `calls`: each job enters `decompose` on its own thread, and nothing makes
    # the dry run's enter first. With the create's in first, a wait for
    # `[False, True]` never came true (GRPH-2949).
    for reply, creates in ((dry, False), (created, True)):
        row = _job_row(reply["job"])
        assert row.creates is creates and row.live_key is not None

    # Either outcome write can lock SQLite against a read of either row
    # (GRPH-2962). Capture both events before opening the gate. A worker
    # leaves _LOCAL only after its outcome write has finished.
    jobs = ((dry["job"], 0), (created["job"], 2))
    with decompose_svc._LOCK:
        workers = [(job, decompose_svc._LOCAL.get(job)) for job, _ in jobs]
    gate.set()
    deadline = time.monotonic() + decompose_svc.STALE_SECONDS
    for job, worker in workers:
        # Both workers are parked on the closed gate, so both are still local.
        assert worker is not None, f"job {job} left this process before the gate opened"
        assert worker.done.wait(deadline - time.monotonic()), f"job {job} did not finish"

    # A worker also signals completion on failure. Check both durable results
    # before a resend can consume either job.
    for job, expected in jobs:
        row = _job_row(job)
        assert row.status == "done", (job, row.status, row.error)
        assert len(row.result["created"]) == expected
    done = client.post(create_url, headers=auth).json()
    assert done.get("pending") is not True, done
    assert done["job"] == created["job"] and len(done["created"]) == 2
    dry_done = client.post(dry_url, headers=auth).json()
    assert dry_done.get("pending") is not True, dry_done
    assert dry_done["job"] == dry["job"] and not dry_done.get("created")
    # One run each, in whichever order the two threads got there.
    assert sorted(calls) == [False, True]
    items = client.get("/api/items?project_id=core", headers=auth).json()
    assert len([i for i in items if i.get("prd_id") == prd["id"]]) == 2


def test_a_locked_done_update_still_reaches_done(client, auth, monkeypatch):
    """The outcome write that hits SQLite `database is locked` is retried, and the
    row reaches done. Swallowing that error leaves the job `running`."""
    from sqlalchemy.exc import OperationalError

    prd = _prd(client, auth, "# S\n\n## Ingest\nread the feed\n")
    gate, calls = threading.Event(), []
    _slow_decompose(monkeypatch, gate, calls)
    real = decompose_svc._write_outcome
    fired = {"n": 0}

    def locked_once(job_id, values):
        fired["n"] += 1
        if fired["n"] == 1 and values.get("status") == "done":
            raise OperationalError(
                "UPDATE decompose_jobs", {}, Exception("database is locked"))
        return real(job_id, values)

    monkeypatch.setattr(decompose_svc, "_write_outcome", locked_once)
    url = f"/api/prds/{prd['id']}/decompose"
    body = client.post(url, headers=auth).json()
    assert body["pending"] is True
    job = body["job"]
    gate.set()
    _await_job(job, "dry run")
    assert fired["n"] >= 2
    done = client.post(url, headers=auth).json()
    assert done.get("pending") is not True, done
    assert done["job"] == job and not done.get("created")


# ── GRPH-2894: a heading that is also an ordinary word ──────────────────────────────────
#
# GBC-P32 has a section headed `Consent`. "The sync contract" says consent as a common noun
# and was made to wait on it, and "The marketplace" and "Consent" each said the other's
# words, which made a cycle the decomposer then had to cut.

_CONSENT_PRD = """\
# Connectors

## The sync contract
A sync carries no consent of its own. {sync}

## The marketplace
A listing shows which consent a connector asks for.

## Consent
Consent is asked once per connector. A person opens the marketplace and grants it.

## Acceptance
### The sync contract
- a sync without consent is refused
### The marketplace
- a listing is shown
### Consent
- a grant is stored
"""


def _consent_dry(client, auth, monkeypatch, sync=""):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={
        "title": "Connectors", "body": _CONSENT_PRD.format(sync=sync)}, headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    return dry, {p["section"]: p["depends_on"] for p in dry["proposals"]}


def test_a_heading_word_in_prose_is_not_a_dependency(client, auth, monkeypatch):
    """Sabotage: pass ``prose=True`` to ``_heading_hits`` in ``propose_section_links``."""
    dry, deps = _consent_dry(client, auth, monkeypatch)
    assert deps == {"The sync contract": [], "The marketplace": [], "Consent": []}
    assert dry["link_cycles"] == [] and dry["links_skipped"] == []


def test_a_cited_heading_is_a_dependency_and_says_how_it_was_cited(client, auth, monkeypatch):
    for sync, kind in (
        ('It follows "Consent".', "quoted"),
        ("It follows `Consent`.", "backticked"),
        ("It follows [Consent](#consent).", "linked"),
        ("It follows [what a person granted](#consent).", "linked"),
        ("It reads the grant from the consent section.", "section"),
        ("The grant is stored first (see Consent).", "see_or_in"),
        ("It uses the grant stored in Consent.", "see_or_in"),
        ("It runs after Consent has stored the grant.", "capitalised"),
    ):
        _dry, deps = _consent_dry(client, auth, monkeypatch, sync)
        got = [(d["section"], d["reference"]) for d in deps["The sync contract"]]
        assert got == [("Consent", kind)], (sync, deps)


def _heading_edges(heading: str, text: str) -> list[str]:
    edges, _ = prd_svc.propose_section_links(
        [heading, "Use"], {heading: "Built here.", "Use": text}, {heading, "Use"})
    return [e["reference"] for e in edges]


def test_lowercase_or_sentence_opening_words_are_not_a_heading():
    for heading, text in (
        ("Consent", "It is described in consent forms; see consent law."),
        ("Consent", "It stops. Consent is not asked again."),
        ("Consent", "- Consent is not asked again."),
        ("The sync contract", "It obeys the sync contract."),
        ("Drain record", "It writes the drain record."),
        ("Drain record", "Drain record writes are batched."),
    ):
        assert _heading_edges(heading, text) == [], (heading, text)
    for heading, text, kind in (
        ("The sync contract", "It obeys the sync contract section.", "section"),
        ("The sync contract", 'It obeys the "sync contract".', "quoted"),
        ("7. Drain record", "Depends on 7. Drain record.", "capitalised"),
        ("Consent", "Depends on: Consent", "capitalised"),
    ):
        assert _heading_edges(heading, text) == [kind], (heading, text)


def test_a_longer_heading_covers_a_shorter_one_however_it_is_written():
    order = ["Auth", "Auth Tokens", "Use"]
    bodies = {"Auth": "Who may enter.", "Auth Tokens": "Issue them.",
              "Use": "The caller is described in Auth tokens."}
    edges, _ = prd_svc.propose_section_links(order, bodies, set(order))
    assert edges == []


def test_every_proposed_and_filed_link_carries_its_reference(client, auth, monkeypatch):
    """A caller-added link, a record link and the filed rows all say what matched."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    monkeypatch.setattr(prd_svc, "_RESOLUTION_BY_PRD", {})
    body = _CONSENT_PRD.format(sync="An import run is a record.").replace(
        "A listing shows", "A listing reads the import run. It shows")
    prd = client.post("/api/prds", json={"title": "Refs", "body": body}, headers=auth).json()
    approve_id(prd["id"])
    db = SessionLocal()
    try:
        out = prd_svc.decompose(
            db, prd_svc.get_prd(db, prd["id"]), create=True,
            add_links=[{"section": "Consent", "depends_on": "The sync contract"}])
    finally:
        db.close()
    want = {("The marketplace", "The sync contract", "record"),
            ("Consent", "The sync contract", "caller")}
    assert {(r["section"], r["depends_on"], r["reference"]) for r in out["links"]} == want
    assert {(p["section"], d["section"], d["reference"])
            for p in out["proposals"] for d in p["depends_on"]} == want


def test_a_piece_with_a_path_nothing_explains_is_filed_blocked(client, auth, monkeypatch):
    """GRPH-2886. A touchpoint with no evidence blocks its piece, naming the path.

    The other pieces, whose paths are all explained, are not blocked for it. Sabotage:
    drop the ``_unevidenced_blocker`` call from ``decompose`` and the piece is filed to
    backlog with a file nobody can account for.

    The create resolves its own touchpoints. An earlier test in this file dry-runs the
    same body under the same PRD id, and create replays a dry run of the same text
    (GRPH-2767), which would file that run's pieces and never ask the patched function.
    """
    monkeypatch.setattr(prd_svc, "_RESOLUTION_BY_PRD", {})
    stray = "backend/app/services/stray.py"
    real = prd_svc._piece_named_layers

    def layers(db, prd, heading, body, clauses, evidence):
        rows = real(db, prd, heading, body, clauses, evidence)
        if heading.startswith("Piece 00"):
            rows.append({"path": stray, "evidence": "", "create": False})
        return rows

    monkeypatch.setattr(prd_svc, "_piece_named_layers", layers)
    prd = _prd(client, auth)
    approve_id(prd["id"])
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True)
        subs = {s["heading"]: s for p in out["proposals"] for s in p["sub_items"]}
        bad = next(s for h, s in subs.items() if h.startswith("Piece 00"))
        assert stray in bad["touchpoints"]
        assert stray not in [e["path"] for e in bad["touchpoint_evidence"]]
        filed = {i.title: i for i in (db.get(prd_svc.Item, x) for x in out["created"])}
        item = filed[bad["title"]]
        assert item.status == "blocked"
        assert "no evidence" in item.blocker and stray in item.blocker, item.blocker
        good = [filed[s["title"]] for s in subs.values() if s is not bad]
        assert len(good) == 13
        assert not [i.title for i in good if "no evidence" in (i.blocker or "")]
        assert any(i.status == "backlog" for i in good)
    finally:
        db.close()


def test_the_bridge_files_follow_the_words_the_piece_uses(client, auth):
    """GRPH-2886. A key, another product's API and a route path are not the machines API."""
    prd = _prd(client, auth)
    paths = ["backend/app/services/machines.py", "backend/app/services/harness.py",
             "backend/alembic/versions/0191_machines.py"]
    db = SessionLocal()
    try:
        code_graph.describe_code(db, project_id="core", nodes=[
            {"path": p, "kind": "file", "summary": "machine and harness store"}
            for p in paths])
        db.commit()
        row = prd_svc.get_prd(db, prd["id"])

        def placed(text):
            return [e["path"] for e in
                    prd_svc._piece_named_layers(db, row, "part 1", text, [], [])]

        for text in ("A user API key is refused at install.",
                     "The machine API key is rotated.",
                     "Drains on a machine call the Origin API for checks.",
                     "Unlink leaves the rows, as `DELETE /api/linear/link` does.",
                     "The API returns the row."):
            assert placed(text) == [], text
        assert placed("The machines API returns the state.") == [paths[0]]
        assert sorted(placed("It runs on that machine through the harness bridge.")) == \
            sorted(paths[:2])
    finally:
        db.close()


# GRPH-2893. A project whose service lives under `server/src/`, with no `backend/`
# and no `web/` tree. The literal fallbacks gave its API pieces `backend/app/` and its
# page sections `web/src/features/`, directories that exist only in this repository.
_SERVER_NODES = [
    {"path": "server/src/routes/machines.ts", "kind": "file",
     "summary": "Machine report routes."},
    {"path": "server/src/services/reports.ts", "kind": "file",
     "summary": "Reports stored and returned."},
    {"path": "server/src/db/schema.ts", "kind": "file", "summary": "Tables."},
    {"path": "cli/src/gban/machine.py", "kind": "file",
     "summary": "Machine report. Detects harnesses."},
    {"path": "cli/src/gban/harness.py", "kind": "file",
     "summary": "gban harness serve, test, list"},
]


def _every_path(proposal) -> list[str]:
    paths = list(proposal["touchpoints"])
    for sub in proposal.get("sub_items") or []:
        paths.extend(sub.get("touchpoints") or [])
    return [p.split("::", 1)[0] for p in paths]


def test_a_project_without_backend_or_web_is_not_given_those_directories(
        client, auth, monkeypatch):
    """No proposed path is a directory this product has and the project does not.

    GRPH-P138 names the machines API, the harness bridge, a web Test button and a
    settings page. Against a graph under `server/src/` and `cli/`, nothing may land
    on `backend/app/` or `web/src/features/`, and every path is under a node.

    Sabotage: restore either literal fallback in `_page_touchpoint` or
    `_piece_named_layers`; this test fails.
    """
    from tests.test_decompose_p138 import _P138

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Harnesses", "body": _P138},
                      headers=auth).json()
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=_SERVER_NODES)
    finally:
        db.close()
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    assert "Test" in by and "The web page" in by, list(by)
    nodes = [n["path"] for n in _SERVER_NODES]
    for section, proposal in by.items():
        for path in _every_path(proposal):
            assert not path.startswith(("backend/app", "web/src/features")), (
                section, path)
            assert _under_a_node(path, nodes), (section, path)
    # The page is listed in `ui_items`, and that row is a second place a path is
    # proposed. With no frontend file in the graph it carries none.
    page = [u for u in dry["ui_items"] if u["section"] == "The web page"]
    assert page and page[0]["same_item"] is True, dry["ui_items"]
    for row in dry["ui_items"]:
        assert row["touchpoints"] == [], row


def _under_a_node(path: str, nodes: list[str]) -> bool:
    bare = path.split("::", 1)[0]
    return any(n == bare or n.startswith(bare.rstrip("/") + "/") for n in nodes)


_DESIGNED = (
    "# Line Spec\n\n## The line\nList unscoped fixes.\n\n"
    "Design: https://claude.ai/artifact/abc\n"
    "Pages: Fix Dialog\n\n"
    "## Acceptance criteria\n### The line\n- unscoped fixes are listed\n"
)


def _designed_prd(client, auth, nodes):
    prd = client.post("/api/prds", json={"title": "Line Spec", "body": _DESIGNED},
                      headers=auth).json()
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=nodes)
    finally:
        db.close()
    return prd


def test_a_ui_item_in_a_project_without_a_web_tree_reserves_no_directory(
        client, auth, monkeypatch):
    """A design section's UI item is filed with no path, blocked, not on `web/`.

    The section names design pages, so decompose files a second item for the UI.
    The graph is `server/src/` and `cli/`: no frontend file. `web/` was the
    literal that item was created with.

    Sabotage: put `or ["web/"]` back on the split row's touchpoints; this fails.
    """
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = _designed_prd(client, auth, _SERVER_NODES)
    dry = decompose(client, auth, prd["id"])
    assert len(dry["ui_items"]) == 1, dry["ui_items"]
    row = dry["ui_items"][0]
    assert row["touchpoints"] == []
    assert row["blocked"] is True and row["blocker"] == prd_svc._NO_TP_PROPOSED

    approve_id(prd["id"])
    made = decompose(client, auth, prd["id"], create=True)
    db = SessionLocal()
    try:
        items = {it.title: it for it in
                 (db.get(items_svc.Item, i) for i in made["created"])}
        ui_item = items["Implement: The line UI"]
        assert ui_item.touchpoints == []
        assert ui_item.status == "blocked"
        assert ui_item.blocker == prd_svc._NO_TP_PROPOSED
    finally:
        db.close()


def test_a_ui_item_is_given_the_directory_the_projects_frontend_files_share(
        client, auth, monkeypatch):
    """With frontend files in the graph the UI item carries their directory, unblocked."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    nodes = [
        *_SERVER_NODES,
        {"path": "client/app/pages/Home.tsx", "kind": "file", "summary": "Home."},
        {"path": "client/app/pages/settings/Panel.tsx", "kind": "file",
         "summary": "Settings panel."},
    ]
    prd = _designed_prd(client, auth, nodes)
    dry = decompose(client, auth, prd["id"])
    assert len(dry["ui_items"]) == 1, dry["ui_items"]
    row = dry["ui_items"][0]
    assert row["touchpoints"] == ["client/app/pages/"]
    assert row["blocked"] is False and row["blocker"] == ""


def test_split_pieces_sharing_only_a_directory_are_not_ordered():
    """A shared bare directory is where a file will go, not a file both pieces edit."""
    assert prd_svc._split_file_deps([["server/src/"], ["server/src/"]]) == []
    assert prd_svc._split_file_deps(
        [["server/src/a.ts", "server/src/"], ["server/src/a.ts"]]) == [(1, 0)]


class _N:
    def __init__(self, path):
        self.path = path


def test_the_page_fallback_is_read_from_the_projects_own_frontend_files():
    """No frontend file, no directory; otherwise the directory they all share."""
    assert prd_svc._frontend_home([_N(n["path"]) for n in _SERVER_NODES]) == ""
    assert prd_svc._frontend_home([
        _N("client/app/pages/Home.tsx"), _N("client/app/pages/settings/Panel.tsx"),
        _N("client/app/pages/Home.test.tsx"), _N("server/src/index.ts"),
    ]) == "client/app/pages/"
    assert prd_svc._frontend_home([_N("a/X.tsx"), _N("b/Y.vue")]) == ""

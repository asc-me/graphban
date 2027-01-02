"""answer_grill and grill_prd answer inside the client's limit (GRPH-3803).

A slow grader used to hold the call past the client's ~60 s, so a saved, graded answer read
as a timeout and sending it again recorded it twice.
"""
import threading

import pytest

from app.services import prds as prd_svc


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch):
    monkeypatch.setattr(prd_svc, "GRILL_INLINE_SECONDS", 0.3)
    prd_svc._GRILL_JOBS.clear()
    yield
    prd_svc._GRILL_JOBS.clear()


@pytest.fixture()
def mcp_key(client, auth):
    return client.post("/api/api-keys", json={"name": "grill-slow"},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def prd(client, auth):
    r = client.post("/api/prds", json={"title": "Slow", "body": "## A\n\nbody\n",
                                       "project_id": "core"}, headers=auth)
    return r.json()["id"]


def _call(client, key, name, **args):
    res = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": name, "arguments": args}},
                      headers={"X-API-Key": key}).json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]


def _slow(monkeypatch, attr):
    gate, calls = threading.Event(), []
    real = getattr(prd_svc, attr)
    lock = threading.Lock()

    def slow(*a, **kw):
        calls.append(1)
        gate.wait(10)
        # A fake restart leaves the first grader thread alive; serialise the real
        # call so Postgres does not see two classify_grill writes at once.
        with lock:
            return real(*a, **kw)

    monkeypatch.setattr(prd_svc, attr, slow)
    return gate, calls


def _stored(prd_id):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        return len(prd_svc.grill_turns(s, prd_id))
    finally:
        s.close()


def test_fast_grader_returns_result_in_first_reply(client, mcp_key, prd):
    out = _call(client, mcp_key, "answer_grill", prd_id=prd, answer="Because of X.")
    assert out["graded"] in (True, False) and "grading" not in out
    for k in ("stalled", "complete", "outstanding_questions"):
        assert k in out
    # A delivered grade is collected: the same text sent again is the next turn.
    _call(client, mcp_key, "answer_grill", prd_id=prd, answer="Because of X.")
    assert _stored(prd) == 2


def test_slow_grader_replies_saved_and_running_then_collects(client, mcp_key, prd, monkeypatch):
    gate, calls = _slow(monkeypatch, "classify_grill")
    first = _call(client, mcp_key, "answer_grill", prd_id=prd, answer="Because of X.")
    assert first["answer_saved"] is True and first["grading"] == "running"
    assert first["graded"] is False
    assert _stored(prd) == 1
    again = _call(client, mcp_key, "answer_grill", prd_id=prd, answer="Because of X.")
    assert again["grading"] == "running"
    assert _stored(prd) == 1 and len(calls) == 1
    gate.set()
    # after it ends (before anyone collected it) the same answer returns that result
    for job in list(prd_svc._GRILL_JOBS.values()):
        assert job.done.wait(10)
    done = _call(client, mcp_key, "answer_grill", prd_id=prd, answer="Because of X.")
    assert "grading" not in done and "graded" in done and "stalled" in done
    assert "outstanding_questions" in done and "complete" in done
    assert _stored(prd) == 1 and len(calls) == 1


def test_failed_grading_is_reported_not_running(client, mcp_key, prd, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("grader down")

    monkeypatch.setattr(prd_svc, "classify_grill", boom)
    out = _call(client, mcp_key, "answer_grill", prd_id=prd, answer="Because of X.")
    assert out["grading"] == "failed" and out["graded"] is False
    assert "grader down" in out["ungraded_reason"]
    assert _stored(prd) == 1
    again = _call(client, mcp_key, "answer_grill", prd_id=prd, answer="Because of X.")
    assert again["grading"] == "failed" and _stored(prd) == 1


def test_lost_job_is_regraded_not_reported_running(client, mcp_key, prd, monkeypatch):
    gate, _ = _slow(monkeypatch, "classify_grill")
    first = _call(client, mcp_key, "answer_grill", prd_id=prd, answer="Because of X.")
    assert first["grading"] == "running" and _stored(prd) == 1
    prd_svc._GRILL_JOBS.clear()  # a restart forgets the job
    # Retry while the grader is still blocked: the lost job is not "running", and the
    # saved answer is not recorded again.
    again = _call(client, mcp_key, "answer_grill", prd_id=prd, answer="Because of X.")
    assert _stored(prd) == 1
    gate.set()
    if again.get("grading") == "running":
        for job in list(prd_svc._GRILL_JOBS.values()):
            assert job.done.wait(10)
        out = _call(client, mcp_key, "answer_grill", prd_id=prd, answer="Because of X.")
    else:
        out = again
    assert "grading" not in out, out  # graded afresh; never "running" for a job that is gone
    assert _stored(prd) == 1
    # Drain the abandoned first grader so it cannot write into the next test.
    for job in list(prd_svc._GRILL_JOBS.values()):
        job.done.wait(10)


def test_grill_prd_slow_model_runs_once(client, mcp_key, prd, monkeypatch):
    gate, calls = _slow(monkeypatch, "grill_questions")
    first = _call(client, mcp_key, "grill_prd", prd_id=prd)
    assert first["grading"] == "running" and first["questions"] == []
    assert _call(client, mcp_key, "grill_prd", prd_id=prd)["grading"] == "running"
    gate.set()
    second = _call(client, mcp_key, "grill_prd", prd_id=prd)
    assert "grading" not in second and second["questions"]
    assert len(calls) == 1

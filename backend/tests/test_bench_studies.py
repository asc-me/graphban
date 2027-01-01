"""Outside studies: stored, read, replaced, and never scored (GRPH-3695)."""
import pytest
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import AttemptTelemetry, BenchBaseline

STUDY = {"vendor": "deepseek", "model": "v4", "harness": "aider", "provider": "openrouter",
         "studied_on": "2026-12-01", "run_by": "Some Lab", "url": "https://example.com/s",
         "runs_per_job": 5, "other_model_ran_same": True,
         "findings": [{"role": "builder", "capability": "A1", "text": "Solved most.",
                       "numbers": "31 of 40"},
                      {"role": "reviewer", "capability": "none", "text": "None fits.",
                       "numbers": "n/a"}]}


@pytest.fixture()
def env(client, auth):
    proj = client.post("/api/projects", json={"name": "StudySrc"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "s", "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    return {"proj": proj, "h": {"X-API-Key": key}, "auth": auth}


def _add(client, env, **over):
    return client.post(f"/api/bench/studies?project_id={env['proj']}", headers=env["h"],
                       json={**STUDY, **over})


def test_add_and_read(client, env):
    r = _add(client, env)
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    one = client.get(f"/api/bench/studies/{sid}?project_id={env['proj']}", headers=env["auth"])
    assert one.status_code == 200 and one.json()["findings"][1]["capability"] == "none"
    lst = client.get(f"/api/bench/studies?project_id={env['proj']}", headers=env["auth"]).json()
    assert [s["id"] for s in lst["studies"]] == [sid]


def test_missing_runs_is_refused(client, env):
    body = {k: v for k, v in STUDY.items() if k != "runs_per_job"}
    r = client.post(f"/api/bench/studies?project_id={env['proj']}", headers=env["h"], json=body)
    assert r.status_code == 422 and "runs_per_job" in r.text
    assert _add(client, env, runs_per_job=0).status_code == 422
    assert _add(client, env, findings=[{"role": "b", "capability": "zz", "text": "t",
                                        "numbers": "1"}]).status_code == 422


def test_session_cannot_add(client, env):
    r = client.post(f"/api/bench/studies?project_id={env['proj']}", headers=env["auth"],
                    json=STUDY)
    assert r.status_code == 401


def test_adding_changes_no_score(client, env):
    with SessionLocal() as db:
        before = (db.scalar(select(func.count()).select_from(BenchBaseline)),
                  db.scalar(select(func.count()).select_from(AttemptTelemetry)))
    def grid():
        g = client.get(f"/api/harness/grid?project_id={env['proj']}", headers=env["h"]).json()
        g.pop("generated_at", None)
        return g

    grid_before = grid()
    assert _add(client, env).status_code == 201
    with SessionLocal() as db:
        after = (db.scalar(select(func.count()).select_from(BenchBaseline)),
                 db.scalar(select(func.count()).select_from(AttemptTelemetry)))
    assert before == after
    assert grid() == grid_before


def test_replaced_study_stays_readable(client, env):
    sid = _add(client, env).json()["id"]
    run = client.post(f"/api/bench/runs?project_id={env['proj']}", headers=env["h"], json={
        "vendor": "deepseek", "model": "v4", "suite_id": "t", "suite_version": "1",
        "tasks": [{"id": "t1", "title": "x"}]}).json()["id"]
    assert client.post(f"/api/bench/studies/{sid}/replace?project_id={env['proj']}",
                       headers=env["h"], json={"run_id": "nope"}).status_code == 404
    r = client.post(f"/api/bench/studies/{sid}/replace?project_id={env['proj']}",
                    headers=env["h"], json={"run_id": run})
    assert r.status_code == 200 and r.json()["replaced_by_run_id"] == run
    got = client.get(f"/api/bench/studies/{sid}?project_id={env['proj']}", headers=env["auth"])
    assert got.json()["replaced_by_run_id"] == run


def _call(client, env, args):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "bench", "arguments": {"project_id": env["proj"], **args}}}
    return client.post("/api/mcp", json=body, headers=env["h"]).json()["result"]


def test_bench_tool_adds_and_reads_a_study_like_rest(client, env):
    added = _call(client, env, {"action": "add_study", "body": STUDY})
    assert not added.get("isError"), added
    sid = added["structuredContent"]["id"]
    rest = client.get(f"/api/bench/studies/{sid}?project_id={env['proj']}", headers=env["auth"])
    assert _call(client, env, {"action": "get_study", "body": {"id": sid}})[
        "structuredContent"] == rest.json()
    lst = _call(client, env, {"action": "list_studies", "body": {}})["structuredContent"]
    assert [s["id"] for s in lst["studies"]] == [sid]
    missing = _call(client, env, {"action": "get_study", "body": {"id": "nope"}})
    assert missing.get("isError")


@pytest.mark.parametrize("url", ["javascript:alert(1)", "ftp://x.example/s", "example.com"])
def test_non_http_link_is_refused_over_rest_and_tool(client, env, url):
    r = _add(client, env, url=url)
    assert r.status_code == 422 and "http" in r.json()["detail"]
    got = _call(client, env, {"action": "add_study", "body": {**STUDY, "url": url}})
    assert got.get("isError")

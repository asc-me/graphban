"""GRPH-2523: `graphban_release.py v1-ready` — each 1.0 exit criterion, met or unmet, with
its evidence. Not measured reads as unmet, and the command exits non-zero while any is unmet.

Fixture drain logs, a real git repo for the release history and the guardrail files, and
injected ledger rows and CI verdicts: nothing here reaches GitHub or a server.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import graphban_release as rel  # noqa: E402

DAY = 86400
NOW = 1_800_000_000.0
RULES_ON = json.dumps({r: True for r in rel.RULE_DEFAULTS})


def _g(repo, *a, env=None):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                   check=True, capture_output=True, env={**os.environ, **(env or {})})


def _commit(repo, path, text, *, subject, at):
    p = repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    _g(repo, "add", "-A")
    stamp = f"@{int(at)} +0000"
    _g(repo, "commit", "-q", "-m", subject,
       env={"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})


def _tag(repo, name, at):
    stamp = f"@{int(at)} +0000"
    _g(repo, "tag", "-a", name, "-m", name, env={"GIT_COMMITTER_DATE": stamp})


def _repo(tmp_path, *, rules=RULES_ON, contract=True, workflow=True):
    repo = tmp_path / "repo"
    repo.mkdir()
    _g(repo, "init", "-q")
    files = {"scripts/release_rules.json": rules}
    if contract:
        files.update({p: "def test_x(): pass\n" for p in rel.CONTRACT_TESTS})
    if workflow:
        files[rel.FLEET_WORKFLOW.as_posix()] = "run: graphban_release.py check-fleet-tag x\n"
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    _g(repo, "add", "-A")
    stamp = f"@{int(NOW - 60 * DAY)} +0000"
    _g(repo, "commit", "-q", "-m", "base",
       env={"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
    _tag(repo, "2026.10.1", NOW - 60 * DAY)
    return repo


def _log(dirpath: pathlib.Path, name: str, lines: list[dict], *, mtime: float = NOW):
    dirpath.mkdir(parents=True, exist_ok=True)
    path = dirpath / f"{name}.log"
    path.write_text("gbfleet: started\n" + "".join(json.dumps(d) + "\n" for d in lines))
    os.utime(path, (mtime, mtime))
    return path


def _stall(at: float | None) -> dict:
    doc = {"ok": False, "reason": "stalled", "exit": 1, "spawned": 0}
    if at is not None:
        doc["at"] = at
    return doc


QUIET_LOGS = [{"event": "merge", "item": "GRPH-1"}, {"ok": True, "reason": "", "exit": 0}]


def _run(repo, logs, *, fixes=(), verdict="success", capsys=None):
    rc = rel.cmd_v1_ready(repo, ref="HEAD", fetch=False, now=NOW, log_dir=logs,
                          fixes=lambda line: list(fixes), conclusion=lambda sha: verdict)
    out = capsys.readouterr().out if capsys else ""
    return rc, out


# ---- THE CALL: every criterion, both outcomes ----

def test_THE_CALL_all_met_prints_each_criterion_and_exits_zero(tmp_path, capsys):
    repo = _repo(tmp_path)
    logs = tmp_path / "logs"
    _log(logs, "GRPH-P1", QUIET_LOGS + [_stall(NOW - 20 * DAY)])
    _log(logs, "GRPH-L1", QUIET_LOGS)
    fixes = [{"id": "GRPH-9", "title": "board badge is the wrong colour", "found_during": ""}]
    rc, out = _run(repo, logs, fixes=fixes, capsys=capsys)
    assert rc == 0, out
    lines = [ln for ln in out.splitlines() if ln.startswith(("MET", "UNMET"))]
    assert len(lines) == 4 and all(ln.startswith("MET") for ln in lines), out
    assert "20.0 days since the last stall, in GRPH-P1.log" in out
    assert "none of 1 release(s)" in out
    assert "0 of 1 open GRPH-L1 fix(es)" in out
    assert "ci is success" in out
    assert "ready: all 4 criteria met" in out


def test_THE_CALL_a_stall_13_days_ago_leaves_the_quiet_period_unmet(tmp_path, capsys):
    repo = _repo(tmp_path)
    logs = tmp_path / "logs"
    _log(logs, "GRPH-P1", QUIET_LOGS + [_stall(NOW - 20 * DAY)])
    _log(logs, "GRPH-P2", [_stall(NOW - 13 * DAY)] + QUIET_LOGS)
    rc, out = _run(repo, logs, capsys=capsys)
    assert rc == 1
    assert ("UNMET  no drain stall for 14 days — 13.0 days since the last stall, "
            "in GRPH-P2.log") in out
    assert "not ready: 1 of 4 criteria unmet" in out


def test_a_release_hotfixed_within_48_hours_resets_the_count(tmp_path, capsys):
    repo = _repo(tmp_path)
    _commit(repo, "fleet/x.py", "x = 1\n", subject="GRPH-5: a change", at=NOW - 6 * DAY)
    _tag(repo, "fleet-v0.18.71", NOW - 6 * DAY)
    _commit(repo, "fleet/x.py", "x = 2\n", subject="GRPH-6: hotfix the until lease",
            at=NOW - 5 * DAY)
    rc, out = _run(repo, tmp_path / "logs-unused", capsys=capsys)
    assert rc == 1
    assert ("UNMET  no rolled-back or hotfixed release for 14 days — 6.0 days since "
            "fleet-v0.18.71, followed within 48 hours by 'GRPH-6: hotfix the until lease'"
            ) in out


def test_a_fix_after_48_hours_or_a_docs_mention_of_rollback_is_not_a_regression(tmp_path):
    repo = _repo(tmp_path)
    _tag(repo, "cli-v0.8.1", NOW - 6 * DAY)
    _commit(repo, "a", "1", subject="GRPH-7: docs give the rollback commands", at=NOW - 6 * DAY + 60)
    _commit(repo, "b", "1", subject="Revert \"GRPH-7\"", at=NOW - 3 * DAY)
    c = rel.check_releases(repo, "HEAD", now=NOW)
    assert c.met is True, c.line()


def test_an_open_line_fix_naming_a_stall_is_unmet_and_named(tmp_path, capsys):
    repo = _repo(tmp_path)
    logs = tmp_path / "logs"
    _log(logs, "GRPH-P1", QUIET_LOGS)
    fixes = [
        {"id": "GRPH-10", "title": "until stalls when the lease moves", "found_during": ""},
        {"id": "GRPH-11", "title": "seat lookup is slow",
         "found_during": "Found while a drain stopped on GRPH-2498"},
        {"id": "GRPH-12", "title": "claim_review refused review of a batch seat",
         "found_during": ""},
        {"id": "GRPH-13", "title": "typo in the board", "found_during": ""},
    ]
    rc, out = _run(repo, logs, fixes=fixes, capsys=capsys)
    assert rc == 1
    assert ("UNMET  no open GRPH-L1 fix names a drain stop, stall or refused review — "
            "3 open: GRPH-10, GRPH-11, GRPH-12; target 0") in out


def test_guardrails_off_or_contract_missing_is_unmet(tmp_path):
    rules = json.dumps({**{r: True for r in rel.RULE_DEFAULTS}, rel.RULE_LOCK: False})
    repo = _repo(tmp_path, rules=rules, contract=False)
    c = rel.check_contract_and_guardrails(repo, "HEAD", conclusion=lambda sha: "success")
    assert c.met is False
    assert "missing backend/tests/test_mcp_contract_snapshot.py" in c.evidence
    assert f"off: {rel.RULE_LOCK}" in c.evidence


def test_red_ci_on_main_is_unmet(tmp_path):
    c = rel.check_contract_and_guardrails(_repo(tmp_path), "HEAD",
                                          conclusion=lambda sha: "failure")
    assert c.met is False and "ci is failure" in c.evidence


# ---- not measured is unmet ----

def test_a_missing_drain_log_is_not_measured_and_unmet(tmp_path, capsys):
    repo = _repo(tmp_path)
    rc, out = _run(repo, tmp_path / "no-such-logs", capsys=capsys)
    assert rc == 1
    assert "UNMET  no drain stall for 14 days — not measured: no drain log directory" in out


def test_a_named_drain_log_that_is_missing_is_not_measured(tmp_path):
    paths, why = rel.drain_logs(tmp_path, [tmp_path / "GRPH-P9.log"])
    c = rel.check_drain_stalls(paths, why, now=NOW)
    assert c.met is None and "GRPH-P9.log is missing" in c.evidence
    assert c.line().startswith("UNMET") and "not measured" in c.line()


def test_an_empty_log_directory_is_not_measured(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "GRPH-P1.err.log").write_text("boom\n")
    paths, why = rel.drain_logs(tmp_path / "logs")
    assert paths is None and "no drain logs" in why


def test_an_unreadable_drain_log_is_not_measured_not_clean(tmp_path):
    logs = tmp_path / "logs"
    good = _log(logs, "GRPH-P1", QUIET_LOGS)
    paths = [good, logs / "GRPH-P2.log"]  # listed, then gone: unreadable
    c = rel.check_drain_stalls(paths, "", now=NOW)
    assert c.met is None and "could not be read" in c.evidence


def test_an_undated_stall_is_dated_by_its_logs_last_write(tmp_path):
    logs = tmp_path / "logs"
    _log(logs, "GRPH-P1", [_stall(None)] + QUIET_LOGS, mtime=NOW - 2 * DAY)
    paths, why = rel.drain_logs(logs)
    c = rel.check_drain_stalls(paths, why, now=NOW)
    assert c.met is False
    assert "2.0 days since the last stall" in c.evidence and "undated stall" in c.evidence


def test_an_unreadable_ledger_is_not_measured(tmp_path):
    def boom(line):
        raise rel.KindsUnreadable("no GRAPHBAN_API_KEY to read items with")
    c = rel.check_line_fixes(fixes=boom)
    assert c.met is None and "GRAPHBAN_API_KEY" in c.evidence


def test_unreadable_ci_is_not_measured(tmp_path):
    def unread(sha):
        raise RuntimeError("gh could not read the 'ci' check")
    c = rel.check_contract_and_guardrails(_repo(tmp_path), "HEAD", conclusion=unread)
    assert c.met is None and "gh could not read" in c.evidence


def test_no_release_tags_is_not_measured(tmp_path):
    repo = tmp_path / "bare"
    repo.mkdir()
    _g(repo, "init", "-q")
    _commit(repo, "a", "1", subject="x", at=NOW - DAY)
    c = rel.check_releases(repo, "HEAD", now=NOW)
    assert c.met is None and "no release tags" in c.evidence


# ---- the ledger read ----

def test_ledger_line_fixes_keeps_open_fixes_on_the_line_and_reads_found_during():
    calls = []

    def call(tool, args):
        calls.append((tool, args))
        if tool == "search_items":
            if args["status"] != "next":
                return {"results": [], "has_more": False}
            return {"results": [
                {"id": "GRPH-1", "title": "a", "line_id": "GRPH-L1", "kind": "fix"},
                {"id": "GRPH-2", "title": "b", "line_id": "GRPH-L1", "kind": "feature"},
                {"id": "GRPH-3", "title": "c", "line_id": None, "kind": "fix"},
            ], "has_more": False}
        assert tool == "get_item_details" and args == {"id": "GRPH-1"}
        return {"description": "Found while a drain stalled.\nOther text.",
                "links": [{"type": "found_during", "a": "GRPH-1", "b": "GRPH-2498",
                           "reason": ""}]}

    rows = rel.ledger_line_fixes("GRPH-L1", call=call)
    assert [r["id"] for r in rows] == ["GRPH-1"]
    assert "GRPH-2498" in rows[0]["found_during"]
    assert "Found while a drain stalled." in rows[0]["found_during"]
    assert "Other text" not in rows[0]["found_during"]
    assert {a["status"] for t, a in calls if t == "search_items"} == set(rel._OPEN_STATUSES)


def test_the_subcommand_is_wired():
    with pytest.raises(SystemExit) as e:
        rel.main(["v1-ready", "--help"])
    assert e.value.code == 0

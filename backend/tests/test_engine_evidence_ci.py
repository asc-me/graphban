"""GRPH-1404: the evidence and merge gates follow the project's test-scope mode.

In `agent_targeted` CI's `suite_green` at the item's head (the `ci` job needs the Postgres job)
satisfies `build.engine_evidence`; `agent_and_pr` keeps the local full receipt; `agent_full`
lets local full receipts stand in for a CI answer at merge.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.models import utcnow
from app.services import items as items_svc
from app.services import rule_toggles as T
from app.services import rules as R
from tests.test_review_head_commit import _error, _mint, _rpc

RULE = "build.engine_evidence"
HEAD = "a" * 40
OTHER = "b" * 40
MIGRATION = ["backend/alembic/versions/0999_x.py"]
PR = {"kind": "url", "url": "https://github.com/asc-me/graphban/pull/999", "detail": "PR #999"}


def _ci(commit=HEAD, passed=True):
    return {"kind": "attestation", "adapter": "ci", "commit": commit,
            "predicates": [{"name": "suite_green", "passed": passed, "detail": "ci"}]}


def _full(engine):
    return {"kind": "test", "detail": f"{engine} full", "engine": engine, "scope": "full",
            "passed": 10, "failed": 0, "skipped": 0}


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def mode(monkeypatch):
    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id=RULE, stage="build", title="Engine evidence", summary="s",
        enforcement="enforced", enforcer=R.Enforcer("graphban_source", "app/services/items.py"),
        default_on=True, default_params={"path": "alembic/versions/", "engine": "postgres"}))

    def set_mode(m):
        monkeypatch.setattr(T, "test_scope_mode", lambda db, project_id: m)
    return set_mode


def _item(db, evidence=()):
    item = items_svc.create_item(db, project_id="core", title="Migration")
    items_svc.update_item(db, item.id, touchpoints=MIGRATION, evidence=list(evidence))
    return item


def _gate(db, item, incoming=(), head=HEAD):
    items_svc.require_engine_evidence(db, item, list(incoming), head=head)


def test_targeted_passing_ci_at_head_satisfies_the_gate(db, mode):
    mode("agent_targeted")
    _gate(db, _item(db, [_ci()]))


def test_targeted_waits_for_ci_before_it_reports(db, mode):
    mode("agent_targeted")
    with pytest.raises(items_svc.EvidenceRequired) as exc:
        _gate(db, _item(db))
    assert "waiting for CI" in str(exc.value)


def test_targeted_ci_for_a_different_commit_does_not_satisfy(db, mode):
    mode("agent_targeted")
    with pytest.raises(items_svc.EvidenceRequired):
        _gate(db, _item(db, [_ci(commit=OTHER)]))


def test_targeted_failing_ci_does_not_satisfy(db, mode):
    mode("agent_targeted")
    with pytest.raises(items_svc.EvidenceRequired):
        _gate(db, _item(db, [_ci(passed=False)]))


def _red(commit=HEAD, detail="failing check: tests/test_docs.py::test_links (failure)"):
    a = _ci(commit=commit, passed=False)
    a["predicates"][0]["detail"] = detail
    return a


def _refusal(db, item):
    with pytest.raises(items_svc.EvidenceRequired) as exc:
        _gate(db, item)
    return exc.value


def test_targeted_failed_ci_says_fix_and_push(db, mode):
    mode("agent_targeted")
    err = _refusal(db, _item(db, [_red()]))
    text = str(err)
    assert isinstance(err, items_svc.EvidenceCIFailed)
    assert f"CI failed at {HEAD[:12]}" in text
    assert "tests/test_docs.py::test_links" in text
    assert "Fix it on this branch and push" in text
    for waiting in ("waiting for CI", "do not exit", "Keep the claim"):
        assert waiting not in text


def test_targeted_no_report_keeps_the_waiting_sentence(db, mode):
    mode("agent_targeted")
    err = _refusal(db, _item(db))
    assert not isinstance(err, items_svc.EvidenceCIFailed)
    assert (f"CI's postgres run: suite_green must be attested at its current head {HEAD[:12]}. "
            "Keep the claim; do not exit.") in str(err)


def test_targeted_failure_at_an_older_commit_is_not_reported(db, mode):
    mode("agent_targeted")
    err = _refusal(db, _item(db, [_red(commit=OTHER)]))
    assert not isinstance(err, items_svc.EvidenceCIFailed)
    assert "waiting for CI" in str(err)


def test_targeted_pass_after_failure_at_head_lets_it_through(db, mode):
    mode("agent_targeted")
    _gate(db, _item(db, [_red(), _ci()]))


def test_targeted_newest_verdict_wins_over_an_earlier_pass(db, mode):
    mode("agent_targeted")
    err = _refusal(db, _item(db, [_ci(), _red()]))
    assert isinstance(err, items_svc.EvidenceCIFailed)


def test_targeted_failed_ci_hint_does_not_say_wait(client, auth, db, mode):
    mode("agent_targeted")
    key = _mint(client, auth)
    item = _item(db, [_red()])
    item.head_commit = HEAD
    item.branch = "gb/x"
    db.commit()

    err = _error(_rpc(client, key, "update_item", {"id": item.id, "status": "review"}))

    assert "CI failed at" in err["message"]
    assert "do not wait" in err["hint"]
    assert "keep the claim and wait" not in err["hint"]


def test_targeted_local_full_receipt_still_satisfies(db, mode):
    mode("agent_targeted")
    _gate(db, _item(db, [_full("postgres")]), head=None)


def test_and_pr_still_requires_the_local_receipt(db, mode):
    mode("agent_and_pr")
    with pytest.raises(items_svc.EvidenceRequired) as exc:
        _gate(db, _item(db, [_ci()]))
    assert "waiting for CI" not in str(exc.value)
    _gate(db, _item(db, [_full("postgres")]))


def test_full_still_requires_the_local_receipt_to_review(db, mode):
    mode("agent_full")
    with pytest.raises(items_svc.EvidenceRequired):
        _gate(db, _item(db, [_ci()]))


# ---- merge ----------------------------------------------------------------------------

def _merge(db, evidence):
    item = _item(db, [PR, *evidence])
    item.pr_linked_at = utcnow() - timedelta(seconds=3600)
    db.commit()
    return items_svc.refuse_if_pr_cooling_down(db, item, [], commit=HEAD)


@pytest.fixture()
def cooldown(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 60, raising=False)


def test_full_merge_not_blocked_by_missing_ci_when_local_receipts_exist(db, mode, cooldown):
    mode("agent_full")
    assert _merge(db, [_full("postgres"), _full("sqlite")]) == []


def test_full_merge_still_blocked_without_local_receipts(db, mode, cooldown):
    mode("agent_full")
    with pytest.raises(items_svc.PRCINotGreen):
        _merge(db, [_full("postgres")])


def test_full_merge_still_blocked_by_a_failing_ci(db, mode, cooldown):
    mode("agent_full")
    with pytest.raises(items_svc.PRCINotGreen):
        _merge(db, [_full("postgres"), _full("sqlite"), _ci(passed=False)])


def test_and_pr_merge_requires_ci_even_with_local_receipts(db, mode, cooldown):
    mode("agent_and_pr")
    with pytest.raises(items_svc.PRCINotGreen):
        _merge(db, [_full("postgres"), _full("sqlite")])


GREEN_OLD = "5" * 40
RED_MID = "7" * 40
NEWEST = "e" * 40


def _note(sha):
    return {"kind": "note", "detail": f"gbfleet: committed {sha[:12]} by GRPH-A1"}


def _scans(commit):
    return {"kind": "attestation", "adapter": "scan", "commit": commit,
            "predicates": [{"name": "scans_clean", "passed": True, "detail": "scan"}]}


@pytest.mark.parametrize("recorded", [GREEN_OLD, RED_MID, NEWEST, ""])
def test_targeted_newer_push_with_only_an_older_green_is_refused(db, mode, recorded):
    """GRPH-3553: no `suite_green` at the newest pushed head means no pass, whatever the column says."""
    mode("agent_targeted")
    item = _item(db, [_note(GREEN_OLD), _ci(GREEN_OLD), _note(RED_MID), _ci(RED_MID, passed=False),
                      _note(NEWEST), _scans(NEWEST)])
    item.head_commit = recorded
    db.flush()
    with pytest.raises(items_svc.EvidenceRequired):
        items_svc.require_engine_evidence(db, item, [], head=None)

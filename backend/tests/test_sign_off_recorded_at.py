"""The receipts `sign_off` writes itself carry the server's time (GRPH-3178).

GRPH-3142 stamps `recorded_at` on every attestation stored through `items.append_evidence`.
`fleet.sign_off` built its own three receipts — the `fleet.sign_off` attestation, the
`external_ci` citation and the no-CI run — and concatenated them onto the stored list, so
none of them had a time. The auditor export then reported the review's `recorded_at` and
`after_merge` as `data_missing`: it could not say whether the review came before the merge.

Every test here runs the real `sign_off` and reads what the item STORES.

Sabotage: put `merged + attestation` back in `sign_off` (and the same for `cited` and
`no_ci`). Every test in this file fails.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.models import utcnow
from app.services import audit_export as ax
from app.services import fleet as fleet_svc
from app.services import flow_stages
from app.services import items as items_svc
from app.services import outside_review, rule_toggles

PROJ = "core"
HEAD = "07" + "ab" * 19
CUT_FROM = "1111222233334444555566667777888899990000"
PR_URL = "https://github.com/acme/app/pull/7"
RULES_REPO = "asc-me/graphban-rules"
RULES_PR_URL = f"https://github.com/{RULES_REPO}/pull/8"
RUN_URL = f"https://github.com/{RULES_REPO}/actions/runs/123456"
CITED = {"repo": RULES_REPO, "commit": HEAD, "run_url": RUN_URL, "conclusion": "success"}
ACCEPTANCE = "## Acceptance\n- the change ships\n"
TEST = {"kind": "test", "detail": "the change ships: test_it_ships passed"}
CMD = "cargo test --workspace"
NO_CI_RUN = {"kind": "test", "detail": f"{CMD}: 41 passed", "passed": 41, "failed": 0}
CI = {"kind": "attestation", "adapter": "ci", "commit": HEAD,
      "predicates": [{"name": "suite_green", "passed": True}],
      "run_ref": "https://ci.example/runs/1"}
MERGED_AT = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def cooldown(monkeypatch):
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 60, raising=False)


def _stamp(row: dict) -> datetime:
    when = datetime.fromisoformat(row["recorded_at"])
    assert when.tzinfo is not None and when.utcoffset() == timedelta(0)
    return when


def _in_review(db, *, pr_url=PR_URL, tags=(), linked_at=None, extra=()):
    """An item in review at HEAD whose PR was linked long ago: the cooldown is over."""
    it = items_svc.create_item(db, project_id=PROJ, title="a change under review",
                               description=ACCEPTANCE, tags=list(tags))
    it.evidence = items_svc.append_evidence(it.evidence, [
        {"kind": "note", "detail": f"{items_svc.CUT_FROM_MARKER}{CUT_FROM} (`gb/x`)"},
        {"kind": "url", "url": pr_url, "detail": "the pull request"}, *extra])
    it.pr_linked_at = linked_at or utcnow() - timedelta(seconds=3600)
    it.status = "review"
    it.built_by = "builder-agent"
    # The head the supervisor observed. With none recorded, the first sign-off's own
    # receipts would become the known head and a second pass would word its check anew.
    it.head_commit = HEAD
    db.commit()
    db.refresh(it)
    return it


def _sign(db, item, *, evidence=(TEST,), **kw):
    return fleet_svc.sign_off(db, item_id=item.id, agent_id="reviewer-1",
                              evidence=list(evidence), commit=HEAD, **kw)


def _by_adapter(item, adapter: str) -> list[dict]:
    return [e for e in item.evidence or []
            if isinstance(e, dict) and e.get("kind") == "attestation"
            and e.get("adapter") == adapter]


def test_the_sign_off_attestation_and_the_external_ci_citation_are_stored_with_a_time(db):
    item = _in_review(db, pr_url=RULES_PR_URL, tags=[f"repo:{RULES_REPO}"])
    before = utcnow()
    out = _sign(db, item, external_ci=CITED)
    after = utcnow()

    assert out.status == "done"
    (signed,) = _by_adapter(out, items_svc.SIGN_OFF_ADAPTER)
    (cited,) = _by_adapter(out, items_svc.EXTERNAL_CI_ADAPTER)
    assert before <= _stamp(signed) <= after
    assert before <= _stamp(cited) <= after
    # The stamp is the only thing the door added: both are still valid receipts.
    assert len(items_svc.valid_attestations(out.evidence)) == 2


def test_the_no_ci_receipt_is_stored_with_a_time(db, monkeypatch):
    monkeypatch.setattr(rule_toggles, "no_ci_command", lambda db, project_id: CMD)
    item = _in_review(db)
    before = utcnow()
    out = _sign(db, item, evidence=[TEST, NO_CI_RUN])
    after = utcnow()

    assert out.status == "done"
    (signed,) = _by_adapter(out, items_svc.SIGN_OFF_ADAPTER)
    (ran,) = _by_adapter(out, outside_review.NO_CI_ADAPTER)
    assert before <= _stamp(signed) <= after
    assert before <= _stamp(ran) <= after


def test_a_sign_off_retried_at_the_same_commit_is_one_receipt_with_its_first_time(
        db, monkeypatch):
    first_at = MERGED_AT - timedelta(hours=3)
    item = _in_review(db, pr_url=RULES_PR_URL, tags=[f"repo:{RULES_REPO}"],
                      linked_at=first_at - timedelta(hours=1))
    monkeypatch.setattr(items_svc, "utcnow", lambda: first_at)
    out = _sign(db, item, external_ci=CITED)
    (signed,) = _by_adapter(out, items_svc.SIGN_OFF_ADAPTER)
    (cited,) = _by_adapter(out, items_svc.EXTERNAL_CI_ADAPTER)
    assert _stamp(signed) == first_at and _stamp(cited) == first_at

    # The item comes back to review unchanged and the same reviewer signs the same head
    # again two hours later: the same receipts, so nothing new is stored.
    out.status, out.reviewed_by = "review", None
    db.commit()
    monkeypatch.setattr(items_svc, "utcnow", lambda: first_at + timedelta(hours=2))
    again = _sign(db, out, external_ci=CITED)

    assert again.status == "done"
    assert _by_adapter(again, items_svc.SIGN_OFF_ADAPTER) == [signed]
    assert _by_adapter(again, items_svc.EXTERNAL_CI_ADAPTER) == [cited]


def test_a_sign_off_stored_before_the_merge_is_exported_with_its_time_and_not_after_merge(
        db, monkeypatch):
    ci_at, signed_at = MERGED_AT - timedelta(hours=2), MERGED_AT - timedelta(hours=1)
    # CI reports green on the head, then the reviewer signs off, then GitHub merges.
    monkeypatch.setattr(items_svc, "utcnow", lambda: ci_at)
    item = _in_review(db, linked_at=ci_at - timedelta(hours=1), extra=[CI])
    monkeypatch.setattr(items_svc, "utcnow", lambda: signed_at)
    item = _sign(db, item)
    assert item.status == "done"
    monkeypatch.setattr(items_svc, "utcnow", lambda: MERGED_AT)
    item.evidence = items_svc.append_evidence(item.evidence, [
        {"kind": "url", "url": PR_URL, "commit": HEAD,
         "detail": f"merged by gbfleet: squash of #7 landed as {HEAD[:12]}"},
        {"kind": "note", "url": PR_URL,
         "detail": flow_stages.forge_note("7", flow_stages.FORGE_MERGED, MERGED_AT)}])
    item.github_url = PR_URL
    db.commit()

    out = ax.build(db, PROJ, MERGED_AT - timedelta(days=1), MERGED_AT + timedelta(days=1))
    (row,) = out["changes"]
    by_adapter = {a["adapter"]: a for a in row["attestations"]}
    signed = by_adapter[items_svc.SIGN_OFF_ADAPTER]
    assert signed["recorded_at"] == "2026-12-01T11:00:00Z"
    assert signed["after_merge"] is False
    assert by_adapter["ci"]["recorded_at"] == "2026-12-01T10:00:00Z"

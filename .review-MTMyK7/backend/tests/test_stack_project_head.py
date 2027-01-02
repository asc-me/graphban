"""GRPH-1825 — a project's stack map and scans compare to its code-graph revision.

Not the box's own build sha: that identifies Graphban, not the project's code.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.models import AppTopology, CodeNode, CodeScan
from app.services import code_graph
from app.services import scans as scans_svc
from app.services import stack as stack_svc

PID = "core"
R = "a" * 40
R2 = "b" * 40
BUILD = "c" * 40


@pytest.fixture()
def db(client, monkeypatch):
    from app.config import settings
    from app.db import SessionLocal

    monkeypatch.setattr(settings, "git_sha", BUILD)
    s = SessionLocal()
    s.query(CodeNode).filter(CodeNode.project_id == PID).delete()
    s.query(AppTopology).filter(AppTopology.project_id == PID).delete()
    s.query(CodeScan).filter(CodeScan.project_id == PID).delete()
    s.commit()
    try:
        yield s
    finally:
        s.close()


def _graph(db, *revisions):
    for i, rev in enumerate(revisions):
        code_graph.describe_code(
            db, project_id=PID, nodes=[{"path": f"src/f{i}.py", "kind": "file", "content_hash": f"sha256:{i:064x}"}],
            revision=rev,
        )


def _topology(db, mapped_sha):
    db.add(AppTopology(
        project_id=PID, mapped_sha=mapped_sha, mapped_at=datetime.now(timezone.utc),
        components=[{
            "id": "src", "dir": "src", "label": "src",
            "provenance": {"file": "src/index.ts", "rule": "main", "line": 1},
        }],
    ))
    db.commit()


def _mapping(db):
    return scans_svc.component_health(db, PID)["mapping"]


def test_map_at_graph_revision_is_mapped_while_build_sha_differs(db):
    _graph(db, R, R)
    _topology(db, R)
    m = _mapping(db)
    assert m["state"] == "mapped"
    assert m["head_sha"] == R != BUILD


def test_map_at_other_revision_is_stale(db):
    _graph(db, R)
    _topology(db, R2)
    assert _mapping(db)["state"] == "stale"


def test_mixed_revision_graph_is_freshness_unknown(db):
    _graph(db, R, R2)
    _topology(db, R)
    m = _mapping(db)
    assert m["state"] == "freshness_unknown"
    assert m["head_sha"] is None


def test_empty_graph_is_freshness_unknown_not_the_build_sha(db):
    _topology(db, BUILD)
    assert _mapping(db)["state"] == "freshness_unknown"


def _scan_state(db, head_sha=""):
    health = scans_svc.component_health(db, PID, head_sha=head_sha)
    comp = next(c for c in health["components"] if c["path"] == "src/")
    return health, comp["categories"]["stub"]["state"]


def _scan_at(db, sha):
    scans_svc.record_scan(
        db, project_id=PID, scanner_id="stubscan", path="src/", scanned_sha=sha,
        findings=[], result="complete", category="stub",
    )


def test_scan_cell_at_graph_revision_is_clean(db):
    _graph(db, R)
    _topology(db, R)
    _scan_at(db, R)
    health, state = _scan_state(db)
    assert state == "clean_at_sha"
    assert health["head_sha"] == R


def test_scan_cell_at_other_revision_is_stale(db):
    _graph(db, R)
    _topology(db, R)
    _scan_at(db, R2)
    assert _scan_state(db)[1] == "stale"


def test_scan_cell_with_mixed_graph_is_never_clean(db):
    _graph(db, R, R2)
    _topology(db, R)
    _scan_at(db, R)
    health, state = _scan_state(db)
    assert health["head_sha"] is None
    assert state != "clean_at_sha"


def test_explicit_head_sha_overrides_graph_revision(db):
    _graph(db, R)
    _topology(db, R)
    due = scans_svc.scans_due(db, PID, head_sha=R2)
    assert due["head_sha"] == R2
    assert scans_svc.scans_due(db, PID)["head_sha"] == R


def test_project_head_is_not_the_build_sha(db):
    # Sabotage guard: restoring the build sha as the head must fail here.
    _graph(db, R)
    assert stack_svc.project_head_sha(db, PID) == R
    assert stack_svc.project_head_sha(db, PID) != BUILD


def _symbol(db, name, revision):
    code_graph.describe_code(
        db, project_id=PID, nodes=[{"path": f"src/f0.py::{name}", "kind": "symbol"}],
        revision=revision,
    )


def test_symbol_nodes_do_not_unpin_the_file_map(db):
    _graph(db, R, R)
    _symbol(db, "a", "")
    _symbol(db, "b", R2)
    assert stack_svc.project_head_sha(db, PID) == R
    _topology(db, R)
    m = _mapping(db)
    assert m["head_sha"] == R
    assert m["state"] == "mapped"
    assert scans_svc.scans_due(db, PID)["head_sha"] == R


def test_mixed_file_revisions_stay_unknown_whatever_symbols_say(db):
    _graph(db, R, R2)
    _symbol(db, "a", R)
    assert stack_svc.project_head_sha(db, PID) is None
    _topology(db, R)
    assert _mapping(db)["state"] == "freshness_unknown"


def test_file_node_without_revision_is_unknown(db):
    _graph(db, R, "")
    assert stack_svc.project_head_sha(db, PID) is None


def test_retired_nodes_do_not_unpin_the_map(db):
    _graph(db, R, R)
    code_graph.describe_code(
        db, project_id=PID, nodes=[{"path": "src/old.py", "kind": "file",
                                    "content_hash": "sha256:" + "9" * 64}],
        revision=R2,
    )
    code_graph.describe_code(db, project_id=PID, stale=["src/old.py"], revision=R)
    old = db.query(CodeNode).filter_by(project_id=PID, path="src/old.py").one()
    assert not old.fresh and old.revision == R2
    assert stack_svc.project_head_sha(db, PID) == R


def test_directory_nodes_without_content_do_not_unpin_the_map(db):
    _graph(db, R, R)
    code_graph.describe_code(db, project_id=PID, nodes=[{"path": "src", "kind": "module"}])
    d = db.query(CodeNode).filter_by(project_id=PID, path="src").one()
    assert not d.content_hash and not d.revision
    assert stack_svc.project_head_sha(db, PID) == R


# GRPH-1845: a non-producer describe from a branch must not move the map's revision.
P = "gban-codemap/test"


def _file(path, h="sha256:" + "1" * 64):
    return {"path": path, "kind": "file", "content_hash": h, "summary": "s"}


def _rev(db, path):
    return db.query(CodeNode).filter_by(project_id=PID, path=path).one()


def test_non_producer_describe_keeps_producer_revision_and_head(db):
    nodes = [_file(f"src/f{i}.py", "sha256:" + f"{i:064x}") for i in range(5)]
    code_graph.describe_code(db, project_id=PID, nodes=nodes, revision=R, producer=P)
    other = _file("src/f0.py", "sha256:" + "f" * 64)
    other["summary"] = "branch summary"
    r = code_graph.describe_code(db, project_id=PID, nodes=[other, _file("src/f1.py", "sha256:" + "e" * 64)], revision=R2)
    assert r["kept_revision"] == ["src/f0.py", "src/f1.py"]
    n = _rev(db, "src/f0.py")
    assert n.revision == R and n.content_hash == "sha256:" + f"{0:064x}"
    assert n.summary == "branch summary"
    assert stack_svc.project_head_sha(db, PID) == R


def test_non_producer_can_create_unstamped_and_describe_symbols(db):
    code_graph.describe_code(db, project_id=PID, nodes=[_file("src/a.py")], revision=R, producer=P)
    r = code_graph.describe_code(
        db, project_id=PID, revision=R,
        nodes=[_file("src/new.py"), {"path": "src/a.py::fn", "kind": "symbol"}])
    assert r["kept_revision"] == []
    assert _rev(db, "src/new.py").revision == R
    assert _rev(db, "src/a.py::fn")


def test_producer_batch_always_wins(db):
    code_graph.describe_code(db, project_id=PID, nodes=[_file("src/a.py")], revision=R, producer=P)
    code_graph.describe_code(db, project_id=PID, nodes=[_file("src/a.py")], revision=R2, producer=P)
    assert _rev(db, "src/a.py").revision == R2


def test_batches_without_producer_behave_as_before_on_unstamped_nodes(db):
    code_graph.describe_code(db, project_id=PID, nodes=[_file("src/a.py")], revision=R)
    r = code_graph.describe_code(db, project_id=PID, nodes=[_file("src/a.py", "sha256:" + "2" * 64)], revision=R2)
    assert r["kept_revision"] == []
    assert _rev(db, "src/a.py").revision == R2


def test_reproduced_case_head_stays_at_producer_revision(db):
    # 1975 producer nodes at A; a fleet child describes 2 files from its branch at B, one
    # stamped by the producer and one new on the branch. The head stays A.
    nodes = [_file(f"src/m{i}.py", "sha256:" + f"{i:064x}") for i in range(1975)]
    code_graph.describe_code(db, project_id=PID, nodes=nodes, revision=R, producer=P)
    code_graph.describe_code(
        db, project_id=PID, revision=R2,
        nodes=[_file("src/m0.py", "sha256:" + "f" * 64), _file("web/LineBadges.tsx")])
    assert _rev(db, "src/m0.py").revision == R
    assert stack_svc.project_head_sha(db, PID) == R


# GRPH-2174: the head is the code map's own revision, so a map whose producer stopped froze
# with its stack record at the same sha and read "current" forever. Commits the box has
# seen land on the default branch, and the age of the last refresh, now say otherwise.
from datetime import timedelta  # noqa: E402

from app.models import Item  # noqa: E402
from app.services import items as items_svc  # noqa: E402
from app.services.fleet import MERGE_RECEIPT_PREFIX  # noqa: E402

NEWER = "d" * 40


def _landed(db, commit, *, at, receipt="merge", branch="main"):
    it = items_svc.create_item(db, project_id=PID, title=f"landed {commit[:6]}")
    if receipt == "merge":
        ev = {"kind": "url", "url": "https://github.com/o/r/pull/1", "commit": commit,
              "detail": f"{MERGE_RECEIPT_PREFIX} as {commit[:12]}"}
    else:
        ev = {"kind": "attestation", "adapter": "github-actions", "commit": commit,
              "branch": branch, "predicates": [{"name": "suite_green", "passed": True}],
              "detail": "ci"}
    row = db.get(Item, it.id)
    row.status = "done"
    row.evidence = [ev]
    row.updated_at = at
    db.commit()
    return row


def _stack_mapping(db, now=None):
    record, unreadable = stack_svc._load_app_record(db, PID)
    return stack_svc.mapping_for(db, PID, record, unreadable, now=now)


def test_newer_merged_commit_reads_behind_naming_it_never_current(db):
    _graph(db, R, R)
    _topology(db, R)
    _landed(db, NEWER, at=datetime.now(timezone.utc) + timedelta(hours=1))
    for m in (_mapping(db), _stack_mapping(db)):
        assert m["head"]["state"] == "behind"
        assert m["head"]["commit"] == NEWER
        assert m["head"]["commit_source"] == "merge_receipt"
        assert m["head"]["refresh_age_seconds"] is not None
        assert m["state"] == "stale" != "mapped"
        assert m["head_sha"] == NEWER and m["mapped_sha"] == R


def test_newer_ci_attestation_on_base_branch_reads_behind(db):
    _graph(db, R)
    _topology(db, R)
    _landed(db, NEWER, at=datetime.now(timezone.utc) + timedelta(hours=1),
            receipt="attestation", branch="main")
    m = _mapping(db)
    assert m["head"]["state"] == "behind"
    assert m["head"]["commit_source"] == "ci_attestation"
    assert m["state"] == "stale"


def test_attestation_on_a_feature_branch_is_not_a_default_branch_commit(db):
    _graph(db, R)
    _topology(db, R)
    _landed(db, NEWER, at=datetime.now(timezone.utc) + timedelta(hours=1),
            receipt="attestation", branch="gb/feature")
    m = _mapping(db)
    assert m["head"]["state"] == "current"
    assert m["state"] == "mapped"


def test_stale_refresh_with_no_newer_commit_is_unconfirmed_with_its_age(db, monkeypatch):
    _graph(db, R, R)
    _topology(db, R)
    later = datetime.now(timezone.utc) + timedelta(hours=49)
    stack = _stack_mapping(db, now=later)
    monkeypatch.setattr(stack_svc, "_utcnow", lambda: later)  # the scan path's clock
    for m in (stack, _mapping(db)):
        assert m["head"]["state"] == "unconfirmed"
        assert m["head"]["refresh_age_seconds"] >= 48 * 3600
        assert m["head"]["refreshed_at"]
        assert m["state"] == "freshness_unknown" != "mapped"


def test_refresh_inside_window_at_newest_known_commit_is_current(db):
    _graph(db, R, R)
    _topology(db, R)
    # The newest known commit is the map's own revision: nothing newer.
    _landed(db, R, at=datetime.now(timezone.utc) + timedelta(hours=1))
    m = _stack_mapping(db, now=datetime.now(timezone.utc) + timedelta(hours=47))
    assert m["head"]["state"] == "current"
    assert m["head"]["commit"] is None
    assert m["state"] == "mapped"


def test_commit_seen_before_the_last_refresh_does_not_read_behind(db):
    _landed(db, NEWER, at=datetime.now(timezone.utc) - timedelta(hours=1))
    _graph(db, R)
    _topology(db, R)
    assert _mapping(db)["head"]["state"] == "current"


def test_unknown_head_has_unknown_head_state(db):
    _graph(db, R, R2)
    _topology(db, R)
    m = _mapping(db)
    assert m["head"]["state"] == "unknown"
    assert m["state"] == "freshness_unknown"

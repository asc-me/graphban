"""The publication push (GRPH-1764). A failure leaves the ledger and the last commit.

These tests drive the callers — turning publishing on, approving a PRD, saving a
preamble, accepting constraints, pulling rules, promoting a lesson, and the sync
this box already runs — and a local bare repo. Nothing here reaches a network.
"""
import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from app.db import SessionLocal
from app.hashing import content_hash
from app.models import (
    DesignSet, Document, DocumentChunk, MemoryShard, Organization, OrgRuleVersion, Prd,
    PrdVersion, Project, RuleDecisionPull, RuleToggle, SyncLink, SyncProject, SyncStorageConfig,
)
from app.services import code_sync, design_sets, memory, prds as prd_svc
from app.services import publication_push, sync_storage
from app.services.sync_storage import SINGLETON_ID
from tests.prd_approve import approve

SECRET = "ghp_s3cr3t-token-bytes-0123456789"
BODY = (
    "# Spec\n\n"
    "## Problem\n\nNothing checks delivery.\n\n"
    "## Baseline\n\nFreeze the spec at approval.\n\n"
    "## Judging\n\nClassify each completed item against the goal.\n\n"
    "## Close report\n\nDelivered vs original intent.\n\n"
    "## Acceptance\n\n"
    "- Baseline: built as the section says.\n"
    "- Judging: built as the section says.\n"
    "- Close report: built as the section says.\n"
)
_STAMP = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def _session():
    return SessionLocal()


def _git(cwd, *args, check=True, env=None):
    merged = os.environ.copy()
    merged["GIT_TERMINAL_PROMPT"] = "0"
    merged.pop("GIT_ASKPASS", None)
    merged.pop("SSH_ASKPASS", None)
    if env:
        merged.update(env)
    cmd = ["git", "-c", "credential.helper=", "-c", "core.autocrlf=false"]
    if cwd is not None:
        cmd = ["git", "-C", str(cwd), "-c", "credential.helper=", "-c", "core.autocrlf=false"]
    cmd.extend(args)
    proc = subprocess.run(cmd, capture_output=True, text=True, env=merged, check=False)
    if check and proc.returncode != 0:
        raise AssertionError(f"{cmd}\n{proc.stderr}\n{proc.stdout}")
    return proc


def _rev(repo, branch):
    proc = _git(repo, "rev-parse", branch, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _count(repo, branch):
    proc = _git(repo, "rev-list", "--count", branch, check=False)
    if proc.returncode != 0:
        return 0
    return int(proc.stdout.strip() or "0")


def _show(repo, branch, path):
    proc = _git(repo, "show", f"{branch}:{path}", check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


def _log(repo, branch, fmt):
    return _git(repo, "log", "-1", f"--format={fmt}", branch).stdout.strip()


def _project(db):
    if db.get(Project, "pub") is None:
        db.add(Project(id="pub", name="Pub", tag="PUB"))
        db.commit()


def _rules(db, version="ver-ledger"):
    _project(db)
    if db.get(Organization, "org_1") is None:
        db.add(Organization(id="org_1", name="Acme"))
        db.flush()
    pull = db.get(RuleDecisionPull, "instance")
    if pull is None:
        db.add(RuleDecisionPull(
            id="instance", org_id="org_1", applied_version=version,
            applied_at=_STAMP, profile="std", profile_version="3"))
    else:
        pull.applied_version = version
        pull.org_id = "org_1"
        pull.applied_at = _STAMP
    orgv = db.get(OrgRuleVersion, "org_1")
    if orgv is None:
        db.add(OrgRuleVersion(org_id="org_1", version=version, changed_at=_STAMP))
    else:
        orgv.version = version
        orgv.changed_at = _STAMP
    existing = db.scalars(
        select(RuleToggle).where(RuleToggle.org_id == "org_1", RuleToggle.rule_id == "a")).first()
    if existing is None:
        db.add(RuleToggle(rule_id="a", org_id="org_1", on=True, params={"n": 1}, locked=True))
    db.commit()


def _baseline(db, body="BASELINE-STAYS\n"):
    _project(db)
    if db.get(Prd, "prd_ok") is None:
        db.add(Prd(id="prd_ok", project_id="pub", number=1, title="Ok", status="approved",
                   version="v1.0", body="DRAFT-NOT-THE-BASELINE"))
        db.flush()
        db.add(PrdVersion(prd_id="prd_ok", version="v1.0", body=body, is_baseline=True))
        db.commit()


def _baseline_body(db):
    row = db.scalars(select(PrdVersion).where(
        PrdVersion.prd_id == "prd_ok", PrdVersion.is_baseline.is_(True))).first()
    return row.body


def _seed_main(repo: Path) -> str:
    _git(None, "init", "--bare", "-q", "-b", "main", str(repo))
    seed = repo.parent / "seed-main"
    _git(None, "init", "-q", "-b", "main", str(seed))
    (seed / "README").write_text("mainline\n")
    _git(seed, "add", "README")
    ident = {
        "GIT_AUTHOR_NAME": "seeder", "GIT_AUTHOR_EMAIL": "seeder@example",
        "GIT_COMMITTER_NAME": "seeder", "GIT_COMMITTER_EMAIL": "seeder@example",
    }
    _git(seed, "commit", "-q", "-m", "main", env=ident)
    _git(seed, "remote", "add", "origin", str(repo))
    _git(seed, "push", "-q", "origin", "HEAD:refs/heads/main")
    return _rev(repo, "main")


def _arm(db, tmp_path, *, with_main=False):
    _rules(db)
    repo = tmp_path / "repo"
    main_sha = ""
    if with_main:
        main_sha = _seed_main(repo)
    else:
        repo.mkdir()
    cred = tmp_path / "deploy-key"
    cred.write_text(SECRET + "\n")
    sync_storage.save_local(db, path=str(repo), branch="policy")
    sync_storage.save_credential(db, path=str(cred))
    fact = sync_storage.set_publishing(db, enabled=True)
    assert fact["push"]["result"] == "published", fact["push"]
    return repo, cred, fact["push"], main_sha


def _watch(monkeypatch):
    calls = []
    real = publication_push.push

    def wrapped(db):
        out = real(db)
        calls.append(out["result"])
        return out

    monkeypatch.setattr(publication_push, "push", wrapped)
    return calls


def _forbid_git(monkeypatch):
    runs = []

    def wrapped(cwd, env, *args):
        runs.append(args)
        raise AssertionError(f"git ran: {args}")

    monkeypatch.setattr(publication_push, "_run", wrapped)
    return runs


def _foreign(repo: Path, updates: dict):
    work = repo.parent / "foreign"
    if work.exists():
        shutil.rmtree(work)
    _git(None, "clone", "-q", "-b", "policy", str(repo), str(work))
    for rel, text in updates.items():
        dest = work / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(text.encode("utf-8"))
    _git(work, "add", "--all")
    ident = {
        "GIT_AUTHOR_NAME": "other person", "GIT_AUTHOR_EMAIL": "other@example",
        "GIT_COMMITTER_NAME": "other person", "GIT_COMMITTER_EMAIL": "other@example",
    }
    _git(work, "commit", "-q", "-m", "someone else", env=ident)
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/policy")


def _spec_row(db, body="Ship the spec.\n"):
    _project(db)
    if db.get(SyncProject, "pub") is None:
        db.add(SyncProject(local_project_id="pub"))
    if db.get(Prd, "prd_ok") is None:
        db.add(Prd(id="prd_ok", project_id="pub", number=1, title="Ok", status="approved",
                   version="v1.0", body="DRAFT"))
        db.flush()
    if db.scalars(select(PrdVersion).where(
            PrdVersion.prd_id == "prd_ok", PrdVersion.is_baseline.is_(True))).first() is None:
        db.add(PrdVersion(prd_id="prd_ok", version="v1.0", body=body, is_baseline=True))
    db.commit()


def test_turning_publishing_on_commits_only_the_named_branch(tmp_path):
    db = _session()
    try:
        repo, _cred, pushed, main_sha = _arm(db, tmp_path, with_main=True)
        assert main_sha and _rev(repo, "main") == main_sha
        assert _show(repo, "main", "rules/decisions.json") is None
        assert _show(repo, "policy", "rules/decisions.json")
        assert _count(repo, "policy") == 1
        ident = db.get(SyncLink, "instance").instance_id
        assert ident and _log(repo, "policy", "%cn") == ident
        assert _log(repo, "policy", "%ce") == f"{ident}@deployment"
        manifest = _show(repo, "policy", "manifest.json")
        assert _log(repo, "policy", "%s") == f"Publish {content_hash(manifest)}"
        body = _log(repo, "policy", "%b")
        assert "decisions " in body and "sha256:" in body
        assert pushed["commit"] == _rev(repo, "policy")
        assert pushed["branch"] == "policy"
        again = publication_push.push(db)
        sync_storage.record_push(db, again)
        assert again["result"] == "already_published"
        assert again["commit"] == pushed["commit"]
        assert _count(repo, "policy") == 1
        assert _rev(repo, "main") == main_sha
    finally:
        db.close()


def test_an_owned_rule_version_publishes_and_a_foreign_version_does_not(tmp_path):
    db = _session()
    try:
        repo, _cred, pushed, _main = _arm(db, tmp_path)
        first = pushed["commit"]
        raw = _show(repo, "policy", "rules/decisions.json")
        doc = json.loads(raw)
        doc["version"] = "ver-other"
        _foreign(repo, {"rules/decisions.json": json.dumps(
            doc, sort_keys=True, separators=(",", ":")) + "\n"})
        held = _show(repo, "policy", "rules/decisions.json")
        tip = _rev(repo, "policy")
        blocked = publication_push.push(db)
        assert blocked["result"] == "version_differs", blocked
        assert "remote_version=ver-other" in blocked["reason"]
        assert "render_version=ver-ledger" in blocked["reason"]
        assert "commit" not in blocked
        assert _show(repo, "policy", "rules/decisions.json") == held
        assert _rev(repo, "policy") == tip
        sync_storage.record_push(db, blocked)
        assert db.get(SyncStorageConfig, SINGLETON_ID).published_commit == first

        # The foreign commit stays on the remote until the branch is put back on
        # the commit this deployment wrote. The next version is then ours to publish.
        _git(repo, "update-ref", "refs/heads/policy", first)
        assert json.loads(_show(repo, "policy", "rules/decisions.json"))["version"] == "ver-ledger"
        pull = db.get(RuleDecisionPull, "instance")
        pull.applied_version = "ver-2"
        orgv = db.get(OrgRuleVersion, "org_1")
        orgv.version = "ver-2"
        orgv.changed_at = datetime(2026, 2, 2, 3, 4, 5, tzinfo=timezone.utc)
        db.commit()
        moved = publication_push.push(db)
        assert moved["result"] == "published", moved
        assert _count(repo, "policy") == 2
        assert _rev(repo, "policy^") == first
        assert json.loads(_show(repo, "policy", "rules/decisions.json"))["version"] == "ver-2"
    finally:
        db.close()


def test_a_remote_file_this_deployment_cannot_reproduce_stays(tmp_path):
    db = _session()
    try:
        repo, _cred, pushed, _main = _arm(db, tmp_path)
        raw = _show(repo, "policy", "rules/decisions.json")
        doc = json.loads(raw)
        doc["changed_at"] = "1999-01-01T00:00:00+00:00"
        rewritten = json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n"
        _foreign(repo, {"rules/decisions.json": rewritten})
        tip = _rev(repo, "policy")
        out = publication_push.push(db)
        assert out["result"] == "remote_changed", out
        assert out["reason"].startswith("rules/decisions.json ")
        assert "remote=sha256:" in out["reason"] and "render=sha256:" in out["reason"]
        assert "commit" not in out
        assert _show(repo, "policy", "rules/decisions.json") == rewritten
        assert _rev(repo, "policy") == tip
        sync_storage.record_push(db, out)
        assert db.get(SyncStorageConfig, SINGLETON_ID).published_commit == pushed["commit"]

        _git(repo, "update-ref", "refs/heads/policy", pushed["commit"])
        _foreign(repo, {"notes/extra.md": "not ours\n"})
        tip = _rev(repo, "policy")
        extra = publication_push.push(db)
        assert extra["result"] == "remote_changed", extra
        assert extra["reason"].startswith("notes/extra.md ")
        assert "render=absent" in extra["reason"]
        assert _show(repo, "policy", "notes/extra.md") == "not ours\n"
        assert _rev(repo, "policy") == tip
    finally:
        db.close()


def test_a_remote_file_changed_only_in_line_endings_stays(tmp_path):
    """CR LF is a change. A text-mode read would fold it into LF and replace the file."""
    db = _session()
    try:
        repo, _cred, _pushed, _main = _arm(db, tmp_path)
        _spec_row(db, body=BODY)
        first = publication_push.push(db)
        assert first["result"] == "published", first
        spec = "projects/pub/specs/prd_ok.md"
        raw = _show(repo, "policy", spec)
        assert raw.count("\n") > 2 and "\r" not in raw
        ours = "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
        internal = raw.replace("\n", "\r\n")
        trailing = raw.rstrip("\n") + "\r\n"
        for label, text in (("internal", internal), ("trailing", trailing)):
            _git(repo, "update-ref", "refs/heads/policy", first["commit"])
            _foreign(repo, {spec: text})
            tip = _rev(repo, "policy")
            out = publication_push.push(db)
            assert out["result"] == "remote_changed", (label, out)
            assert "commit" not in out
            remote = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
            assert out["reason"] == f"{spec} remote={remote} last={ours} render={ours}", (label, out)
            assert _rev(repo, "policy") == tip
            blob = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "blob", f"{tip}:{spec}"],
                capture_output=True, check=True).stdout
            assert blob == text.encode("utf-8")
    finally:
        db.close()


def test_a_non_fast_forward_is_remote_changed_and_does_not_force(tmp_path, monkeypatch):
    db = _session()
    try:
        repo, _cred, pushed, _main = _arm(db, tmp_path)
        pull = db.get(RuleDecisionPull, "instance")
        pull.applied_version = "ver-2"
        db.get(OrgRuleVersion, "org_1").version = "ver-2"
        db.commit()
        real = publication_push._run
        seen = []

        def wrapped(cwd, env, *args):
            if args and args[0] == "push":
                seen.append(args)
                return subprocess.CompletedProcess(
                    args, 1, "",
                    " ! [rejected] policy -> policy (non-fast-forward)\n"
                    "error: failed to push some refs to the remote")
            return real(cwd, env, *args)

        monkeypatch.setattr(publication_push, "_run", wrapped)
        out = publication_push.push(db)
        assert out["result"] == "remote_changed", out
        assert "commit" not in out
        assert seen and "--force" not in seen[0] and "--force-with-lease" not in seen[0]
        assert _rev(repo, "policy") == pushed["commit"]
        assert _count(repo, "policy") == 1
    finally:
        db.close()


def test_nothing_earned_does_not_read_a_missing_credential_or_fetch(tmp_path, monkeypatch):
    db = _session()
    try:
        repo = tmp_path / "repo"
        repo.mkdir()
        missing = tmp_path / "no-such-key"
        sync_storage.save_local(db, path=str(repo), branch="policy")
        sync_storage.save_credential(db, path=str(missing))
        runs = _forbid_git(monkeypatch)
        fact = sync_storage.set_publishing(db, enabled=True)
        assert fact["push"]["result"] == "nothing_earned", fact["push"]
        assert runs == []
        assert str(missing) not in str(fact["push"])
        assert not (repo / "HEAD").exists()
    finally:
        db.close()


def test_unreadable_credential_does_not_fetch_and_leaves_the_baseline(tmp_path, monkeypatch):
    db = _session()
    try:
        _rules(db)
        _baseline(db)
        before = _baseline_body(db)
        repo = tmp_path / "repo"
        repo.mkdir()
        missing = tmp_path / "no-such-key"
        sync_storage.save_local(db, path=str(repo), branch="policy")
        sync_storage.save_credential(db, path=str(missing))
        row = db.get(SyncStorageConfig, SINGLETON_ID)
        row.rule_pull_state = "unknown"
        row.rule_pull_reason = "connection reset by peer"
        db.commit()
        runs = _forbid_git(monkeypatch)
        fact = sync_storage.set_publishing(db, enabled=True)
        assert fact["push"]["result"] == "no_credential", fact["push"]
        assert fact["push"]["reason"] == "the credential file cannot be read"
        assert str(missing) not in str(fact) and SECRET not in str(fact["push"])
        assert runs == []
        assert not (repo / "HEAD").exists()
        assert _baseline_body(db) == before
        shown = sync_storage.publication_fact(db, box_admin=True)
        assert shown["last"]["result"] == "no_credential"
        assert str(missing) not in shown["last"]["reason"]
        assert SECRET not in shown["last"]["reason"]
        assert shown["last_published"] is None
    finally:
        db.close()


def test_a_failed_fetch_is_unknown_and_an_auth_reject_is_rejected(tmp_path, monkeypatch):
    db = _session()
    try:
        _rules(db)
        cred = tmp_path / "deploy-key"
        cred.write_text(SECRET + "\n")
        row = sync_storage.get_config(db)
        row.destination_source = "org"
        row.received_url = "https://example.invalid/policy.git"
        row.received_branch = "policy"
        row.credential_mode = "file"
        row.credential_path = str(cred)
        row.publish_enabled = True
        db.commit()

        def fail_fetch(stderr):
            real = publication_push._run

            def wrapped(cwd, env, *args):
                if args and args[0] == "fetch":
                    leaked = f"{stderr} path {cred} token {SECRET}"
                    return subprocess.CompletedProcess(args, 128, "", leaked)
                return real(cwd, env, *args)

            monkeypatch.setattr(publication_push, "_run", wrapped)

        fail_fetch("fatal: unable to access the remote: connection reset by peer")
        unknown = publication_push.push(db)
        sync_storage.record_push(db, unknown)
        assert unknown["result"] == "unknown", unknown
        assert "connection reset" in unknown["reason"]
        assert str(cred) not in unknown["reason"] and SECRET not in unknown["reason"]
        assert "commit" not in unknown

        fail_fetch("fatal: Authentication failed for 'https://example.invalid/policy.git'")
        rejected = publication_push.push(db)
        sync_storage.record_push(db, rejected)
        assert rejected["result"] == "rejected", rejected
        assert rejected["result"] != unknown["result"]
        assert str(cred) not in rejected["reason"] and SECRET not in rejected["reason"]
        assert "commit" not in rejected
        shown = sync_storage.publication_fact(db, box_admin=True)
        assert shown["last"]["result"] == "rejected"
        assert str(cred) not in shown["last"]["reason"] and SECRET not in shown["last"]["reason"]
        assert shown["credential"]["path"] == str(cred)
        assert shown["last_published"] is None
    finally:
        db.close()


def test_rules_unknown_names_the_reason_and_publishes_nothing(tmp_path, monkeypatch):
    db = _session()
    try:
        repo, _cred, pushed, _main = _arm(db, tmp_path)
        _spec_row(db)
        row = db.get(SyncStorageConfig, SINGLETON_ID)
        row.rule_pull_state = "unknown"
        row.rule_pull_reason = "connection reset by peer"
        db.commit()
        runs = []
        real = publication_push._run

        def wrapped(cwd, env, *args):
            runs.append(args)
            return real(cwd, env, *args)

        monkeypatch.setattr(publication_push, "_run", wrapped)
        out = publication_push.push(db)
        assert out["result"] == "rules_unknown", out
        assert out["reason"] == "connection reset by peer"
        assert runs == []
        assert _count(repo, "policy") == 1
        assert _rev(repo, "policy") == pushed["commit"]
        assert _show(repo, "policy", "projects/pub/specs/prd_ok.md") is None
        assert "ver-ledger" in _show(repo, "policy", "rules/decisions.json")
        sync_storage.record_push(db, out)
        assert db.get(SyncStorageConfig, SINGLETON_ID).published_commit == pushed["commit"]
    finally:
        db.close()


def test_a_render_failure_pushes_nothing(tmp_path, monkeypatch):
    db = _session()
    try:
        _project(db)
        db.add(SyncProject(local_project_id="pub"))
        _baseline(db)
        before = _baseline_body(db)
        doc = Document(
            id="doc_pre", project_id="pub", kind="preamble", title="Preamble",
            content_hash="sha256:" + "ab" * 32, version=1, governing=True, status="active")
        doc.chunks.append(DocumentChunk(
            project_id="pub", kind="preamble", ordinal=0, heading="", text="stored text",
            content_hash=content_hash("stored text"), extractor_version="t", governing=True))
        db.add(doc)
        db.commit()
        repo = tmp_path / "repo"
        repo.mkdir()
        cred = tmp_path / "deploy-key"
        cred.write_text(SECRET + "\n")
        sync_storage.save_local(db, path=str(repo), branch="policy")
        sync_storage.save_credential(db, path=str(cred))
        runs = _forbid_git(monkeypatch)
        fact = sync_storage.set_publishing(db, enabled=True)
        assert fact["push"]["result"] == "render_failed", fact["push"]
        assert "unreadable" in fact["push"]["reason"]
        assert runs == []
        assert not (repo / "HEAD").exists()
        assert _baseline_body(db) == before
        assert SECRET not in fact["push"]["reason"] and str(cred) not in fact["push"]["reason"]
    finally:
        db.close()


def test_approving_saving_accepting_and_promoting_each_push_once(tmp_path, monkeypatch):
    db = _session()
    try:
        repo, _cred, _pushed, _main = _arm(db, tmp_path)
        db.add(SyncProject(local_project_id="pub"))
        db.commit()
        calls = _watch(monkeypatch)

        prd = prd_svc.create_prd(db, title="Ship", project_id="pub", body=BODY)
        approved = approve(db, prd)
        assert approved.status == "approved"
        assert calls == ["published"]
        assert _show(repo, "policy", f"projects/pub/specs/{prd.id}.md")

        design_sets.put_preamble(db, "pub", "Stand here.\n", None, created_by="user:ada")
        assert calls == ["published", "published"]
        assert "Stand here." in _show(repo, "policy", "projects/pub/preamble.md")
        design_sets.put_preamble(db, "pub", "Stand here.\n", None, created_by="user:ada")
        assert calls[-1] == "already_published"

        db.add(DesignSet(
            id="DS-1", project_id="pub", prd_id=prd.id, status="open",
            constraints_body="Use the type.\n",
            constraints_hash=content_hash("Use the type.\n")))
        db.commit()
        design_sets.accept_set_constraints(db, "pub", "DS-1", "key:box", on_behalf_of="Ada")
        assert calls[-1] == "published"
        assert _show(repo, "policy", "projects/pub/constraints/DS-1.md")

        _mock_promote(monkeypatch)
        db.add(MemoryShard(
            id="m1", project_id="pub", text="Count the catch.", status="published", reach="project"))
        db.commit()
        wrote = memory.promote_org(
            db, "m1", override_reason=None, readable_project_ids={"pub"})
        assert wrote["wrote"] is True
        assert calls[-1] == "published"
        assert _show(repo, "policy", "lessons/m1.md")
        again = memory.promote_org(
            db, "m1", override_reason=None, readable_project_ids={"pub"})
        assert again["wrote"] is False
        assert calls[-1] == "published"  # the early return did not push
        assert _log(repo, "policy", "%cn") == db.get(SyncLink, "instance").instance_id
    finally:
        db.close()


def test_approving_while_publishing_is_off_does_not_push(monkeypatch):
    db = _session()
    try:
        _project(db)
        calls = _watch(monkeypatch)
        prd = prd_svc.create_prd(db, title="Ship", project_id="pub", body=BODY)
        approved = approve(db, prd)
        assert approved.status == "approved"
        assert calls == []
        assert db.get(SyncStorageConfig, SINGLETON_ID) is None
    finally:
        db.close()


def test_pulling_a_new_rule_version_pushes_once_and_a_repeat_does_not(tmp_path, monkeypatch):
    db = _session()
    try:
        repo, _cred, _pushed, _main = _arm(db, tmp_path)
        calls = _watch(monkeypatch)
        _http(monkeypatch, _record("v9"))
        out = code_sync.pull_rule_decisions(db, cloud_url="https://c.example", api_key="k")
        assert out["changed"] is True and out["version"] == "v9"
        assert calls == ["published"]
        assert json.loads(_show(repo, "policy", "rules/decisions.json"))["version"] == "v9"
        code_sync.pull_rule_decisions(db, cloud_url="https://c.example", api_key="k")
        assert calls == ["published"]
        row = db.get(SyncStorageConfig, SINGLETON_ID)
        assert row.rule_pull_state == "ok"
    finally:
        db.close()


def test_the_sync_pushes_once_and_a_failed_pull_publishes_no_spec(tmp_path, monkeypatch):
    db = _session()
    try:
        repo, _cred, pushed, _main = _arm(db, tmp_path)
        _spec_row(db)
        calls = _watch(monkeypatch)
        _quiet_tail(monkeypatch)

        def boom(*_a, **_k):
            raise code_sync.httpx.ConnectError("timed out talking to the console")

        monkeypatch.setattr(code_sync.httpx, "get", boom)
        out = code_sync._sync_tail(db, "https://c.example", "k")
        assert "ConnectError" in out["rules"]["error"]
        assert out["publication"]["result"] == "rules_unknown"
        assert "timed out talking to the console" in out["publication"]["reason"]
        assert calls == ["rules_unknown"]
        assert _show(repo, "policy", "projects/pub/specs/prd_ok.md") is None
        assert _rev(repo, "policy") == pushed["commit"]

        _http(monkeypatch, _record("v9"))
        pulled = code_sync.pull_rule_decisions(db, cloud_url="https://c.example", api_key="k")
        assert pulled["changed"] is True
        assert calls == ["rules_unknown", "published"]
        assert _show(repo, "policy", "projects/pub/specs/prd_ok.md")
        assert json.loads(_show(repo, "policy", "rules/decisions.json"))["version"] == "v9"
    finally:
        db.close()


def test_one_sync_of_a_new_rule_version_pushes_once(tmp_path, monkeypatch):
    db = _session()
    try:
        repo, _cred, _pushed, _main = _arm(db, tmp_path)
        calls = _watch(monkeypatch)
        _quiet_tail(monkeypatch)
        _http(monkeypatch, _record("v9"))
        out = code_sync._sync_tail(db, "https://c.example", "k")
        assert out["rules"]["changed"] is True
        assert calls == ["published"]
        assert out["publication"]["result"] == "published"
        assert json.loads(_show(repo, "policy", "rules/decisions.json"))["version"] == "v9"
        assert _count(repo, "policy") == 2
    finally:
        db.close()


def _record(version):
    return {
        "org_id": "org_cloud", "org_name": "Cloud", "version": version,
        "toggles": [{"rule_id": "a", "on": True, "locked": False, "params": None}],
        "changed_at": "2026-03-04T05:06:07+00:00",
    }


def _http(monkeypatch, record):
    class Resp:
        def __init__(self, body=None):
            self.status_code = 200
            self._b = body if body is not None else {}

        def json(self):
            return self._b

        def raise_for_status(self):
            return None

    monkeypatch.setattr(code_sync.httpx, "get", lambda *_a, **_k: Resp(record))
    monkeypatch.setattr(code_sync.httpx, "post", lambda *_a, **_k: Resp({}))


def _quiet_tail(monkeypatch):
    for name in (
        "_push_box_on_sync", "_publish_specs_on_sync", "_pull_specs_on_sync",
        "_sync_choice_on_sync", "_publish_digests_on_sync", "_push_people_on_sync",
        "_pull_triage_on_sync", "_pull_destination_on_sync",
    ):
        monkeypatch.setattr(code_sync, name, lambda *_a, **_k: None)


def _mock_promote(monkeypatch):
    monkeypatch.setattr(memory, "lesson_reload_viewer", lambda *_a, **_k: "pub")
    monkeypatch.setattr(memory, "published_cluster", lambda *_a, **_k: {"members": [], "scan": {}})
    monkeypatch.setattr(memory, "org_eligibility", lambda *_a, **_k: {"state": "eligible", "reason": ""})
    monkeypatch.setattr(memory, "_outcomes_for", lambda *_a, **_k: {})
    monkeypatch.setattr(memory, "origin_path_state", lambda *_a, **_k: None)
    monkeypatch.setattr(memory, "lesson_effectiveness", lambda *_a, **_k: {
        "trend": "steady", "caught_state": "unknown", "score": None, "drop_reasons": []})
    monkeypatch.setattr(memory, "_effectiveness_blocks_promote", lambda *_a, **_k: False)
    monkeypatch.setattr(memory, "get_lesson", lambda *_a, **_k: {"id": "m1"})


def _seen_on_fetch(monkeypatch):
    """Record the helper git resolves and the askpass it sees, at the fetch."""
    seen = {}
    real = publication_push._run

    def wrapped(cwd, env, *args):
        if args and args[0] == "fetch":
            got = real(cwd, env, "config", "--get-all", "credential.helper")
            helpers = got.stdout.splitlines() if got.returncode == 0 else []
            seen["helper"] = helpers[-1] if helpers else None
            seen["askpass"] = env.get("GIT_ASKPASS")
            seen["ssh_askpass"] = env.get("SSH_ASKPASS")
        return real(cwd, env, *args)

    monkeypatch.setattr(publication_push, "_run", wrapped)
    return seen


def _inherit_box_git(monkeypatch, tmp_path):
    inherited = f"store --file {tmp_path / 'box-git-credentials'}"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", inherited)
    monkeypatch.setenv("GIT_ASKPASS", "/box/askpass")
    monkeypatch.setenv("SSH_ASKPASS", "/box/ssh-askpass")
    return inherited


def test_git_mode_fetches_with_the_credential_the_box_git_already_has(tmp_path, monkeypatch):
    inherited = _inherit_box_git(monkeypatch, tmp_path)
    db = _session()
    try:
        _rules(db)
        repo = tmp_path / "repo"
        repo.mkdir()
        sync_storage.save_local(db, path=str(repo), branch="policy")
        sync_storage.save_credential(db, path="")
        assert sync_storage.get_config(db).credential_mode == sync_storage.CREDENTIAL_GIT
        seen = _seen_on_fetch(monkeypatch)
        fact = sync_storage.set_publishing(db, enabled=True)
        assert fact["push"]["result"] == "published", fact["push"]
        assert seen["helper"] == inherited
        assert seen["askpass"] == "/box/askpass"
        assert seen["ssh_askpass"] == "/box/ssh-askpass"
        assert _rev(repo, "policy") == fact["push"]["commit"]
    finally:
        db.close()


def test_file_mode_blanks_the_inherited_helper_and_askpass(tmp_path, monkeypatch):
    _inherit_box_git(monkeypatch, tmp_path)
    db = _session()
    try:
        _rules(db)
        repo = tmp_path / "repo"
        repo.mkdir()
        cred = tmp_path / "deploy-key"
        cred.write_text(SECRET + "\n")
        sync_storage.save_local(db, path=str(repo), branch="policy")
        sync_storage.save_credential(db, path=str(cred))
        seen = _seen_on_fetch(monkeypatch)
        fact = sync_storage.set_publishing(db, enabled=True)
        assert fact["push"]["result"] == "published", fact["push"]
        assert seen["helper"] == ""
        assert seen["askpass"] not in (None, "/box/askpass")
        assert seen["ssh_askpass"] is None
    finally:
        db.close()

"""P92 D1 (GRPH-1949): the structured-source parsers and the unread contract."""
from app.services import import_sources as S

WF = """
name: ci
on:
  pull_request:
    paths: ["backend/**"]
jobs:
  pg:
    runs-on: ubuntu-latest
    services:
      postgres: {image: "pgvector/pgvector:pg16"}
    steps:
      - run: pytest -q
"""
OWNERS = "# c\ndb/migrations @a\n*.md @a @b\nhttps://x.example/y @z\n"


def test_codeowners_area_gap_and_outside_repo():
    owners = OWNERS + "api/ @org/team-b\nweb/ @a\n"
    f, u = S.parse_codeowners(owners, "CODEOWNERS", commit="abc")
    props = [x["proposal"] for x in f if x["bucket"] == "proposed"]
    # One exclusive_areas CUSTOM rule per sole owner, never the library rule.
    assert [(p["kind"], p["primitive"], p["slug"], p["params"]) for p in props] == [
        ("new_rule", "exclusive_areas", "codeowners-a", {"paths": ["db/migrations", "web"]}),
        ("new_rule", "exclusive_areas", "codeowners-org-team-b", {"paths": ["api"]})]
    assert all(p["title"] and p["why"] for p in props)
    assert any(x["bucket"] == "gap" for x in f)
    assert u == [{"path": "CODEOWNERS:4", "reason": "outside this project's repo"}]


def test_workflow_proposes_turn_on_never_a_path_glob_and_bad_yaml_unread():
    f, u = S.parse_workflow(WF, ".github/workflows/ci.yml", commit="abc")
    props = [x["proposal"] for x in f if x["bucket"] == "proposed"]
    # One trigger directory (`backend/**`) is carried as the substring the gate matches.
    assert props == [{"kind": "turn_on", "rule_id": "build.engine_evidence",
                      "params": {"engine": "postgres", "path": "backend/"},
                      "why": props[0]["why"],
                      "citations": S._cite(".github/workflows/ci.yml", "abc")}]
    assert not [x for x in f if x["bucket"] == "gap"] and u == []
    # Trigger paths naming more than one directory, or no directory, stay a gap.
    for paths in ('["backend/**", "db/**"]', '["**/*.sql"]'):
        f, _ = S.parse_workflow(WF.replace('["backend/**"]', paths), "w.yml", commit="abc")
        props = [x["proposal"] for x in f if x["bucket"] == "proposed"]
        assert props[0]["params"] == {"engine": "postgres"}
        assert any(x["bucket"] == "gap" and x["label"] == "engine evidence paths" for x in f)
    f, u = S.parse_workflow("a: [", ".github/workflows/x.yml", commit="abc")
    assert f == [] and u and u[0]["path"] == ".github/workflows/x.yml"


def test_one_engine_proposal_across_jobs_and_files():
    two = WF + """  my:
    runs-on: ubuntu-latest
    services:
      mysql: {image: "mysql:8"}
    steps:
      - run: pytest
"""
    out = S.read_sources({".github/workflows/a.yml": two, ".github/workflows/b.yml": WF},
                         commit="abc")
    props = [x for x in out["findings"] if x["bucket"] == "proposed"]
    assert len(props) == 1 and props[0]["proposal"]["params"] == {"engine": "postgres",
                                                                  "path": "backend/"}
    assert any(x.get("label") == "engine evidence engine" and "mysql" in x["text"]
               for x in out["findings"])


def test_already_on_engine_rule_is_no_difference():
    out = S.read_sources({".github/workflows/ci.yml": WF}, commit="abc",
                         current={"build.engine_evidence": {"engine": "postgres", "_on": True}})
    assert not [x for x in out["findings"] if x["bucket"] == "proposed"]
    out = S.read_sources({".github/workflows/ci.yml": WF}, commit="abc",
                         current={"build.engine_evidence": {"engine": "mysql", "_on": True}})
    assert any(x.get("label") == "engine evidence engine" for x in out["findings"])
    # On with the same engine for another path: a gap naming both, never a changed path.
    out = S.read_sources({".github/workflows/ci.yml": WF}, commit="abc",
                         current={"build.engine_evidence": {"engine": "postgres", "_on": True,
                                                            "path": "alembic/versions/"}})
    gap = [x for x in out["findings"] if x.get("label") == "engine evidence paths"]
    assert not [x for x in out["findings"] if x["bucket"] == "proposed"]
    assert gap and "alembic/versions/" in gap[0]["text"] and "backend/" in gap[0]["text"]


FRESH_WF = """
on:
  pull_request:
    paths: ["db/**"]
jobs:
  postgres:
    runs-on: ubuntu-latest
    services:
      postgres: {image: "postgres:16"}
    steps:
      - run: pytest db/
"""


def test_fresh_project_proposes_against_no_platform_default(client, monkeypatch):
    """GRPH-1971. Clause 1: a project that has not set `build.engine_evidence` gets a filed
    proposal for `db/` on postgres, not a gap against the platform default's
    `alembic/versions/`. Clause 2: `.gitattributes` `gen/**` files a `build.generated_files`
    proposal carrying `gen/**` and nothing of the default list. Clause 3 (a project-set path
    still gaps) is `test_already_on_engine_rule_is_no_difference` and the tail of this test."""
    from app.db import SessionLocal
    from app.services import rule_pack as R
    from app.services import rule_proposals as RP
    from app.services import rule_toggles as T
    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id="build.engine_evidence", stage="build", title="Engine evidence", summary="s",
        enforcement="enforced", enforcer=R.Enforcer("graphban_source", "app/services/items.py"),
        default_on=True, default_params={"path": "alembic/versions/", "engine": "postgres"}))
    monkeypatch.setattr(RP, "_PRIMITIVE_OF",
                        {**RP._PRIMITIVE_OF, "build.engine_evidence": "evidence_required"})
    T.register(T.LibraryRule(
        id="build.generated_files", stage="build", title="Generated files", summary="s",
        enforcement="checked", enforcer=R.Enforcer("supervisor", "gbfleet until"),
        default_on=True, default_params={"paths": ["old/**"]}))
    monkeypatch.setattr(RP, "FILE_READER", lambda repo, path, commit: True)
    r = client.post("/api/auth/login", json={"email": "alex@ascme-labs.com", "password": "graphban"})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    pid = client.post("/api/projects", json={"name": "Fresh"}, headers=h).json()["id"]
    with SessionLocal() as db:
        assert T.resolve(db, S.ENGINE_RULE, pid)["params"]["source"] == "platform default"
        cur = S.current_params(db, pid)
    assert cur["build.generated_files"] == {} and "path" not in cur[S.ENGINE_RULE]
    body = S.read_sources({".github/workflows/ci.yml": FRESH_WF,
                           ".gitattributes": "gen/** linguist-generated=true\n"},
                          commit="abc123", current=cur)
    assert not [f for f in body["findings"] if f["bucket"] == "gap"]
    props = {f["proposal"]["rule_id"]: f["proposal"] for f in body["findings"]
             if f["bucket"] == "proposed"}
    assert props[S.ENGINE_RULE]["params"] == {"engine": "postgres", "path": "db/"}
    assert props["build.generated_files"]["params"] == {"paths": ["gen/**"]}
    body.pop("clean")
    rep = client.post(f"/api/projects/{pid}/rules/import-runs", json=body, headers=h)
    assert rep.status_code == 201, rep.text
    filed = {f["proposal"]["rule_id"]: f for f in rep.json()["findings"] if f.get("proposal")}
    eng, gen = filed[S.ENGINE_RULE], filed["build.generated_files"]
    assert not eng["refused"] and eng["proposal"]["params"] == {"engine": "postgres",
                                                                 "path": "db/"}
    assert eng["proposal"]["direction"] == "tighten" and not eng["proposal"]["loosens"]
    assert not gen["refused"] and gen["proposal"]["params"] == {"paths": ["gen/**"]}
    assert gen["proposal"]["loosens"] is True  # adopted alone, by a person
    # Clause 3: once the project sets its own path, the same CI is a gap, never a new path.
    with SessionLocal() as db:
        from app.models import User
        T.set_project_toggle(db, pid, S.ENGINE_RULE,
                             {"params": {"path": "alembic/versions/", "engine": "postgres"}},
                             actor=db.query(User).first(), reason="this project's own path")
        cur = S.current_params(db, pid)
    out = S.read_sources({".github/workflows/ci.yml": FRESH_WF}, commit="abc123", current=cur)
    assert not [f for f in out["findings"] if f["bucket"] == "proposed"]
    assert [f for f in out["findings"] if f.get("label") == "engine evidence paths"]


REMOTE = """
on: [pull_request]
jobs:
  shared:
    uses: other-org/ci/.github/workflows/test.yml@v2
  local:
    uses: ./.github/workflows/local.yml
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: other-org/actions/lint@main
      - run: make
"""


def test_cross_repo_workflow_paths_are_unread_not_dropped():
    _, u = S.parse_workflow(REMOTE, ".github/workflows/ci.yml", commit="abc")
    assert [x["path"] for x in u] == [
        ".github/workflows/ci.yml: jobs.shared uses other-org/ci/.github/workflows/test.yml@v2",
        ".github/workflows/ci.yml: jobs.build.steps[1] uses other-org/actions/lint@main"]
    assert all(x["reason"] == "outside this project's repo" for x in u)
    out = S.read_sources({".github/workflows/ci.yml": REMOTE}, commit="abc")
    assert out["clean"] is False


def test_generated_markers():
    f = S.parse_gitattributes("web/dist/** linguist-generated\n", ".gitattributes", commit="abc")
    assert f[0]["proposal"]["params"] == {"paths": ["web/dist/**"]}
    files = {"uv.lock": "x", "a.py": "# DO NOT EDIT\n", "b.py": "ok"}
    assert S.generated_paths(files) == ["a.py", "uv.lock"]


def test_unreadable_branch_protection_is_unread_not_clean(monkeypatch):
    class R:
        status_code = 403
    monkeypatch.setattr(S.httpx, "get", lambda *a, **k: R())
    data, un = S.fetch_branch_protection("o/r", "main", "tok")
    assert data is None and "admin:read" in un["reason"]
    out = S.read_sources({"CODEOWNERS": OWNERS}, commit="abc", protection_unread=un)
    assert out["clean"] is False and un in out["sources_unread"]


def test_protection_findings():
    data = {"required_pull_request_reviews": {"required_approving_review_count": 2},
            "required_status_checks": {"contexts": ["ci"]}}
    out = S.read_sources({".github/workflows/ci.yml": WF}, commit="abc", protection=data)
    kinds = {(f["bucket"], f.get("label")) for f in out["findings"]}
    assert ("external", "required reviews") in kinds and out["clean"]
    assert any(f.get("proposal", {}).get("rule_id") == "merge.done_predicates"
               for f in out["findings"])


def test_parsed_findings_file_through_the_pipeline(client, monkeypatch):
    """Generated-file path proposal: filed, flagged loosens, not batch-adoptable; a file absent
    at the commit is refused naming file and commit."""
    from app.services import rule_proposals as RP
    r = client.post("/api/auth/login", json={"email": "alex@ascme-labs.com", "password": "graphban"})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    pid = client.post("/api/projects", json={"name": "Rocket"}, headers=h).json()["id"]
    from app.services import rule_pack as R
    from app.services import rule_toggles as T
    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id="build.engine_evidence", stage="build", title="Engine evidence", summary="s",
        enforcement="enforced", enforcer=R.Enforcer("graphban_source", "app/services/items.py"),
        default_on=False, default_params={"path": "alembic/versions/", "engine": "postgres"}))
    monkeypatch.setattr(RP, "_PRIMITIVE_OF",
                        {**RP._PRIMITIVE_OF, "build.engine_evidence": "evidence_required"})
    T.register(T.LibraryRule(
        id="build.generated_files", stage="build", title="Generated files", summary="s",
        enforcement="checked", enforcer=R.Enforcer("supervisor", "gbfleet until"),
        default_on=True, default_params={"paths": ["old/**"]}))
    monkeypatch.setattr(RP, "FILE_READER", lambda repo, path, commit: path != "gone.md")
    body = S.read_sources({".gitattributes": "web/dist/** linguist-generated\n",
                           ".github/workflows/ci.yml": WF, "CODEOWNERS": OWNERS},
                          commit="abc123",
                          current={"build.generated_files": {"paths": ["old/**"]}})
    body["findings"].sort(key=lambda f: f["source"]["path"] != ".gitattributes")
    body["findings"].append({"bucket": "proposed", "stage": "Build", "quote": "q",
                             "source": {"path": "gone.md"},
                             "proposal": {"kind": "tighten", "rule_id": "build.generated_files",
                                          "params": {"paths": ["old/**", "z"]}, "why": "w",
                                          "citations": S._cite("gone.md", "abc123")}})
    body.pop("clean")
    rep = client.post(f"/api/projects/{pid}/rules/import-runs", json=body, headers=h)
    assert rep.status_code == 201, rep.text
    fs = rep.json()["findings"]
    by_rule = {(f.get("proposal") or {}).get("rule_id"): f for f in fs if f.get("proposal")}
    gone = next(f for f in fs if f["source"]["path"] == "gone.md")
    assert "gone.md" in gone["refused"] and "abc123" in gone["refused"]
    gen = next(f for f in fs if f["source"]["path"] == ".gitattributes")
    assert gen["proposal"]["loosens"] is True and not gen["refused"]
    # The workflow's turn_on and the CODEOWNERS custom rule FILE; neither is refused.
    eng = by_rule["build.engine_evidence"]
    assert not eng["refused"] and eng["proposal"]["direction"] == "tighten"
    assert eng["proposal"]["params"]["path"] == "backend/"
    area = by_rule["custom.codeowners-a"]
    assert not area["refused"] and area["proposal"]["params"] == {"paths": ["db/migrations"]}


def test_rescan_does_not_reproposed_path_covered_by_adopted_glob():
    """GRPH-2101. `gen/**` adopted: `gen/api_pb.py` is no difference; `vendor/x.py` still is."""
    files = {"gen/api_pb.py": "# Code generated by protoc. DO NOT EDIT.\n",
             ".gitattributes": "gen/** linguist-generated=true\n"}
    cur = {"build.generated_files": {"paths": ["gen/**"]}}
    body = S.read_sources(files, commit="abc123", current=cur)
    assert not [f for f in body["findings"]
                if f.get("proposal", {}).get("rule_id") == "build.generated_files"]
    files["vendor/x.py"] = "# Code generated by protoc. DO NOT EDIT.\n"
    files[".gitattributes"] += "vendor/x.py linguist-generated=true\n"
    body = S.read_sources(files, commit="abc123", current=cur)
    props = [f["proposal"] for f in body["findings"]
             if f.get("proposal", {}).get("rule_id") == "build.generated_files"]
    assert props and props[0]["params"] == {"paths": ["gen/**", "vendor/x.py"]}


# ---- GRPH-2414: the repo's existing agent and quality config ---------------------------------

CONFIG = {
    ".claude/settings.json": """{
  "permissions": {
    "allow": ["Bash(npm test:*)"],
    "deny": ["Bash(rm -rf:*)", "Read(.env)"]
  },
  "hooks": {
    "PreToolUse": [
      {"matcher": "Bash", "hooks": [{"type": "command", "command": "scripts/guard.sh"}]}
    ]
  }
}
""",
    ".cursor/rules/ts.mdc": "---\ndescription: TS style\nglobs: *.ts, src/**\n"
                            "alwaysApply: false\n---\nUse strict types.\n",
    ".cursor/rules/always.mdc": "---\nalwaysApply: true\n---\nBe brief.\n",
    ".cursor/hooks.json": '{\n  "version": 1,\n  "hooks": {\n    "afterFileEdit": [\n'
                          '      {"command": "./fmt.sh"}\n    ]\n  }\n}\n',
    ".pre-commit-config.yaml": "repos:\n  - repo: https://github.com/astral-sh/ruff-pre-commit\n"
                               "    rev: v0.6.0\n    hooks:\n      - id: ruff\n"
                               "      - id: ruff-format\n",
    ".husky/pre-push": "#!/usr/bin/env sh\n. \"$(dirname -- \"$0\")/_/husky.sh\"\n\nnpm test\n",
    "lefthook.yml": "pre-commit:\n  commands:\n    lint:\n      run: npx eslint {staged_files}\n",
    "commitlint.config.js":
        "module.exports = {\n  extends: ['@commitlint/config-conventional'],\n"
        "  rules: {\n    'type-enum': [2, 'always', ['feat', 'fix']],\n  },\n};\n",
    ".github/pull_request_template.md": "## Summary\n\n## Testing\n- [ ] tests added\n",
    ".codex/config.toml": 'approval_policy = "on-request"\n\n[mcp_servers.docs]\n'
                          'command = "docs-mcp"\n',
    ".claude/agents/reviewer.md": "",
    ".cursor/agents/planner.md": "",
}

PARSED = {  # path -> (label, the cited lines)
    ".claude/settings.json": [("Claude permissions: deny", "4-4"),
                              ("Claude permissions: allow", "3-3"),
                              ("Claude hook: PreToolUse", "7-8")],
    ".cursor/rules/ts.mdc": [("Cursor rule", "3-4")],
    ".cursor/rules/always.mdc": [("Cursor rule", "2-2")],
    ".cursor/hooks.json": [("Cursor hook: afterFileEdit", "4-5")],
    ".pre-commit-config.yaml": [("pre-commit hooks", "2-6")],
    ".husky/pre-push": [("husky pre-push", "4-4")],
    "lefthook.yml": [("lefthook pre-commit", "1-3")],
    "commitlint.config.js": [("commit messages", "2-4")],
    ".github/pull_request_template.md": [("PR template", "1-4")],
    ".codex/config.toml": [("Codex config", "1-3")],
    ".claude/agents/reviewer.md": [("Claude agents", "1-1")],
    ".cursor/agents/planner.md": [("Cursor agents", "1-1")],
}


def _by_path(findings):
    out: dict[str, list] = {}
    for f in findings:
        out.setdefault(f["source"]["path"], []).append(
            (f["label"], f["citations"][0]["ref"]["lines"]))
    return out


def test_each_config_parser_yields_findings_cited_to_file_and_lines():
    out = S.read_sources(CONFIG, commit="abc123", repo="o/r")
    assert out["sources_unread"] == [] and out["clean"]
    assert {s["path"] for s in out["sources_read"]} == set(CONFIG)
    got = _by_path(out["findings"])
    assert got == PARSED
    for f in out["findings"]:
        # The shape rules import files: external, cited at the run's commit with lines.
        assert f["bucket"] == "external" and f["stage"] in ("Build", "Merge", "Review")
        ref = f["citations"][0]["ref"]
        assert ref["commit"] == "abc123" and ref["path"] == f["source"]["path"]
        assert f["source"]["lines"] == ref["lines"]
        assert f["source"]["url"].startswith(f"https://github.com/o/r/blob/abc123/{ref['path']}#L")
        assert f["quote"] and f["text"]
    text = {f["label"]: f["text"] for f in out["findings"]}
    assert "Bash(rm -rf:*)" in text["Claude permissions: deny"]
    assert "scripts/guard.sh" in text["Claude hook: PreToolUse"]
    assert "ruff-format" in text["pre-commit hooks"]
    assert "npm test" in text["husky pre-push"]
    assert "@commitlint/config-conventional" in text["commit messages"]
    assert "type-enum" in text["commit messages"]
    rules = [f["text"] for f in out["findings"] if f["label"] == "Cursor rule"]
    assert any("every request" in t for t in rules) and any("*.ts, src/**" in t for t in rules)


UNREADABLE = {
    ".claude/settings.json": ('{"permissions": ', "could not parse JSON"),
    ".cursor/rules/x.mdc": ("---\nglobs: *.ts\nno close\n", "never closes"),
    ".cursor/hooks.json": ('{"version": 1}', "no `hooks` object"),
    ".pre-commit-config.yaml": ("repos: [", "could not parse"),
    "lefthook.yml": ("colors: false\n", "names no git hook"),
    "commitlint.config.js": ("module.exports = require('./shared');\n", "without running it"),
    ".codex/config.toml": ("[mcp_servers\n", "could not parse TOML"),
}


def test_a_config_file_a_parser_cannot_read_is_unread_with_its_reason_never_empty():
    out = S.read_sources({p: t for p, (t, _) in UNREADABLE.items()}, commit="abc")
    reasons = {u["path"]: u["reason"] for u in out["sources_unread"]}
    assert set(reasons) == set(UNREADABLE)
    for p, (_, why) in UNREADABLE.items():
        assert why in reasons[p], (p, reasons[p])
    assert not out["clean"] and out["findings"] == []
    # An unread file is never also counted as read.
    assert not {s["path"] for s in out["sources_read"]} & set(UNREADABLE)


def test_a_parser_that_returns_nothing_fails(monkeypatch):
    """Sabotage: a config parser silenced to return nothing must not read as a clean pass."""
    monkeypatch.setattr(S, "parse_pre_commit", lambda *a, **k: ([], []))
    out = S.read_sources(CONFIG, commit="abc123")
    assert _by_path(out["findings"]) != PARSED


def test_config_findings_record_on_an_import_run_as_external(client):
    """The CLI ships the files; the server's parsers read them and the run records each one."""
    r = client.post("/api/auth/login", json={"email": "alex@ascme-labs.com", "password": "graphban"})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    pid = client.post("/api/projects", json={"name": "Adopted"}, headers=h).json()["id"]
    files = {**CONFIG, ".cursor/hooks.json": "{not json"}
    rep = client.post(f"/api/projects/{pid}/rules/import-runs",
                      json={"commit": "abc123", "files": files}, headers=h)
    assert rep.status_code == 201, rep.text
    run = rep.json()
    labels = {f["label"] for f in run["findings"] if f["bucket"] == "external"}
    assert {"Claude hook: PreToolUse", "pre-commit hooks", "PR template"} <= labels
    assert not any(f["refused"] for f in run["findings"])
    assert any(u["path"] == ".cursor/hooks.json" for u in run["sources_unread"])
    assert not run["clean"]

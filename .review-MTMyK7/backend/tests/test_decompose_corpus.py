"""Decompose corpus (GRPH-2768).

Every file under ``fixtures/prds`` is one frozen approved baseline, written by
``gban prd export --corpus``. The first line records the baseline version. A
later revision of the PRD does not change the file. A file without that header
is a paste, and this test refuses it.

The dry-run uses the repository's own code graph: one file node per path
``git ls-files`` reports, with no embedding. Summaries are not in the repo, so
none are invented. ``check_corpus_file`` (GRPH-2769) is the checker. A failure
names the PRD, the section and the rule.

The dry-run's budget is CPU, not wall clock (GRPH-3215). The self-hosted CI
runners share a host with other runners and run ``pytest -n auto``, so a wall
clock there measures the neighbours: run 52152844174 took 120.8s for the ~15s
this takes alone. The process CPU the dry-run spends (decompose runs on threads
of this process) is divided by the CPU a fixed reference workload spends on the
same box, so a slower core moves both. Over ``CPU_BUDGET`` reference units the
failure names the slowest PRD. The wall clock stays only as a hang guard. A
green run writes its CPU, ratio and wall clock to stderr, where the CI log
keeps them: search a backend-sqlite log for ``corpus dry-run:``.

Sabotage: in ``decompose``, pass section bodies to ``propose_section_links``
without their acceptance clauses (the GRPH-2731 caller, ``link_texts``).
GRPH-P138 "Test" loses the link to "One harness roster" and rule 4 names that
section. These six baselines contain no gerund-subject edge, so dropping only
``_reference``'s subject branch leaves the dry-run green. The next decompose
bug adds a corpus file. It does not add another one-PRD test.
"""
from __future__ import annotations

import ast
import fnmatch
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from tests.decompose_rules import Finding, check_corpus_file

REPO = Path(__file__).resolve().parents[2]
CORPUS = Path(__file__).resolve().parent / "fixtures" / "prds"
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
PRDS_PY = REPO / "backend" / "app" / "services" / "prds.py"

# The same line `gban prd export --corpus` writes. The CLI package cannot be
# imported from this suite, so the literal is pinned here too.
_HEADER = re.compile(
    r"\A<!-- graphban-corpus (GRPH-P\d+) baseline (v\d+(?:\.\d+)*) -->\n\n(.*)\Z",
    re.DOTALL,
)

REQUIRED = (
    "GRPH-P104",
    "GRPH-P114",
    "GRPH-P122",
    "GRPH-P127",
    "GRPH-P134",
    "GRPH-P138",
    "GRPH-P151",
    "GRPH-P152",
    "GRPH-P155",
)

# GRPH-3215. The dry-run's process CPU over the reference workload's process CPU.
# Measured on a 32-core Linux box (2026-12-27): 793x and 799x alone (39s wall), 701x
# with 48 busy processes on its 32 cores (122.5s wall, which the old 120s wall-clock
# budget failed). 2000x is ~2.5x the green run, so a decompose that becomes three
# times slower fails here and a busy runner does not.
CPU_BUDGET = 2000.0
# A hang guard, not a speed check: a decompose job that never finishes.
HANG_S = 900.0


def _reference_work() -> None:
    """Fixed Python and SQLite work, the two things a decompose spends CPU on."""
    import sqlite3

    words = re.compile(r"[a-z]+")
    db = sqlite3.connect(":memory:")
    db.execute("create table t (id integer primary key, path text, n integer)")
    db.executemany("insert into t (path, n) values (?, ?)",
                   ((f"backend/app/services/m{i}.py", i % 97) for i in range(20000)))
    for n in range(0, 97, 3):
        db.execute("select count(*), max(path) from t where n = ?", (n,)).fetchone()
    db.close()
    seen: dict[str, int] = {}
    text = "the decompose places a section onto the files its clauses name " * 40
    for _ in range(300):
        for word in words.findall(text):
            seen[word] = seen.get(word, 0) + 1
    sorted(seen.items(), key=lambda kv: (-kv[1], kv[0]))


def reference_cpu_s() -> float:
    """CPU one reference workload costs on this box: the fastest of five.

    The fastest is the one the fewest neighbours disturbed; process CPU already
    leaves out the time this process was not running.
    """
    best = float("inf")
    for _ in range(5):
        started = time.process_time()
        _reference_work()
        best = min(best, time.process_time() - started)
    return best

# One-PRD decompose tests that already exist. A new file whose name matches
# ``test_decompose_.*p<digits>`` is the thing this corpus replaced.
_ONE_PRD = re.compile(r"test_decompose_.*p\d+", re.IGNORECASE)
_ONE_PRD_ALLOWED = frozenset({
    "test_decompose_clause_placement_p122.py",
    "test_decompose_p138.py",
})


class CorpusFileError(Exception):
    """The file is not an export. The message says what is wrong with it."""


def read_corpus(path: Path) -> tuple[str, str, str]:
    """``(prd_id, version, body)`` from one export. The body is the baseline, header removed.

    The header is not a section. Decompose reads the body the baseline carried.
    """
    text = path.read_text(encoding="utf-8")
    matched = _HEADER.fullmatch(text)
    if matched is None:
        raise CorpusFileError(
            f"{path.name} has no `gban prd export --corpus` header "
            "(<!-- graphban-corpus GRPH-Pnnn baseline vN -->). "
            "A pasted or partial copy is not a corpus file.")
    prd_id, version, body = matched.group(1), matched.group(2), matched.group(3)
    if path.stem != prd_id:
        raise CorpusFileError(
            f"{path.name} is named {path.stem} but the header records {prd_id}")
    if not body.strip():
        raise CorpusFileError(f"{path.name} has a header and an empty body")
    return prd_id, version, body


def corpus_files() -> list[Path]:
    """Every frozen PRD, and a refusal when one of the required six is absent."""
    if not CORPUS.is_dir():
        raise CorpusFileError(
            f"{CORPUS} does not exist; `gban prd export --corpus` writes it")
    found = sorted(p for p in CORPUS.glob("GRPH-P*.md") if p.is_file())
    have = {p.stem for p in found}
    missing = [prd_id for prd_id in REQUIRED if prd_id not in have]
    if missing:
        raise CorpusFileError(
            "corpus is missing "
            + ", ".join(missing)
            + "; write each with `gban prd export <id> --corpus`")
    return found


def _tracked_paths() -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z"],
        capture_output=True, check=True)
    return [raw.decode() for raw in proc.stdout.split(b"\0") if raw]


def seed_repo_graph(project_id: str) -> int:
    """File nodes for the checkout, embeddings left null.

    ``describe_code`` embeds every node. On this tree that is thousands of stub
    embeddings and it spends the corpus budget before decompose runs. Semantic
    search skips a null embedding, so the seed invents no touchpoint from a
    summary that was never written. Path existence is what the graph can say.
    """
    from sqlalchemy import delete

    from app.db import SessionLocal
    from app.models import CodeNode, utcnow

    now = utcnow()
    rows = [
        {
            "id": f"cn_c{i:05d}",
            "project_id": project_id,
            "path": path,
            "kind": "file",
            "name": Path(path).name,
            "lang": "",
            "summary": "",
            "content_hash": "",
            "revision": "",
            "producer": "",
            "fresh": True,
            "created_at": now,
            "updated_at": now,
        }
        for i, path in enumerate(_tracked_paths())
    ]
    db = SessionLocal()
    try:
        db.execute(delete(CodeNode).where(CodeNode.project_id == project_id))
        # SQLite's variable limit is 32766. One row is eleven columns, so a
        # single insert of the whole tree goes over it.
        for start in range(0, len(rows), 400):
            db.bulk_insert_mappings(CodeNode, rows[start:start + 400])
        db.commit()
    finally:
        db.close()
    return len(rows)


def _dry_run(client, auth, prd_key: str, corpus_id: str, deadline: float,
             slowest: tuple[str, float]) -> dict:
    """The decompose result, waiting out a ``pending`` reply.

    A pending reply carries ``proposals: []``. Handing that to the rules reports
    a clean pass for a decompose that has not finished.
    """
    response = client.post(f"/api/prds/{prd_key}/decompose", headers=auth)
    assert response.status_code == 200, response.text
    body = response.json()
    while body.get("pending") or body.get("status") == "running":
        if time.perf_counter() > deadline:
            name = slowest[0] or corpus_id
            pytest.fail(
                f"corpus dry-run passed the {HANG_S:.0f}s hang guard while "
                f"{corpus_id} was still running; slowest was {name} at {slowest[1]:.1f}s CPU")
        job = body.get("job")
        assert job, body
        time.sleep(0.25)
        response = client.get(
            f"/api/prds/{prd_key}/decompose/jobs/{job}", headers=auth)
        assert response.status_code == 200, response.text
        body = response.json()
    assert not body.get("pending"), body
    status = body.get("status")
    assert status not in {"failed", "lost"}, body
    proposals = body.get("proposals")
    assert isinstance(proposals, list) and proposals, (
        f"{prd_key} decompose returned no proposals, so the rules were not applied")
    return body


def test_a_file_without_the_export_header_is_refused(tmp_path):
    pasted = tmp_path / "GRPH-P104.md"
    pasted.write_text("## Problem\n\nA body with no version header.\n", encoding="utf-8")
    with pytest.raises(CorpusFileError, match="no `gban prd export --corpus` header"):
        read_corpus(pasted)


def test_a_header_without_a_body_is_refused(tmp_path):
    empty = tmp_path / "GRPH-P104.md"
    empty.write_text(
        "<!-- graphban-corpus GRPH-P104 baseline v1.1 -->\n\n\n", encoding="utf-8")
    with pytest.raises(CorpusFileError, match="empty body"):
        read_corpus(empty)


def test_a_version_the_header_cannot_record_is_refused(tmp_path):
    bad = tmp_path / "GRPH-P104.md"
    bad.write_text(
        "<!-- graphban-corpus GRPH-P104 baseline 1.1 -->\n\n## Problem\n\nx\n",
        encoding="utf-8")
    with pytest.raises(CorpusFileError, match="header"):
        read_corpus(bad)


def test_the_filename_must_be_the_prd_the_header_names(tmp_path):
    swapped = tmp_path / "GRPH-P104.md"
    swapped.write_text(
        "<!-- graphban-corpus GRPH-P138 baseline v1.0 -->\n\n## Problem\n\nx\n",
        encoding="utf-8")
    with pytest.raises(CorpusFileError, match="header records GRPH-P138"):
        read_corpus(swapped)


def test_a_rule_failure_names_the_prd_the_section_and_the_rule():
    finding = Finding("4", "Chat editing", "expected link is missing")
    line = f"GRPH-P138 {finding}"
    assert "GRPH-P138" in line
    assert "Chat editing" in line
    assert "rule 4" in line
    assert "defined_name" in line


def test_a_missing_result_is_unread_not_a_clean_pass(tmp_path):
    path = tmp_path / "GRPH-P104.md"
    path.write_text(
        "<!-- graphban-corpus GRPH-P104 baseline v1.1 -->\n\n## Problem\n\nx\n",
        encoding="utf-8")
    findings = check_corpus_file(path, {})
    assert findings and findings[0].rule == "unread"
    assert findings[0].rule != "stale_exception"


_CORPUS_GROWTH = re.compile(
    r"a decompose bug adds the PRD body to `backend/tests/fixtures/prds/` "
    r"and a rule if none catches it",
    re.IGNORECASE,
)


def _tracked(pathspec: str) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "--", pathspec],
        capture_output=True, text=True, check=True,
    )
    return [line for line in out.stdout.splitlines() if line]


def test_a_decompose_bug_grows_the_corpus_in_every_shipped_copy():
    """GRPH-2770. Every tracked graphban-prd skill says a decompose bug adds the
    PRD body and a rule if none catches it, and so does every doc that describes
    these tests.

    An empty doc list is not a pass. If nothing under ``docs/`` names the corpus,
    the sentence has nowhere to be read.
    """
    skills = [rel for rel in _tracked(".") if rel.endswith("graphban-prd/SKILL.md")]
    assert skills, "no graphban-prd skill is tracked"
    missing = [
        rel for rel in skills
        if _CORPUS_GROWTH.search((REPO / rel).read_text(encoding="utf-8")) is None
    ]
    described: list[str] = []
    for rel in _tracked("docs"):
        if not rel.endswith(".md"):
            continue
        text = (REPO / rel).read_text(encoding="utf-8")
        if "backend/tests/fixtures/prds/" not in text and "test_decompose_corpus" not in text:
            continue
        described.append(rel)
        if _CORPUS_GROWTH.search(text) is None:
            missing.append(rel)
    assert described, "no document under docs/ describes the decompose corpus tests"
    assert not missing, "missing the corpus-growth sentence: " + ", ".join(missing)


def test_no_new_one_prd_decompose_file():
    """A decompose bug adds a corpus file. It does not add another one-PRD test."""
    names = sorted(
        path.name for path in Path(__file__).resolve().parent.glob("test_decompose_*.py")
        if _ONE_PRD.search(path.name))
    extra = set(names) - _ONE_PRD_ALLOWED
    assert not extra, (
        "add a file under backend/tests/fixtures/prds/ instead of a new one-PRD "
        f"decompose test: {sorted(extra)}")


def _backend_patterns() -> list[str]:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for step in workflow["jobs"]["changes"]["steps"]:
        uses = step.get("uses") or ""
        if step.get("id") == "filter" or uses.startswith("dorny/paths-filter"):
            parsed = yaml.safe_load(step["with"]["filters"])
            patterns = parsed["backend"]
            assert isinstance(patterns, list) and patterns
            return [str(item) for item in patterns]
    raise AssertionError("ci.yml has no backend paths-filter")


def _glob_match(pattern: str, path: str) -> bool:
    """One dorny/paths-filter glob. ``**`` crosses directories; ``*`` does not."""
    pat = pattern.split("/")
    parts = path.split("/")

    def walk(i: int, j: int) -> bool:
        if i == len(pat):
            return j == len(parts)
        token = pat[i]
        if token == "**":
            return walk(i + 1, j) or (j < len(parts) and walk(i, j + 1))
        if j == len(parts):
            return False
        if fnmatch.fnmatchcase(parts[j], token):
            return walk(i + 1, j + 1)
        return False

    return walk(0, 0)


def _imported_app_modules(path: Path) -> set[str]:
    """Every ``app.*`` module ``path`` imports, including imports inside functions."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "app" or alias.name.startswith("app."):
                    found.add(alias.name)
            continue
        if not isinstance(node, ast.ImportFrom) or not isinstance(node.module, str):
            continue
        if node.module != "app" and not node.module.startswith("app."):
            continue
        found.add(node.module)
        for alias in node.names:
            if alias.name != "*":
                found.add(f"{node.module}.{alias.name}")
    return found


def _module_files(module: str) -> list[str]:
    relative = Path("backend") / Path(*module.split("."))
    return [relative.with_suffix(".py").as_posix(), (relative / "__init__.py").as_posix()]


def test_the_backend_filter_covers_decompose_and_the_corpus():
    """The corpus runs when ``prds.py``, anything it imports, or a corpus file changes.

    ``backend/**`` covers these today. The pin is the match, so a narrower filter
    that drops either path fails here instead of skipping the suite.
    """
    patterns = _backend_patterns()
    required = [
        "backend/app/services/prds.py",
        "backend/tests/fixtures/prds/GRPH-P138.md",
    ]
    for path in required:
        assert any(_glob_match(pattern, path) for pattern in patterns), (
            f"{path} matches none of the backend paths-filter globs")
    uncovered: list[str] = []
    for module in sorted(_imported_app_modules(PRDS_PY)):
        existing = [path for path in _module_files(module) if (REPO / path).is_file()]
        if not existing:
            continue
        for path in existing:
            if not any(_glob_match(pattern, path) for pattern in patterns):
                uncovered.append(f"{module} -> {path}")
    assert not uncovered, (
        "decompose imports a module the backend paths-filter does not run: "
        + ", ".join(uncovered))


def _over_budget(units: float, cpu: float, ref: float, wall: float,
                 slowest: tuple[str, float], seed_s: float) -> str:
    return (
        f"corpus dry-run spent {cpu:.1f}s CPU = {units:.0f}x the reference workload "
        f"({ref * 1000:.0f}ms on this box), over the {CPU_BUDGET:.0f}x budget; "
        f"slowest was {slowest[0]} at {slowest[1]:.1f}s CPU (wall clock {wall:.1f}s"
        + (f", seeding the graph took {seed_s:.1f}s CPU" if seed_s else "")
        + ")"
    )


def test_every_corpus_prd_dry_runs_against_the_repo_graph(client, auth, capsys):
    loaded = []
    for path in corpus_files():
        prd_id, _version, body = read_corpus(path)
        loaded.append((prd_id, path, body))
    have = {prd_id for prd_id, _path, _body in loaded}
    missing = [prd_id for prd_id in REQUIRED if prd_id not in have]
    assert not missing, missing
    ref = reference_cpu_s()
    wall_started = time.perf_counter()
    started = time.process_time()
    deadline = wall_started + HANG_S
    slowest = ("", 0.0)
    seed_s = 0.0
    failures: list[str] = []
    seeded = False

    def over() -> str | None:
        cpu = time.process_time() - started
        if cpu / ref <= CPU_BUDGET:
            return None
        return _over_budget(cpu / ref, cpu, ref, time.perf_counter() - wall_started,
                            slowest, seed_s)

    for prd_id, path, body in loaded:
        one = time.process_time()
        created = client.post(
            "/api/prds",
            json={"title": prd_id, "body": body},
            headers=auth,
        )
        assert created.status_code == 201, created.text
        prd = created.json()
        if not seeded:
            seed_started = time.process_time()
            count = seed_repo_graph(prd["project_id"])
            seed_s = time.process_time() - seed_started
            assert count > 100, f"repo graph seeded {count} files; that is not this checkout"
            seeded = True
            one = time.process_time()
        result = _dry_run(client, auth, prd["id"], prd_id, deadline, slowest)
        for finding in check_corpus_file(path, result):
            failures.append(f"{prd_id} {finding}")
        elapsed = time.process_time() - one
        if elapsed > slowest[1]:
            slowest = (prd_id, elapsed)
        message = over()
        if message:
            pytest.fail(message)
    cpu = time.process_time() - started
    # A green run says how near the budget it is, in the log CI keeps. CI runs
    # `pytest -q -n auto`: a passing test's captured output is dropped, and an xdist
    # worker's stdout is not the terminal, so the line goes to stderr with capture off.
    with capsys.disabled():
        print(f"\ncorpus dry-run: {cpu:.1f}s CPU = {cpu / ref:.0f}x reference "
              f"({ref * 1000:.0f}ms), wall clock "
              f"{time.perf_counter() - wall_started:.1f}s, budget {CPU_BUDGET:.0f}x",
              file=sys.stderr, flush=True)
    message = over()
    assert message is None, message
    assert not failures, "\n".join(failures)


# GRPH-2886. What four pieces of GRPH-P136 were filed with. Every one of these is in the
# repo graph; the summaries are the words that brought in the files whose path says
# nothing about a machine or a harness.
_P136_NOISE = {
    "backend/alembic/versions/0014_code_refs.py": "code refs; bridge table",
    "backend/alembic/versions/0124_fleet_profile_mix.py": "profile mix per harness",
    "backend/alembic/versions/0133_harness_surfaces.py": "",
    "backend/alembic/versions/0136_tier_overrides.py": "tier overrides per harness",
    "backend/alembic/versions/0191_machines.py": "",
    "backend/alembic/versions/0243_machine_bridge_token.py": "",
    "backend/alembic/versions/0245_bench_requests.py": "bench requests to a machine",
    "backend/alembic/versions/0255_harness_model_inventory.py": "",
    "backend/app/providers/local_harness.py": "",
    "backend/app/routers/harness.py": "",
    "backend/app/routers/machines.py": "",
    "backend/app/services/code_graph.py": "code graph; bridge between areas",
    "backend/app/services/fleet_profiles.py": "profiles per harness",
    "backend/app/services/harness.py": "",
    "backend/app/services/harness_models.py": "",
    "backend/app/services/harness_rules.py": "",
    "backend/app/services/harness_surface.py": "",
    "backend/app/services/machines.py": "",
}


def test_p136_pieces_are_not_given_the_machine_and_harness_files(client, auth):
    """"A user API key is refused at install" is not the machines API (GRPH-2886).

    Origin places nothing as a section, so each of its pieces is blocked for having no
    touchpoints. Every path any piece does carry says where it came from.

    Sabotage: let ``_API_OR_BRIDGE`` match a bare "API" and take every file that says
    machine, harness or bridge whatever the piece says. The files are back.
    """
    from app.db import SessionLocal
    from app.models import CodeNode

    _id, _version, body = read_corpus(CORPUS / "GRPH-P136.md")
    prd = client.post("/api/prds", json={"title": "Marketplace", "body": body},
                      headers=auth).json()
    seed_repo_graph(prd["project_id"])
    db = SessionLocal()
    try:
        rows = db.query(CodeNode).filter(
            CodeNode.project_id == prd["project_id"],
            CodeNode.path.in_(list(_P136_NOISE))).all()
        # A file that has moved would make the assertion below pass on nothing.
        assert {r.path for r in rows} == set(_P136_NOISE)
        for row in rows:
            row.summary = _P136_NOISE[row.path]
        db.commit()
    finally:
        db.close()
    result = _dry_run(client, auth, prd["id"], "GRPH-P136",
                      time.perf_counter() + HANG_S, ("", 0.0))
    by = {p["section"]: p for p in result["proposals"]}
    for section in ("Origin", "Linear on the record"):
        subs = by[section]["sub_items"]
        assert subs, f"{section} was not split, so no piece was checked"
        for sub in subs:
            files = {t.split("::", 1)[0] for t in sub["touchpoints"]}
            assert not files & set(_P136_NOISE), (section, sub["heading"], sorted(files))
    assert by["Origin"]["touchpoints"] == [], by["Origin"]["touchpoint_evidence"]
    for sub in by["Origin"]["sub_items"]:
        assert sub["touchpoints"] or "no touchpoints" in sub["blocker"], sub["heading"]
    assert any("no touchpoints" in s["blocker"] for s in by["Origin"]["sub_items"])
    for proposal in result["proposals"]:
        for sub in proposal["sub_items"]:
            assert [e["path"] for e in sub["touchpoint_evidence"]] == sub["touchpoints"], (
                proposal["section"], sub["heading"])
            assert all(e["evidence"].strip() for e in sub["touchpoint_evidence"])


def seed_owns_edges(project_id: str, under: str = "backend/app/") -> int:
    """The producer's `owns` edges for every top-level function and class under `under`.

    The box's graph carries them (`gban codemap`); the file-only seed does not. A name
    two files define, and a router that serves a request, are only visible with them.
    """
    from sqlalchemy import delete

    from app.db import SessionLocal
    from app.models import CodeEdge, utcnow

    rows = []
    seen: set[str] = set()
    now = utcnow()
    for path in _tracked_paths():
        if not path.startswith(under) or not path.endswith(".py"):
            continue
        tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
        for node in tree.body:
            name = f"{path}::{getattr(node, 'name', '')}"
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                    and name not in seen:
                seen.add(name)
                rows.append({"project_id": project_id, "src": path,
                             "dst": f"{path}::{node.name}", "type": "owns",
                             "created_at": now})
    db = SessionLocal()
    try:
        db.execute(delete(CodeEdge).where(CodeEdge.project_id == project_id))
        for start in range(0, len(rows), 400):
            db.bulk_insert_mappings(CodeEdge, rows[start:start + 400])
        db.commit()
    finally:
        db.close()
    return len(rows)


def test_p142_rerun_places_what_the_box_left_out(client, auth):
    """GRPH-2915: the four misses of the GRPH-P142 rerun, on the repo graph with its symbols.

    - "Stored layout" (a sync run writes files the storage panel reports on) gets
      `sync_storage.py` and `SyncStoragePanel.tsx` and is not blocked.
    - "Contracts for people" places `put_contract`'s service, and not the console sync
      client that happens to define a function named `get_contract`.
    - "Citations in every body" gets the router that serves `POST /citations/resolve`,
      and no touchpoint ends in `/`.
    - "the project links panel" and "the `graphban-prd` skill" place their files.

    Sabotage: drop the `_role_named_files` loop in `propose_touchpoints` and "Stored
    layout" is blocked again; return None from `_request_router` and
    `backend/app/routers/` comes back.
    """
    path = CORPUS / "GRPH-P142.md"
    _id, _version, body = read_corpus(path)
    prd = client.post("/api/prds", json={"title": "P142", "body": body},
                      headers=auth).json()
    seed_repo_graph(prd["project_id"])
    assert seed_owns_edges(prd["project_id"]) > 1000
    result = _dry_run(client, auth, prd["id"], "GRPH-P142",
                      time.perf_counter() + HANG_S, ("", 0.0))
    by = {p["section"]: p for p in result["proposals"]}

    layout = by["Stored layout"]
    assert "backend/app/services/sync_storage.py" in layout["touchpoints"], layout
    assert "web/src/features/prds/SyncStoragePanel.tsx" in layout["touchpoints"], layout
    assert "no touchpoints" not in (layout.get("blocker") or ""), layout["blocker"]

    contracts = by["Contracts for people"]
    files = {t.split("::", 1)[0] for t in contracts["touchpoints"]}
    assert "backend/app/services/project_links.py" in files, contracts["touchpoint_evidence"]
    assert "backend/app/services/project_sync_client.py" not in files, files
    assert "web/src/features/settings/ProjectLinksPanel.tsx" in files, files
    for sub in contracts.get("sub_items") or []:
        assert "backend/app/services/project_sync_client.py" not in sub["touchpoints"]

    citations = by["Citations in every body"]
    assert "backend/app/routers/documents.py" in citations["touchpoints"], (
        citations["touchpoint_evidence"])
    for piece in [citations, *(citations.get("sub_items") or [])]:
        assert not [t for t in piece["touchpoints"] if t.endswith("/")], piece["touchpoints"]

    assert ".claude/skills/graphban-prd/SKILL.md" in by["Guidance"]["touchpoints"]
    assert "web/src/features/docs/content.ts" in by["Guidance"]["touchpoints"]

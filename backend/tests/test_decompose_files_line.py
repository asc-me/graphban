"""A section's `Files:` line is its touchpoint list (GRPH-2772).

GRPH-P140 v1.1 (body_hash fd48a0bd7541d6eb) names paths decompose dropped:
`.github/workflows/ci.yml` (the token starts with a dot), `scripts/shard_weight_refresh.py`
(the directory is in the graph, the file is not, and the sentence does not say
"create"), and `backend/tests/decompose_rules.py` (the Rules section says an
exception "no longer" fires, which marked every later path as a former location).
The same runs added `backend/app/services/prds.py` and `backend/tests/test_prds.py`,
which those lines do not name.

The body below is that PRD, embedded so the test does not read the ledger.

Sabotage: in `_files_line_touchpoints`, skip a path that is not in `live_files`.
`scripts/shard_weight_refresh.py` and `backend/tests/decompose_rules.py` drop out
and this test fails. Drop the early return in `propose_touchpoints` and
`backend/app/services/prds.py` is proposed for a section whose line does not name it.
"""
from types import SimpleNamespace

from app.services import prds as prd_svc

# GRPH-P140, approved v1.1. Embedded; a live fetch would test a different document.
_P140 = """## Problem

CI passes changes that break on the next real input. Decompose shows it most clearly. Main took 24 decompose fixes in December 2026 (GRPH-2122 to GRPH-2731), and each added its own test file built from the one PRD that showed the bug. Each test proves that one failure is gone. None says what a good decomposition looks like, and nothing runs decompose over the PRDs we already have. GRPH-2725, GRPH-2730 and GRPH-2731 all passed CI and shipped in 2026.12.60. The next PRD, GRPH-P138, still came out wrong in three ways (GRPH-2740). The only place decompose meets a new PRD is a planner's dry run on the box, after a release is stamped and installed. Each miss costs a stamp, an install and another dry run.

A second CI problem works the other way. `test_every_test_file_has_a_weight` fails a PR when more than 25 backend test files have no measured shard weight. That count is about main, not the PR. When main reaches 25, every PR that adds a test file goes red for something it did not cause. It has stalled drains three times (GRPH-1903, GRPH-2628, GRPH-2752), and on 2026-12-22 two drain items each tried to fix it themselves and then conflicted with main and with each other.

## Goals

- A decompose change that breaks the proposals for a PRD we already have goes red in CI before merge.
- CI checks rules that hold for every PRD, not paths copied from one PRD.
- A decompose bug found on a new PRD is fixed by adding that PRD to the shared corpus, not by adding a new one-PRD test file.
- A PR is not failed by a shard-weight count it did not cause.

## Non-goals

- Changing how decompose works. This PRD adds the checks; bugs they find are fixed as separate items.
- Checking exact touchpoint paths for every section. The rules below are about layers and links.
- Running decompose against the box or any live server in CI.
- Changing how shards are split or how weights are measured.

## Decompose corpus

The repository keeps a corpus of PRD bodies under `backend/tests/fixtures/prds/`: one markdown file per PRD, named by its id. It starts with the PRDs that produced decompose bugs: GRPH-P104, GRPH-P114, GRPH-P122, GRPH-P127, GRPH-P134 and GRPH-P138, taken from the box as approved. One test runs a dry-run decompose on every file in the corpus against the repository's own code graph, the way a planner's dry run would, and checks each result against the rules below. A failure names the PRD, the section and the rule it broke.

The test runs in CI on every PR that changes `backend/app/services/prds.py` or anything decompose imports, and on every PR that adds or changes a corpus file.

Corpus files are frozen copies, not live copies. Each file records the PRD version (baseline) it was copied from, and a later revision of that PRD does not change it. Updating a copy is its own PR that says why. So a red corpus test always means the code changed, never that a copy went stale.

A corpus PRD has no size limit and is not chunked: each file holds the whole PRD body. The corpus test as a whole has a 120-second budget in CI; over that it fails and names the slowest PRD.

Files: `backend/tests/fixtures/prds/`, `backend/tests/test_decompose_corpus.py`, `backend/tests/shard_weights.json`, `.github/workflows/ci.yml`, `cli/src/gban/cli.py`, `cli/tests/test_prd_export.py`

A corpus copy is not meant to follow its PRD. It is a fixed input for testing decompose, so a PRD revised after the copy was taken does not make the copy wrong, and no audit or bot compares them.

A copy that does not match the approved PRD it claims to be is corrected the same way: its own PR that says why.

A PRD gets into the corpus through `gban prd export GRPH-Pnnn --corpus`, which writes the approved baseline with a version header. The corpus test fails on a file without that header, so nobody pastes a body by hand and a partial copy cannot land.

### Acceptance
- A test runs dry-run decompose over every PRD file in `backend/tests/fixtures/prds/` and checks each result against the rules in "Rules every decomposition keeps". Sabotage: revert GRPH-2731's link-by-role change; the test fails and names GRPH-P138 or another corpus PRD, the section and the rule.
- The corpus holds at least GRPH-P104, GRPH-P114, GRPH-P122, GRPH-P127, GRPH-P134 and GRPH-P138.
- A failure message names the PRD id, the section heading and the rule broken.
- The test runs in CI whenever `backend/app/services/prds.py` or a corpus file changes. A test pins that the CI change filter includes both.

## Rules every decomposition keeps

Each rule is a check on the proposals, true for any PRD:

1. A section whose acceptance clauses are all frontend tests gets at least one `web/` touchpoint and no `cli/` touchpoint, and is listed in `ui_items`.
2. A section whose acceptance names an API, a stored field, or a migration gets a `backend/` touchpoint.
3. A section whose acceptance names a CLI command gets a `cli/` touchpoint.
4. A section that uses a state or record another section defines depends on that section.
5. A section with only one touchpoint is flagged `thin`.
6. A cycle cut names the link it kept, or says none was kept.

A PRD file may carry a short list of known exceptions next to it, each naming the section, the rule and why. The test reports an exception that no longer fires so it can be removed.

Rule 4 checks only the strict case. It fails when a section names, in backticks, a state or record that another section defines in backticks, and the first section has no dependency on that section. Each corpus PRD can also list expected links the text cannot show. There is no tolerance: a missed link fails unless it is listed as a known exception.

A reference without backticks is not checked by rule 4 and is not flagged. When such a link matters, the corpus PRD lists it as an expected link.

When a listed exception no longer fires, CI fails and names the exception, and whoever changed decompose removes it in the same PR. A warning alone is not enough.

Files: `backend/tests/decompose_rules.py`, `backend/tests/test_decompose_rules.py`, `backend/tests/shard_weights.json`

Rule 5 does not fail a section for having one touchpoint. It fails only when decompose proposes a one-touchpoint section without flagging it `thin`.

Rule 4 fails only on a missing link the text demands. An extra link decompose finds without the text, such as from shared files, never fails rule 4, because ordering builds that touch the same files is deliberate (GRPH-2730).

### Acceptance
- Each of the six rules has its own check, and a unit test feeds that check one proposal that breaks the rule and one that keeps it.
- A corpus PRD can list known exceptions (section, rule, reason). The corpus test skips those and reports any listed exception that no longer fires.

## New decompose bugs grow the corpus

A decompose bug found on a PRD not yet in the corpus adds that PRD's body to the corpus as part of the fix, along with a rule if no existing rule catches it. A fix that adds a separate one-PRD decompose test file instead is refused in review. The graphban-prd skill says to add the approved PRD to the corpus when filing a decompose bug.

Adding the PRD to the corpus is required in the same PR as the decompose fix, not a recommendation. The reviewer bounces a decompose fix whose PR does not add the PRD's corpus file. A new fixture file almost never conflicts, so a late merge is not a real risk.

Files: `.claude/skills/graphban-prd/SKILL.md`, `.agents/skills/graphban-prd/SKILL.md`, `cli/src/gban/skills/graphban-prd/SKILL.md`, `docs/mcp.md`

### Acceptance
- The graphban-prd skill, in every copy the repo ships, says that a decompose bug adds the PRD body to `backend/tests/fixtures/prds/` and a rule if none catches it.
- `docs/` says the same where the decompose tests are described.

## Shard weights warn, not fail

`test_every_test_file_has_a_weight` stops failing a PR over the count on main. A PR that adds a backend test file without a weight gets a warning in the CI summary naming the file. Only the PR's own new unweighted files count against it. When main's unweighted count passes 25, CI files one maintenance item to refresh the weights, and does not file a second while one is open.

Files: `backend/tests/test_sharding.py`, `backend/tests/sharding.py`, `scripts/shard_weight_refresh.py`, `.github/workflows/ci.yml`, `backend/app/mcp_server.py`, `backend/app/services/items.py`, `backend/tests/test_shard_refresh_item.py`

The refresh item goes on the maintenance line GRPH-L1 with tags bug and maintenance and status `next`, so the line drain picks it up like any box bug, with no deadline. While it is open, every PR's CI summary names it, and CI does not file a second. CI files it with the `GRAPHBAN_GATE_KEY` it already uses for attestations; the box lets that key only find or file this one kind of item, so no planner key goes into GitHub.

### Acceptance
- A PR that adds one backend test file with no weight passes CI while main already has 25 unweighted files, and the CI summary names the new file. Sabotage: put the old whole-main count back; the test fails.
- When main has more than 25 unweighted files, CI opens one maintenance item to refresh the weights, and a second run does not open another while it is open. A test pins both.

## Acceptance

- A decompose change that breaks the rules for any corpus PRD fails CI before merge.
- No new one-PRD decompose test file lands after this ships; decompose bugs add corpus files.
- A PR adding a backend test file is not failed by main's unweighted count.
"""

_CORPUS = "Decompose corpus"
_RULES = "Rules every decomposition keeps"
_SKILLS = "New decompose bugs grow the corpus"
_SHARD = "Shard weights warn, not fail"
_WEIGHTS = "backend/tests/shard_weights.json"
_PRDS = "backend/app/services/prds.py"
_TEST_PRDS = "backend/tests/test_prds.py"
_PRD_LIST = "web/src/features/prds/PrdListView.tsx"

# What each section's Files: line names, plus the one weight file a new test requires.
_EXPECTED = {
    _CORPUS: {
        "backend/tests/fixtures/prds/",
        "backend/tests/test_decompose_corpus.py",
        _WEIGHTS,
        ".github/workflows/ci.yml",
        "cli/src/gban/cli.py",
        "cli/tests/test_prd_export.py",
    },
    _RULES: {
        "backend/tests/decompose_rules.py",
        "backend/tests/test_decompose_rules.py",
        _WEIGHTS,
    },
    _SKILLS: {
        ".claude/skills/graphban-prd/SKILL.md",
        ".agents/skills/graphban-prd/SKILL.md",
        "cli/src/gban/skills/graphban-prd/SKILL.md",
        "docs/mcp.md",
    },
    # The line does not name the weight file. It names a backend test the graph
    # does not have (`test_shard_refresh_item.py`), so the weight file is added.
    # `test_sharding.py` is already a node and would not add it on its own.
    _SHARD: {
        "backend/tests/test_sharding.py",
        "backend/tests/sharding.py",
        "scripts/shard_weight_refresh.py",
        ".github/workflows/ci.yml",
        "backend/app/mcp_server.py",
        "backend/app/services/items.py",
        "backend/tests/test_shard_refresh_item.py",
        _WEIGHTS,
    },
}

# Files that exist on main. The three the bug dropped are not all in this list:
# `.github/workflows/ci.yml` is, and was still dropped because the path starts
# with a dot. The two new files are absent on purpose.
_NODES = [
    {"path": ".github/workflows/ci.yml", "kind": "file", "summary": "CI workflow"},
    {"path": _PRDS, "kind": "file", "summary": "PRD service, including decompose."},
    {"path": _TEST_PRDS, "kind": "file", "summary": "PRD service tests"},
    {"path": _WEIGHTS, "kind": "file", "summary": "shard weights"},
    {"path": "backend/tests/test_sharding.py", "kind": "file", "summary": "shard tests"},
    {"path": "backend/tests/sharding.py", "kind": "file", "summary": "shard splitter"},
    {"path": "backend/app/mcp_server.py", "kind": "file", "summary": "MCP server"},
    {"path": "backend/app/services/items.py", "kind": "file", "summary": "items service"},
    {"path": "cli/src/gban/cli.py", "kind": "file", "summary": "gban commands"},
    {"path": "cli/tests/test_prd_export.py", "kind": "file", "summary": "prd export"},
    {"path": "cli/src/gban/skills/graphban-prd/SKILL.md", "kind": "file",
     "summary": "prd skill shipped with the CLI"},
    {"path": ".claude/skills/graphban-prd/SKILL.md", "kind": "file",
     "summary": "prd skill"},
    {"path": ".agents/skills/graphban-prd/SKILL.md", "kind": "file",
     "summary": "prd skill"},
    {"path": "docs/mcp.md", "kind": "file", "summary": "MCP reference"},
    {"path": "scripts/gen_subagents.py", "kind": "file",
     "summary": "an existing script, so scripts/ is a directory the graph has walked"},
    {"path": _PRD_LIST, "kind": "file", "name": "PRD list",
     "summary": "The PRD list page."},
    {"path": "backend/tests/test_decompose_prd.py", "kind": "file",
     "summary": "decompose tests"},
]


def _paths(proposal):
    paths = list(proposal["touchpoints"])
    for sub in proposal.get("sub_items") or []:
        paths.extend(sub.get("touchpoints") or [])
    return set(paths)


def _describe(prd_id, nodes):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd_id).project_id
        code_graph.describe_code(db, project_id=pid, nodes=nodes)
    finally:
        db.close()


def _search_hits(*_a, **_k):
    """High scores for files the Files: lines do not name.

    A proposal that still consults search takes these. The exact-set check fails.
    """
    return [
        (SimpleNamespace(path=_PRDS, fresh=True, kind="file", name="prds",
                         summary="PRD service, including decompose."), 0.92),
        (SimpleNamespace(path=_TEST_PRDS, fresh=True, kind="file", name="",
                         summary="PRD service tests"), 0.84),
        (SimpleNamespace(path=_PRD_LIST, fresh=True, kind="file", name="PRD list",
                         summary="The PRD list page."), 0.91),
    ]


def test_p140_files_lines_are_the_section_touchpoints(client, auth, monkeypatch):
    """Every path on a section's Files: line is proposed, and nothing else is.

    Sabotage: drop paths `_files_line_touchpoints` does not find in `live_files`.
    `scripts/shard_weight_refresh.py`, `backend/tests/decompose_rules.py` and
    `backend/tests/test_decompose_rules.py` disappear and this fails.
    """
    monkeypatch.setattr("app.services.code_graph.search_code", _search_hits)
    prd = client.post("/api/prds", json={"title": "CI corpus", "body": _P140},
                      headers=auth).json()
    _describe(prd["id"], _NODES)
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = {p["section"]: p for p in dry["proposals"]}
    for section, expected in _EXPECTED.items():
        got = _paths(by[section])
        assert got == expected, (section, sorted(got - expected), sorted(expected - got))
    # The three paths the dry run dropped, named so a weaker subset assertion cannot hide.
    assert ".github/workflows/ci.yml" in _paths(by[_CORPUS])
    assert ".github/workflows/ci.yml" in _paths(by[_SHARD])
    assert "scripts/shard_weight_refresh.py" in _paths(by[_SHARD])
    assert "backend/tests/decompose_rules.py" in _paths(by[_RULES])
    # Named in the corpus prose, absent from its Files: line.
    assert _PRDS not in _paths(by[_CORPUS])
    assert _PRDS not in _paths(by[_RULES])
    assert _TEST_PRDS not in _paths(by[_RULES])
    # Named in the skills prose, absent from its Files: line.
    assert "backend/tests/fixtures/prds/" not in _paths(by[_SKILLS])


def test_an_existing_backend_test_does_not_add_the_weight_file(client, auth, monkeypatch):
    """The weight file is added only for a backend test the graph does not have.

    Naming `test_sharding.py`, which the graph has, leaves the weight file off.
    Naming `decompose_rules.py`, a new module that is not a test, leaves it off.
    Prose that names `prds.py` does not place it once a Files: line is present.

    Sabotage: append the weight file for every `backend/tests/` path. Both
    sections gain `shard_weights.json` and this fails.
    """
    monkeypatch.setattr("app.services.code_graph.search_code", _search_hits)
    body = """## Existing test

The check already lives in `backend/tests/test_sharding.py`. Editing it does not
touch `backend/app/services/prds.py`.

Files: `backend/tests/test_sharding.py`

### Acceptance
- an existing test file does not pull in the weight file

## New module

The rules live in a module that is not a test.

Files: `backend/tests/decompose_rules.py`

### Acceptance
- a new module that is not a test does not pull in the weight file
"""
    prd = client.post("/api/prds", json={"title": "Weights boundary", "body": body},
                      headers=auth).json()
    _describe(prd["id"], _NODES)
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = {p["section"]: p for p in dry["proposals"]}
    assert _paths(by["Existing test"]) == {"backend/tests/test_sharding.py"}
    assert _paths(by["New module"]) == {"backend/tests/decompose_rules.py"}

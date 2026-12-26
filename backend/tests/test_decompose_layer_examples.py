"""Example layer names are not touchpoints, and a rules section is not the PRD page.

GRPH-2755, from a dry run of GRPH-P140 (body_hash 6fb9f4abb18abd25). "Rules every
decomposition keeps" quotes ``web/``, ``backend/`` and ``cli/`` as the layers a
check looks at. Those bare directories were filed as touchpoints, and the PRD
list page came with them. The section is not that page.

The body below is GRPH-P140, embedded so the test does not read the ledger.

Sabotage: let ``_named_repo_paths`` return a top-level directory again. ``cli/``
is proposed and both tests fail. Let ``add`` keep a ``web/`` path when ``web/``
is only an example layer. ``PrdListView.tsx`` is proposed and the decompose test
fails.
"""
from types import SimpleNamespace

from app.services import prds as prd_svc
from tests.decompose_call import decompose

# GRPH-P140, approved v1.0. Embedded; a live fetch would test a different document.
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

### Acceptance
- Each of the six rules has its own check, and a unit test feeds that check one proposal that breaks the rule and one that keeps it.
- A corpus PRD can list known exceptions (section, rule, reason). The corpus test skips those and reports any listed exception that no longer fires.

## New decompose bugs grow the corpus

A decompose bug found on a PRD not yet in the corpus adds that PRD's body to the corpus as part of the fix, along with a rule if no existing rule catches it. A fix that adds a separate one-PRD decompose test file instead is refused in review. The graphban-prd skill says to add the approved PRD to the corpus when filing a decompose bug.

Adding the PRD to the corpus is required in the same PR as the decompose fix, not a recommendation. The reviewer bounces a decompose fix whose PR does not add the PRD's corpus file. A new fixture file almost never conflicts, so a late merge is not a real risk.

### Acceptance
- The graphban-prd skill, in every copy the repo ships, says that a decompose bug adds the PRD body to `backend/tests/fixtures/prds/` and a rule if none catches it.
- `docs/` says the same where the decompose tests are described.

## Shard weights warn, not fail

`test_every_test_file_has_a_weight` stops failing a PR over the count on main. A PR that adds a backend test file without a weight gets a warning in the CI summary naming the file. Only the PR's own new unweighted files count against it. When main's unweighted count passes 25, CI files one maintenance item to refresh the weights, and does not file a second while one is open.

### Acceptance
- A PR that adds one backend test file with no weight passes CI while main already has 25 unweighted files, and the CI summary names the new file. Sabotage: put the old whole-main count back; the test fails.
- When main has more than 25 unweighted files, CI opens one maintenance item to refresh the weights, and a second run does not open another while it is open. A test pins both.

## Acceptance

- A decompose change that breaks the rules for any corpus PRD fails CI before merge.
- No new one-PRD decompose test file lands after this ships; decompose bugs add corpus files.
- A PR adding a backend test file is not failed by main's unweighted count.
"""

_RULES = "Rules every decomposition keeps"
_PRD_LIST = "web/src/features/prds/PrdListView.tsx"
_DOCS = "docs/prds.md"
_DECOMPOSE_TEST = "backend/tests/test_decompose_prd.py"

_NODES = [
    {"path": _PRD_LIST, "kind": "file", "name": "PRD list",
     "summary": "The PRD list page."},
    {"path": _DOCS, "kind": "file", "name": "prds",
     "summary": "How PRDs are written."},
    {"path": _DECOMPOSE_TEST, "kind": "file",
     "summary": "decompose tests"},
    {"path": "backend/app/services/prds.py", "kind": "file",
     "summary": "PRD service, including decompose."},
    {"path": "cli/src/gban/cli.py", "kind": "file", "summary": "gban commands"},
    {"path": "web/src/features/settings/MachinesPanel.tsx", "kind": "file",
     "summary": "Settings → Machines."},
]


def _bare_root(path: str) -> bool:
    base = path.split("::", 1)[0].strip().rstrip("/")
    return bool(base) and "/" not in base


def _paths(proposal):
    paths = list(proposal["touchpoints"])
    for sub in proposal.get("sub_items") or []:
        paths.extend(sub.get("touchpoints") or [])
    return paths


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
    """The live graph's high scores for the PRD list page and the decompose test."""
    return [
        (SimpleNamespace(path=_PRD_LIST, fresh=True, kind="file", name="PRD list",
                         summary="The PRD list page."), 0.91),
        (SimpleNamespace(path=_DOCS, fresh=True, kind="file", name="prds",
                         summary="How PRDs are written."), 0.88),
        (SimpleNamespace(path=_DECOMPOSE_TEST, fresh=True, kind="file", name="",
                         summary="decompose tests"), 0.86),
    ]


def test_a_backticked_top_level_directory_is_not_a_touchpoint():
    """``cli/``, ``backend/`` and ``web/`` are layer names, not paths to edit.

    A deeper directory and a file the same sentence names are still read.
    Sabotage: drop the ``_top_level_directory`` skip in ``_named_repo_paths``.
    ``cli/`` comes back and this fails.
    """
    roots = {"backend", "web", "cli", "docs"}
    text = ("gets a `web/` touchpoint and no `cli/` touchpoint, a `backend/` "
            "touchpoint, `backend/app/services/prds.py`, `backend/alembic/versions/`, "
            "`docs/prds.md`")
    assert prd_svc._named_repo_paths(text, roots) == [
        "backend/app/services/prds.py",
        "backend/alembic/versions/",
        "docs/prds.md",
    ]
    # `backend/` sits beside a concrete backend path, so it is not example-only.
    # `web/` and `cli/` are: nothing under them is named.
    assert prd_svc._example_layer_roots(text) == {"web", "cli"}
    assert prd_svc._example_layer_roots(
        "a `web/` touchpoint, a `backend/` touchpoint and a `cli/` touchpoint"
    ) == {"web", "backend", "cli"}
    # A concrete file under the same root is that file, so the root is not an example.
    assert "web" not in prd_svc._example_layer_roots(
        "edit `web/src/App.tsx` and mention `web/`")


def test_p140_quotes_layers_and_does_not_place_the_prd_page(client, auth, monkeypatch):
    """No section is handed a bare tree root, and the rules section is not a web page.

    Search still scores the PRD list page highly. The section quoted ``web/`` as
    a layer the rule checks, so that page is not the work.

    Sabotage: drop the example-layer guard in ``propose_touchpoints``'s ``add``.
    ``PrdListView.tsx`` is proposed for the rules section and this fails.
    """
    monkeypatch.setattr("app.services.code_graph.search_code", _search_hits)
    prd = client.post("/api/prds", json={"title": "CI corpus", "body": _P140},
                      headers=auth).json()
    _describe(prd["id"], _NODES)
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    for proposal in dry["proposals"]:
        bare = [t for t in _paths(proposal) if _bare_root(t)]
        assert not bare, (proposal["section"], bare)
    rules = _paths(by[_RULES])
    assert not any(
        t.split("::", 1)[0].lstrip("./") == "web"
        or t.split("::", 1)[0].startswith("web/") for t in rules), rules

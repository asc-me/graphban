"""decompose_prd files a task a person can claim (GRPH-1895).

P92's shape: one `## Acceptance` list, D-labelled sections, paths named as reads,
an oversized section with no `###` heading, and a later section that mentions an
earlier label. The dry run used to return nothing fileable.
"""
import pathlib
import threading
from types import SimpleNamespace

import pytest

from app.services import decompose as decompose_svc
from app.services import prds as prd_svc
from tests import decompose_call
from tests.decompose_call import decompose


_P92_SHAPE = """\
# Rules import

## D1. Sources and who reads them
Parsers read each source.

## D2. Three buckets
Every finding lands in one bucket.

## D3. The import run and its report
An import run is a record.

## D4. The skill
The skill mentions D5 and `gban rules import`.
It files findings into the import run.

## D5. Rescan and drift
Rescan mentions D4 and `gban rules import`.
It files differences into the import run.

## Acceptance
- Each source is read by its parser
- A finding is one of the three buckets
- The import run stores the commit and the report shows it
- The skill files only through the tool
- A rescan reports drift and changes nothing else
- The moon is cheese
"""

_D1 = "D1. Sources and who reads them"
_D2 = "D2. Three buckets"
_D3 = "D3. The import run and its report"
_D4 = "D4. The skill"
_D5 = "D5. Rescan and drift"


def test_a_flat_acceptance_list_maps_onto_the_section_it_names(client, auth):
    """One ## Acceptance list, no ### groups. A clause that names a subject lands there.

    No section is blocked for "no acceptance" once a clause names it. A clause that
    names nothing stays unassigned, which is not a clean pass over the list.
    """
    prd = client.post("/api/prds", json={"title": "P92 shape", "body": _P92_SHAPE},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    assert set(by) == {_D1, _D2, _D3, _D4, _D5}
    assert by[_D1]["acceptance"] == ["Each source is read by its parser"]
    assert by[_D2]["acceptance"] == ["A finding is one of the three buckets"]
    assert by[_D3]["acceptance"] == [
        "The import run stores the commit and the report shows it"]
    assert by[_D4]["acceptance"] == ["The skill files only through the tool"]
    assert by[_D5]["acceptance"] == ["A rescan reports drift and changes nothing else"]
    assert dry["unassigned_clauses"] == ["The moon is cheese"]
    assert dry["no_acceptance"] == []
    for section in by.values():
        assert "acceptance" not in (section["blocker"] or "")


def test_read_paths_are_not_write_touchpoints_and_low_scores_need_a_name(client, auth, monkeypatch):
    """`reads AGENTS.md` is not a write. A search hit under the floor needs the path named.

    The floor is above the 0.61–0.66 band that proposed unrelated files on P92.
    """
    assert prd_svc._TP_SCORE_FLOOR > 0.66

    def fake_search(_db, _query, _project_id, top_k=5):
        return [
            (SimpleNamespace(path="fleet/tests/test_ci_red_log_read.py"), 0.66),
            (SimpleNamespace(path="backend/app/parser.py"), 0.66),
            (SimpleNamespace(path="backend/app/services/import_run.py"), 0.80),
            (SimpleNamespace(path="AGENTS.md"), 0.91),
        ][:top_k]

    monkeypatch.setattr("app.services.code_graph.search_code", fake_search)
    from app.db import SessionLocal
    from app.services import code_graph

    prd = client.post("/api/prds", json={
        "title": "Reads",
        "body": (
            "# Reads\n\n## Sources\n"
            # The bare file name: a full repository path is proposed on its own (GRPH-2024),
            # so it would never reach the search tier this test is about.
            "The skill reads `AGENTS.md`. Change `parser.py` to trim.\n\n"
            "## Acceptance\n- Each source is read by its parser\n"
        ),
    }, headers=auth).json()
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd["id"]).project_id
    code_graph.describe_code(db, project_id=pid, nodes=[
        {"path": "AGENTS.md", "kind": "file", "summary": "agent guide"},
    ])
    db.close()

    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    touch = by["Sources"]["touchpoints"]
    assert "AGENTS.md" not in touch
    assert "fleet/tests/test_ci_red_log_read.py" not in touch
    assert "backend/app/parser.py" in touch
    assert "backend/app/services/import_run.py" in touch
    evidence = {e["path"]: e["evidence"] for e in by["Sources"]["touchpoint_evidence"]}
    assert "also names the path" in evidence["backend/app/parser.py"]
    assert evidence["backend/app/services/import_run.py"].startswith("code search matched")
    assert "acceptance" not in (by["Sources"]["blocker"] or "")


def test_oversized_section_splits_or_is_refused(client, auth):
    """Bold list pieces become sub_items. A wall of text is refused, never an empty split."""
    blob = "x" * 3001
    body = (
        "# Spec\n\n## Wide\n"
        "- **Parsers.** read the workflows\n"
        "- **The skill.** reads the prose\n\n"
        f"## Blob\n{blob}\n\n"
        "## Acceptance\n"
        "### Parsers\n- parsers emit a proposal\n"
        "### The skill\n- the skill files guidance\n"
        "### Parsers\n- parsers report an unread source\n"
        "### Blob\n- the blob is stored\n"
    )
    prd = client.post("/api/prds", json={"title": "Split or refuse", "body": body},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    wide = by["Wide"]
    assert wide["oversized"] is True
    assert wide["oversized_reason"] == "acceptance_clauses 3 > 2"
    assert wide["split_refused"] == ""
    assert [s["heading"] for s in wide["sub_items"]] == ["Parsers", "The skill"]
    assert wide["sub_items"][0]["clauses"] == [
        "parsers emit a proposal", "parsers report an unread source"]
    assert wide["sub_items"][1]["clauses"] == ["the skill files guidance"]

    refused = by["Blob"]
    assert refused["sub_items"] == []
    assert refused["oversized"] is False
    assert refused["split_refused"]
    assert "body_chars" in refused["split_refused"]
    assert "no sub-heading" in refused["split_refused"]
    assert any(s["signal"] == "body_chars" and s["exceeded"] for s in refused["size"])
    assert "oversized section refused" in refused["blocker"]
    # The section that DID split is not blocked for the refusal. `blocked` itself is
    # asserted in test_a_refused_split_is_blocked_not_claimable, where the section has
    # a clause and a touchpoint and the split refusal is the only thing left to block it.
    assert "oversized section refused" not in (wide["blocker"] or "")

    for proposal in dry["proposals"]:
        assert not (proposal["oversized"] and proposal["sub_items"] == [])


def test_a_refused_split_is_blocked_not_claimable(client, auth):
    """`split_refused` is what blocks the proposal (GRPH-1900).

    Blob carries a clause and a touchpoint, so `blocked` is True for one reason only:
    the section is oversized and has no piece to split on. That token is what stops
    create=True filing work nobody can do as claimable — dropping `or bool(split_refused)`
    from the proposal's blocked expression leaves every other test in this file green.
    """
    from app.db import SessionLocal
    from app.services import code_graph

    body = (
        "# Spec\n\n## Blob\n"
        "Create `backend/app/blob.py` to hold it.\n"
        + "x" * 3001
        + "\n\n## Acceptance\n### Blob\n- the blob is stored\n"
    )
    prd = client.post("/api/prds", json={"title": "Refused", "body": body},
                      headers=auth).json()
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd["id"]).project_id
    code_graph.describe_code(db, project_id=pid, nodes=[
        {"path": "backend/app/blob.py", "kind": "file", "summary": "blob store"},
    ])
    db.close()

    dry = decompose(client, auth, prd["id"])
    blob = {p["section"]: p for p in dry["proposals"]}["Blob"]
    assert blob["split_refused"]
    assert blob["acceptance"] == ["the blob is stored"]
    assert "backend/app/blob.py" in blob["touchpoints"]
    assert "acceptance" not in (blob["blocker"] or "")
    assert "touchpoint" not in (blob["blocker"] or "")
    assert blob["blocked"] is True
    assert "oversized section refused" in blob["blocker"]


# The real GRPH-P92 body, verbatim (`get_prd GRPH-P92` v1.1). The hash in
# test_the_p92_fixture_is_the_real_p92_body is what pins it: GRPH-1895 passed on a
# synthetic P92 *shape* while the real PRD still filed nothing claimable, so a fixture
# that merely looks like P92 is the defect being fixed, and a hash is the one check on
# that which a lookalike cannot satisfy (GRPH-1905).
_P92_BODY = """\
# Rules import: bring an org's existing engineering requirements into the rules engine

**Status:** draft, 2026-11-19. Second of two PRDs. Depends on GRPH-P91, the custom-rules pipeline (proposals, citations, tighten-only, person adoption, observe-before-enforce). This PRD adds proposal sources. It adds no adoption path of its own.

**One sentence:** when an org sets up a project, Graphban reads the requirements the team has already written down and files them as cited proposals. Deterministic parsers cover config files and an agent skill covers prose. A person adopts them in one reviewed batch, and a rescan proposes only what changed.

## Problem

<!-- framing -->

- A new org arrives with rules it already follows. They are written in CI workflows, `CODEOWNERS`, branch protection, generated-file markers, `CONTRIBUTING.md`, ADRs, architecture docs and sometimes an `AGENTS.md`.
- Set up rules (`web/src/features/rules/SetupWizard.tsx`, P82) asks the person questions. It reads nothing in the repo, so the team retypes requirements it already has, and the ones nobody remembers to type are silently missing.
- Those sources change after onboarding. Nothing notices when the Rules page and the repo disagree.
- Reading prose with a model can invent a requirement. The pipeline PRD's guarantees exist for exactly that kind of input: every proposal is cited, nothing loosens, and a person adopts. This import must not route around any of them.

## Goals

<!-- framing -->

1. **One command, `gban rules import`,** reads a project's repo and its forge settings and files proposals through the pipeline.
2. **Structured sources are read by tested parsers, not a model.**
3. **Prose sources are read by the customer's own agent through a skill.** The skill files through the same `propose_rule` tool, so the server enforces everything the skill asks for.
4. **Every finding lands in one of three buckets,** and the import report shows all three:
   - a proposed rule;
   - an EXTERNAL rule that is enforced outside Graphban;
   - guidance plus a primitive gap.
5. **Adoption is one reviewed batch per import,** shown as a diff per stage.
6. **A rescan proposes only differences** against what is adopted, and can run from CI.

## Non-goals

<!-- framing -->

- **A hook** in any one harness. Imports are org acts, and customers use many harnesses.
- **Turning anything on without a person,** or adopting straight into enforcing. Pipeline D4 and D5 apply unchanged.
- **Weakening an invariant** because a team's documents allow it. For example, "self-merge is fine" does not switch off independent review. Invariants (`docs/rule-candidates.md`, "The line") are not proposable at all.
- **Rules about product architecture or style** beyond what primitives express. These become guidance plus a gap (pipeline D8).
- **Forges other than GitHub in v1,** and CI systems other than GitHub Actions in v1. The parser boundary is designed for more.
- **Writing to the customer's repo.** The import reads only.

## D1. Sources and who reads them

| Source | Reader | Typical proposal |
|---|---|---|
| `.github/workflows/*.yml` | parser | a tighter `build.engine_evidence` (the engine a path's tests run on); required checks tighten `merge.done_predicates` |
| Branch protection and rulesets (GitHub API) | parser | EXTERNAL rule: required reviews, required checks, merge method; `gitops.merge_method` |
| `CODEOWNERS` | parser | an `exclusive_areas` custom rule where one owner holds an area; review ownership is guidance plus a gap (`reviewer_property`) |
| Generated-file markers (`linguist-generated` in `.gitattributes`, "DO NOT EDIT" headers, lockfiles) | parser | a tighter `build.generated_files` |
| `CONTRIBUTING.md`, ADRs, `docs/architecture*` | skill (the customer's agent) | anything mappable; otherwise guidance plus a gap |
| Agent guidance: `AGENTS.md`, `CLAUDE.md`, `.cursorrules`, `.github/copilot-instructions.md` | skill (the customer's agent) | anything mappable; otherwise guidance plus a gap |

- **One import run is one project and its one repo** (v1). A path in `CODEOWNERS` or a workflow that points into another repo is listed as unread ("outside this project's repo"), never dropped. A combined org-wide batch across many repos is later work under org scope, which is premium (pipeline D7).
- **Parsers are product code** with fixtures and tests. A source a parser cannot read is reported as unread, never as empty: "could not read branch protection: token lacks admin:read" is not "no branch protection".
- **The forge token is the project's existing GitHub integration** (the one `rules_recommend` reads PRs with). The import asks for no new credential.
- **A missing forge permission is a report line, not a setup step.** The import runs with what the token can read. Branch protection the token cannot read is listed as unread, naming the permission it needs; the run is not reported clean.
- **Agent guidance files are read, never replaced.** Findings from them are filed as proposals or guidance beside them. The import does not edit, generate or supersede those files (it only reads; see Non-goals).

## D2. Three buckets

Every finding lands in exactly one bucket:

1. **Proposed rule.** It maps to a primitive with params. It is filed as a pipeline proposal citing file, line range and commit.
2. **EXTERNAL rule.** It is real and already enforced outside Graphban, for example branch protection requiring two reviews. It is drawn on the Rules page at level EXTERNAL ("held outside Graphban, not verified"), with its source. When a primitive could also enforce it, a proposal for that primitive is filed alongside.
3. **Guidance plus gap.** It is real, but no primitive can express it. It is filed as pipeline D8 guidance, with its citation.

- **EXTERNAL states configuration, not safety.** Only a parser reading forge or CI configuration (D1: branch protection, rulesets, workflows) files an EXTERNAL rule; the prose skill never does. Graphban does not check that the outside enforcement works, and the label says so: "held outside Graphban, not verified". A setting that is configured but ineffective is still drawn as what is configured, with that label; it is never shown as held by Graphban.

- **A proposed rule targets only what the server enforces today.** That is a tighter value on an existing library rule (for example `build.engine_evidence`, `merge.done_predicates`, `build.generated_files`, `plan.exclusive_areas`), or a custom rule on a primitive the server evaluates for custom rules (`exclusive_areas` as of P91). A requirement whose primitive the server does not evaluate (for example CODEOWNERS review ownership, `reviewer_property`) is guidance plus a gap naming that primitive, never a proposal the pipeline would refuse or a rule that holds nothing. When a primitive gains an evaluator, a rescan proposes what was guidance.

## D3. The import run and its report

- **An import run is a record:** project, commit, sources read and unread, and each finding with its bucket. Its proposals carry the run id as proposer.
- **The report on the Rules page** groups findings by stage, then by bucket, each with its quote and source link. It shows unread sources first.
- **Adopt-the-batch** uses pipeline D4 batch adoption: the person ticks findings, gives one reason, and each rule's history records the run.

## D4. The skill

- **The `graphban-rules-import` skill tells the customer's agent:**
  - which prose sources to read;
  - how to match a requirement to a primitive using the primitive contract;
  - to quote the line it relies on;
  - to file guidance rather than stretch a primitive.
- **It runs in any harness with MCP.** It files only through `propose_rule`, attaching its findings to an import run the CLI opened (`gban rules import --prose` opens the run and prints the skill invocation).
- **The prose is read by the customer's own agent, on whatever model it runs.** There is no fallback to the box's local model in v1. A run with no agent attached lists every prose source as unread, so the report never reads as clean.
- **The skill's instructions guarantee nothing.** Every guarantee comes from the pipeline's server refusals.

## D5. Rescan and drift

- **`gban rules import` on a project that already has adopted rules** compares each finding with what is adopted. It files only:
  - new requirements;
  - tightened ones;
  - **source gone** notices for adopted rules that no finding at the new commit still supports.
- **A finding matches an adopted rule on what the rule says** (its primitive and params), not on where it was cited. A finding that matches an adopted rule but cites a new location (a moved or renamed file) is reported as **source moved**: shown in the report, nothing filed. So a refactor that moves documents does not flood the Rules page.
- **Source-gone and source-moved notices are shown, never acted on.** Loosening stays person-only. A notice can still prompt a person to change a rule.
- **A CI template** (GitHub Actions) runs the rescan when cited sources change on the default branch. It files proposals, never adopts, and reports unread sources as a failed step rather than a pass.
- **The template ships with the product:** `gban rules import --ci-template` prints the workflow, so it is versioned with the parsers whose findings it files. The docs link to the command rather than carry a copy.

## Acceptance

- On a fixture repo with a workflow that runs Postgres tests on `db/**`, a `CODEOWNERS` file where one team owns `billing/`, a `.gitattributes` marking generated files, and branch protection requiring two reviews, `gban rules import` files:
  - a `build.engine_evidence` tighten for `db/` on Postgres;
  - an `exclusive_areas` custom-rule proposal for `billing/`;
  - a `build.generated_files` tighten;
  - an EXTERNAL rule for two reviews;
  - guidance plus a gap naming `reviewer_property` for CODEOWNERS review ownership.

  Each cites file, lines and commit. Nothing is filed that the pipeline would refuse as unevaluated.
- With a token that cannot read branch protection, the report lists branch protection as unread and the run does not report clean.
- A `CONTRIBUTING.md` line requiring a layering rule no primitive expresses becomes guidance plus a gap. No rule is filed.
- A `CONTRIBUTING.md` line allowing self-merge produces nothing that loosens review, and the report says why.
- Adopting the batch with one reason gives every rule a history entry naming the run. All start `observing`.
- A rescan after the workflow adds a second engine files one `tighten` proposal and nothing else. A rescan after the workflow is deleted files a source-gone notice and changes no rule.
- Sabotage: let a parser return empty on an unreadable source, and the unread test fails. Let the skill path bypass `propose_rule`, and the citation-refusal test fails.
- Carried from the GRPH-P91 walk (GRPH-1783), walked on the import's fixture project, which has a repo set:
  - An import-run proposal adding a path to `build.generated_files` is accepted, flagged **loosens**, and cannot be batch-adopted; it is adopted alone with its own reason.
  - A proposal citing a file absent at the cited commit is refused, naming the file and the commit.

## Open questions

None open. Settled in the grill (author, 2026-11-24):

- One import run is one project and its repo in v1; cross-repo paths are unread; an org-wide batch is later, premium work (D1).
- A finding matches an adopted rule on primitive and params, not citation; a moved source is reported, not filed (D5).
- A missing forge permission is a report line naming the permission, not a setup step (D1).
- `AGENTS.md`, `CLAUDE.md`, `.cursorrules` and `.github/copilot-instructions.md` are skill sources; findings sit beside them (D1).
- The CI template ships with the product as `gban rules import --ci-template` (D5).
- Prose is read by the customer's own agent; no local-model fallback in v1 (D4).
"""

_P92_D1_HEADING = "D1. Sources and who reads them"
# The D1 the touchpoint test below was written against, taken from the body above rather
# than transcribed beside it, so the two fixtures cannot disagree about what P92 says.
# This is the section GRPH-1895's bounce measured: its sources sit in a markdown table
# row with no verb beside them, and the statement that they are read is five bullets
# further down.
_P92_D1 = prd_svc.section_bodies(_P92_BODY)[_P92_D1_HEADING]

# What the bounce measured: D1's whole proposal was these four, all of them files the
# section reads.
_P92_GUIDANCE = ("AGENTS.md", "CLAUDE.md", ".cursorrules", "CONTRIBUTING.md")


def test_p92_d1_sources_are_reads_not_write_touchpoints(client, auth):
    """The real P92 D1, not a synthetic adjacent-verb fixture (bounce defect 2).

    The first pass at this item passed its own test and still proposed
    ['.cursorrules', 'AGENTS.md', 'CLAUDE.md', 'CONTRIBUTING.md'] on the PRD it was
    filed from, because `_mention_role` stopped looking 80 characters back and the
    table row has no verb in it.
    """
    from app.db import SessionLocal
    from app.services import code_graph

    raw = f"{_P92_D1_HEADING}\n{_P92_D1}"
    for path in _P92_GUIDANCE:
        assert prd_svc._is_read_only_path(raw, path), path
    # Control: the same helper still calls a write a write, so the four results above
    # are not a function that answers "read" to everything.
    assert not prd_svc._is_read_only_path(
        "Create `backend/app/services/rules_import.py` for the parsers.",
        "backend/app/services/rules_import.py")
    # Control: a verb inside a quoted marker is text the section quotes, not work it
    # does. `"DO NOT EDIT" headers` sits nearer `CONTRIBUTING.md` than any read verb, so
    # counting it would paint the path a write again.
    assert prd_svc._is_read_only_path(
        'The skill reads the guidance. Markers say "DO NOT EDIT".\n`CONTRIBUTING.md`',
        "CONTRIBUTING.md")

    body = f"# Rules import\n\n## {_P92_D1_HEADING}\n{_P92_D1}\n\n## Acceptance\n- Each source is read by its parser\n"
    prd = client.post("/api/prds", json={"title": "P92 D1", "body": body},
                      headers=auth).json()
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd["id"]).project_id
    code_graph.describe_code(db, project_id=pid, nodes=[
        {"path": p, "kind": "file", "summary": "agent guidance"} for p in _P92_GUIDANCE
    ])
    db.close()

    dry = decompose(client, auth, prd["id"])
    d1 = {p["section"]: p for p in dry["proposals"]}[_P92_D1_HEADING]
    assert not (set(d1["touchpoints"]) & set(_P92_GUIDANCE))
    assert not (set(e["path"] for e in d1["touchpoint_evidence"]) & set(_P92_GUIDANCE))
    # An absence that reads as a clean pass is the same defect wearing the other sign:
    # with every named path a read, D1 has no write touchpoint and says so.
    assert d1["touchpoints"] == []
    assert _P92_D1_HEADING in dry["no_touchpoints"]
    assert d1["blocked"] is True
    assert "touchpoint" in d1["blocker"]


def test_a_common_noun_defined_as_a_record_links_nobody(client, auth):
    """One ordinary word before "is a record" is a noun, not a name (bounce defect 1).

    "An item is a record" used to make every later section whose prose said "item"
    depend on Model, and docs/prd-20-living-graph.md's "Ours is a record of a codebase"
    defined a record named "Ours". A false dependency silently reorders somebody's drain.
    """
    body = (
        "# Ledger\n\n"
        "## Model\nAn item is a record with a status and an assignee.\n\n"
        "## Build\nThe builder claims an item and moves it on.\n\n"
        "## Graph\nOurs is a record of a codebase that agents are changing.\n\n"
        "## Finish\nThe work that is ours to finish.\n\n"
        "## Audit trail\nAn `Audit` is a record of every change.\n\n"
        "## Run book\nAn import run is a record: project, commit and findings.\n\n"
        "## Replay\nReplay reads the Audit row and files into the import run.\n\n"
        "## Acceptance criteria\n"
        "### Model\n- an item stores a status\n"
        "### Build\n- a claim moves the item\n"
        "### Graph\n- the graph follows the code\n"
        "### Finish\n- the work finishes\n"
        "### Audit trail\n- an audit row lands\n"
        "### Run book\n- a run stores the commit\n"
        "### Replay\n- a replay reads both\n"
    )
    prd = client.post("/api/prds", json={"title": "Nouns", "body": body},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    assert prd_svc._defined_names("An item is a record with a status.") == []
    assert prd_svc._defined_names("Ours is a record of a codebase.") == []
    assert by["Build"]["depends_on"] == []
    assert by["Finish"]["depends_on"] == []
    # Control: a backticked one-word name and a two-word name still link, so this is a
    # guard on ordinary nouns and not a switch that turns record inference off.
    assert [d["section"] for d in by["Replay"]["depends_on"]] == [
        "Audit trail", "Run book"]
    assert [d["matched"] for d in by["Replay"]["depends_on"]] == [
        "Audit", "import run"]


def test_decompose_prd_advertises_the_refusal():
    """The manifest names `split_refused`.

    A caller reading only the tool description has to know an oversized section can come
    back refused rather than `oversized: true` with an empty split — that empty split is
    the quiet absence this item was filed for.
    """
    from app.mcp_server import TOOLS

    tool = next(t for t in TOOLS if t["name"] == "decompose_prd")
    assert "split_refused" in tool["description"]


def test_a_four_letter_plural_heading_still_receives_its_clause(client, auth):
    """`Runs` names a clause that says "run" (bounce, non-blocking).

    The stem floor was 4 letters, so Docs/Logs/Keys/Runs/Bugs matched nothing while
    Reports/Buckets/Sources worked, and a section headed by one of them came back
    blocked for "no acceptance" with its own clause sitting unassigned beside it.
    """
    assert prd_svc._best_subject_section("the run is stored", ["Runs"]) == "Runs"
    assert prd_svc._best_subject_section("a doc explains it", ["Docs"]) == "Docs"

    body = (
        "# Spec\n\n"
        "## Runs\nA run stores the commit.\n\n"
        "## Docs\nA doc explains it.\n\n"
        "## Acceptance\n- the run is stored\n- a doc explains the setting\n"
    )
    prd = client.post("/api/prds", json={"title": "Plurals", "body": body},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    assert by["Runs"]["acceptance"] == ["the run is stored"]
    assert by["Docs"]["acceptance"] == ["a doc explains the setting"]
    assert dry["unassigned_clauses"] == []
    assert dry["no_acceptance"] == []


def test_import_run_dependencies_follow_the_record_not_the_label(client, auth):
    """D4 and D5 file into the import run D3 defines. Mentioning D4, D5, or the command does not.

    The reverse — D3 depends on D4 because the body says "D4", D4 depends on D5 because
    both mention `gban rules import` — is the P92 failure.
    """
    prd = client.post("/api/prds", json={"title": "P92 deps", "body": _P92_SHAPE},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    assert [d["section"] for d in by[_D4]["depends_on"]] == [_D3]
    assert [d["section"] for d in by[_D5]["depends_on"]] == [_D3]
    assert by[_D3]["depends_on"] == []
    assert by[_D1]["depends_on"] == []
    assert by[_D2]["depends_on"] == []
    for section in (_D4, _D5):
        only = by[section]["depends_on"][0]
        assert only["matched"] == "import run"
        assert "record" in only["why"]
        assert "gban rules import" not in only["matched"]
    assert dry["link_cycles"] == []


def test_a_route_one_section_defines_is_what_the_caller_depends_on(client, auth):
    body = (
        "# API\n\n"
        "## Writer\n"
        "Defines the route `POST /api/imports`.\n\n"
        "## Caller\n"
        "Posts each finding to `POST /api/imports`.\n\n"
        "## Acceptance\n### Writer\n- the route exists\n### Caller\n- a post lands\n"
    )
    prd = client.post("/api/prds", json={"title": "Route", "body": body}, headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    assert [d["section"] for d in by["Caller"]["depends_on"]] == ["Writer"]
    assert by["Writer"]["depends_on"] == []
    only = by["Caller"]["depends_on"][0]
    assert only["matched"] == "POST /api/imports"
    assert "route" in only["why"]


# The real GRPH-P99 §3, verbatim (`get_prd GRPH-P99` v1.0, body_hash 8947bf5b1c8e645f) —
# the section GRPH-1910 was filed from. Two `###` pieces, Server (backend + docs) and Bell
# (web), and a preamble that names no path: every path a piece can claim, its piece names.
_P99_S3_HEADING = "3. The server alert"
_P99_S3 = """\
Recipients: the PRD owner, falling back to the project's planners. The project is the PRD record's own; a PRD id that does not resolve in the caller's project is refused and alerts no one. There is at most one live drain alert per PRD (D6). The alert clears on `working` (D7): any open item ready or a live child.

### Server

`until` posts the notice as a fleet event (`POST /api/fleet/drain-notices` in `backend/app/routers/fleet.py`), naming the PRD, the outcome, and for a stall the open items with their reasons. The server turns it into an Alert with kind `drain_drained` or `drain_stalled`, on the same bell and Web Push path as `response_needed` (`backend/app/services/alerts.py`, `backend/app/services/push.py`). A drain alert has no wait item, so the `alerts` row gains a nullable `prd_id` (migration in `backend/alembic/versions/`), and `alert_dict` returns the PRD key for it. A new notice, including a reason change over the same open items, updates the live row in place. Web Push fires only when the outcome kind changes or 30 minutes after the last push for that PRD. A post identical to the server's last notice changes nothing. The route is listed in `docs/api-reference.md` and probed in `backend/tests/test_cross_tenant_writes.py`.

Acceptance:
- Posting a `drained` event writes one `drain_drained` alert for the PRD owner, returned by `GET /api/me/alerts` and sent by Web Push.
- Posting a `stalled` event writes a `drain_stalled` alert whose body lists each open item and its reason.
- Posting the same `stalled` event twice leaves one alert and sends one push.
- A `stalled` event with the same items but a changed reason updates the live alert body and sends no push inside 30 minutes.
- `stalled` → `drained` replaces the row and pushes.
- A later `working` event for the same PRD sets `cleared_at` on the live drain alert.
- A PRD with no owner alerts the project planners.
- An agent key from another project cannot post a drain event for this PRD.
- Backend suite on SQLite and Postgres passes. The migration adds the nullable column and leaves existing `response_needed` rows unchanged.

### Bell

`web/src/components/shell/AlertsBell.tsx` renders a drain alert with its outcome ("Drained" or "Stalled") and links it to the PRD page instead of a Triage item. `web/src/lib/types.ts` gains the two kinds.

Acceptance:
- A `drain_stalled` row in the bell shows "Stalled", the PRD key and the body, and its link opens the PRD page.
- A `drain_drained` row shows "Drained" and links to the PRD page.
- A `response_needed` row still links to Triage as before (`web/src/__tests__/alerts.test.tsx`).
- `pnpm typecheck` and the web tests pass."""

# The caller's list, as one decompose got it: thirteen paths across backend, web and
# docs, in an order that interleaves them so "in the order given" is a real assertion.
# docs/ is not an area of its own (GRPH-2111), so the fleet path is the third tree that
# makes the section oversized and the split offered; no piece names it.
_P99_GIVEN = [
    "backend/app/routers/fleet.py",
    "web/src/components/shell/AlertsBell.tsx",
    "backend/app/services/alerts.py",
    "docs/api-reference.md",
    "web/src/lib/types.ts",
    "backend/app/services/push.py",
    "backend/app/models/__init__.py",
    "backend/alembic/versions/",
    "web/src/__tests__/alerts.test.tsx",
    "backend/tests/test_cross_tenant_writes.py",
    "docs/mcp.md",
    "web/src/lib/api.ts",
    "backend/tests/test_alerts.py",
    "fleet/gbfleet/until.py",
]
# What each piece's own text names, in `_P99_GIVEN` order.
_P99_SERVER = [
    "backend/app/routers/fleet.py",
    "backend/app/services/alerts.py",
    "docs/api-reference.md",
    "backend/app/services/push.py",
    "backend/alembic/versions/",
    "backend/tests/test_cross_tenant_writes.py",
]
_P99_BELL = [
    "web/src/components/shell/AlertsBell.tsx",
    "web/src/lib/types.ts",
    "web/src/__tests__/alerts.test.tsx",
]
# Named by no piece: reported, and on neither child.
_P99_UNPLACED = [
    "backend/app/models/__init__.py",
    "docs/mcp.md",
    "web/src/lib/api.ts",
    "backend/tests/test_alerts.py",
    "fleet/gbfleet/until.py",
]


def _p99_prd(client, auth) -> dict:
    body = f"# Drain outcome notices\n\n## {_P99_S3_HEADING}\n{_P99_S3}\n"
    return client.post("/api/prds", json={"title": "P99 §3", "body": body},
                       headers=auth).json()


def _p99_section(client, auth, touchpoints: dict) -> dict:
    """§3's proposal, decomposed as a service call because REST takes no `touchpoints`."""
    from app.db import SessionLocal

    prd = _p99_prd(client, auth)
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]),
                                touchpoints=touchpoints)
    finally:
        db.close()
    return next(p for p in out["proposals"] if p["section"] == _P99_S3_HEADING)


def test_p99_pieces_get_only_the_given_paths_their_own_text_names(client, auth):
    """Server gets backend + docs, Bell gets web, and neither gets the other's.

    Both sub_items used to come back with all thirteen paths (`sub_tps = list(given)`),
    which is why the split existed and still did no work: the Bell child could edit the
    migration and the Server child the bell. A given path no piece names is reported on
    the proposal rather than copied onto every piece.
    """
    s3 = _p99_section(client, auth, {_P99_S3_HEADING: _P99_GIVEN})
    assert s3["oversized"] is True
    assert [s["heading"] for s in s3["sub_items"]] == ["Server", "Bell"]
    by = {s["heading"]: s for s in s3["sub_items"]}

    assert by["Server"]["touchpoints"] == _P99_SERVER
    assert by["Bell"]["touchpoints"] == _P99_BELL
    assert not (set(by["Server"]["touchpoints"]) & set(_P99_BELL))
    assert not (set(by["Bell"]["touchpoints"]) & set(_P99_SERVER))
    assert s3["unassigned_touchpoints"] == _P99_UNPLACED

    # Each piece is claimable on its own: its own paths, and the acceptance list its own
    # text carries (`Acceptance:` inline, which `parse_acceptance` reads at filing time).
    assert by["Server"]["blocker"] == "" and by["Bell"]["blocker"] == ""
    assert "Posting a `drained` event" in by["Server"]["description"]
    assert "renders a drain alert" in by["Bell"]["description"]
    # The section's own proposal still carries every path the caller gave, so a caller
    # that files the section whole loses nothing by the split being offered.
    assert s3["touchpoints"] == _P99_GIVEN


def test_filing_a_split_gives_each_item_only_its_own_paths(client, auth):
    """create=True: the distribution has to reach the filed rows, not only the proposal.

    The defect was read off a dry run, but the harm is on the item a child claims — the
    Bell child holding the migration path is what lets it edit another tree.
    """
    from app.db import SessionLocal
    from app.services import items as items_svc
    from tests.prd_approve import approve_id

    prd = _p99_prd(client, auth)
    approve_id(prd["id"])
    db = SessionLocal()
    out = prd_svc.decompose(
        db, prd_svc.get_prd(db, prd["id"]), create=True,
        splits={_P99_S3_HEADING: ["Server", "Bell"]},
        touchpoints={_P99_S3_HEADING: _P99_GIVEN})
    rows = {r.title: r for r in (db.get(items_svc.Item, i) for i in out["created"])}
    server = rows[f"Implement: {_P99_S3_HEADING} — Server"]
    bell = rows[f"Implement: {_P99_S3_HEADING} — Bell"]
    assert server.touchpoints == _P99_SERVER
    assert bell.touchpoints == _P99_BELL
    assert not (set(server.touchpoints) & set(_P99_BELL))
    assert not (set(bell.touchpoints) & set(_P99_SERVER))
    # Claimable, and split-linked to each other, so the drain takes them one at a time.
    assert {server.status, bell.status} == {"backlog"}
    assert {server.blocker, bell.blocker} == {""}
    db.close()


def test_a_piece_key_gives_one_piece_its_own_paths(client, auth):
    """`touchpoints={"<section> — <piece heading>": [...]}` wins for that piece.

    The pieces with no key of their own are still served from the section-level list, so
    the key is a correction and not a switch that turns distribution off. A given path
    the override displaces is reported: it is on no item, which the reply has to say.
    """
    # The key is matched on `_section_key`, so the dash, the spacing and the section
    # number are the caller's to write. A section-level key is not a piece key.
    assert prd_svc._piece_override(
        {"3. The server alert - Bell": ["web/src/Bell.tsx"]},
        _P99_S3_HEADING, "Bell") == ["web/src/Bell.tsx"]
    assert prd_svc._piece_override(
        {"the server alert—server": ["backend/app/x.py"]},
        _P99_S3_HEADING, "Server") == ["backend/app/x.py"]
    assert prd_svc._piece_override({_P99_S3_HEADING: _P99_GIVEN},
                                   _P99_S3_HEADING, "Bell") is None

    own = ["web/src/features/alerts/DrainAlert.tsx"]
    s3 = _p99_section(client, auth, {
        _P99_S3_HEADING: _P99_GIVEN,
        f"{_P99_S3_HEADING} — Bell": own,
    })
    by = {s["heading"]: s for s in s3["sub_items"]}
    assert by["Bell"]["touchpoints"] == own
    assert by["Server"]["touchpoints"] == _P99_SERVER
    assert s3["unassigned_touchpoints"] == [
        "web/src/components/shell/AlertsBell.tsx",
        "web/src/lib/types.ts",
        "backend/app/models/__init__.py",
        "web/src/__tests__/alerts.test.tsx",
        "docs/mcp.md",
        "web/src/lib/api.ts",
        "backend/tests/test_alerts.py",
        "fleet/gbfleet/until.py",
    ]


def test_a_piece_no_given_path_names_proposes_its_own(client, auth):
    """A piece whose text names none of the given paths is proposed on by its own text.

    GRPH-1910 left such a piece empty and blocked; GRPH-2123 had it inherit the whole
    given list. GRPH-2510 found that inheritance handing every P127 part the section's
    paths whatever the part named: the Bell piece names the bell, so it gets the bell's
    files, not the server's. A piece whose text places nothing still inherits
    (`test_a_piece_that_places_nothing_inherits_and_is_named`). The piece that names given
    paths still gets those, and a given path no piece claims is reported, not lost.
    """
    given = ["backend/app/routers/fleet.py", "docs/api-reference.md",
             "web/src/lib/api.ts", "fleet/gbfleet/until.py"]
    s3 = _p99_section(client, auth, {
        # Three trees, so the section is oversized and the split is offered; only the
        # Bell piece names none of them.
        _P99_S3_HEADING: given,
    })
    by = {s["heading"]: s for s in s3["sub_items"]}
    assert "web/src/components/shell/AlertsBell.tsx" in by["Bell"]["touchpoints"]
    assert not set(by["Bell"]["touchpoints"]) & set(given), by["Bell"]["touchpoints"]
    assert by["Bell"]["touchpoints_inherited"] is False
    assert "no touchpoints" not in by["Bell"]["blocker"]
    assert by["Server"]["blocker"] == ""
    assert by["Server"]["touchpoints_inherited"] is False
    # The given paths it names first, then what its own text places.
    assert by["Server"]["touchpoints"][:2] == [
        "backend/app/routers/fleet.py", "docs/api-reference.md"]
    assert not set(by["Server"]["touchpoints"][2:]) & set(given)
    assert s3["touchpoints_inherited_pieces"] == []
    # The given paths neither piece names are on no item, and the reply says so.
    assert s3["unassigned_touchpoints"] == ["web/src/lib/api.ts", "fleet/gbfleet/until.py"]


def test_unassigned_touchpoints_is_null_when_nothing_was_distributed(client, auth):
    """No split, no distribution: null, not an empty list that reads as all-placed.

    The section item carries every given path here. `[]` would say the pieces claimed
    them all, and there are no pieces.
    """
    body = (
        "# Spec\n\n## Small\none thing, in `backend/app/small.py`\n\n"
        "## Acceptance\n### Small\n- small is done\n"
    )
    prd = client.post("/api/prds", json={"title": "No split", "body": body},
                      headers=auth).json()
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), touchpoints={
            "Small": ["backend/app/small.py", "web/src/Small.tsx"]})
    finally:
        db.close()
    small = out["proposals"][0]
    assert small["sub_items"] == []
    assert small["unassigned_touchpoints"] is None
    assert small["touchpoints"] == ["backend/app/small.py", "web/src/Small.tsx"]


def test_a_directory_node_does_not_crowd_out_the_files_named_under_it(client, auth, monkeypatch):
    """P99 §3's graph shape: five slots, four of them containers (GRPH-1910).

    A directory node satisfies `path in text` as a prefix of every file named beneath it,
    so the proposal was [`backend/alembic`, `backend/alembic/versions`, `backend/app`,
    `backend/app/routers`, `backend/app/routers/fleet.py`] and `_TP_MAX` truncated the
    files the section actually named. A container with nothing named under it is still
    proposed — "a migration in `backend/alembic/versions/`" is the write target.
    """
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *_a, **_k: [])

    # The predicate on its own, with the control that keeps it from being "drop every
    # directory": the second path is the same shape and must survive.
    assert prd_svc._shadowed_directory("backend/app", "in `backend/app/routers/fleet.py`", [])
    assert not prd_svc._shadowed_directory(
        "backend/alembic/versions", "a migration in `backend/alembic/versions/`", [])
    # A matched node under it is the other signal: `docs` matches on the bare word, and
    # the file under it is what the section named.
    assert prd_svc._shadowed_directory(
        "docs", "see docs and `api-reference.md`", ["docs/api-reference.md"])

    body = (
        "# Drain notices\n\n## Alert\n"
        "`until` posts to `backend/app/routers/fleet.py`, on the alert path in "
        "`backend/app/services/alerts.py`. A migration in `backend/alembic/versions/`. "
        "The route is listed in `docs/api-reference.md`.\n\n"
        "## Acceptance\n- the route posts an alert\n"
    )
    prd = client.post("/api/prds", json={"title": "Dirs", "body": body}, headers=auth).json()
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd["id"]).project_id
    code_graph.describe_code(db, project_id=pid, nodes=[
        {"path": "backend/alembic", "kind": "module", "summary": "migrations"},
        {"path": "backend/alembic/versions", "kind": "module", "summary": "migration files"},
        {"path": "backend/app", "kind": "module", "summary": "the app"},
        {"path": "backend/app/routers", "kind": "module", "summary": "routers"},
        {"path": "backend/app/routers/fleet.py", "kind": "file", "summary": "fleet routes"},
        {"path": "backend/app/services/alerts.py", "kind": "file", "summary": "alerts"},
        {"path": "backend/tests/test_alerts.py", "kind": "file", "summary": "alerts tests"},
        {"path": "docs/api-reference.md", "kind": "doc", "summary": "the REST surface"},
    ])
    db.close()

    dry = decompose(client, auth, prd["id"])
    alert = {p["section"]: p for p in dry["proposals"]}["Alert"]
    assert set(alert["touchpoints"]) == {
        "backend/alembic/versions",
        "backend/app/routers/fleet.py",
        "backend/app/services/alerts.py",
        "backend/tests/test_alerts.py",
        "docs/api-reference.md",
    }


def test_truncation_keeps_named_files_ahead_of_search_hits(client, auth, monkeypatch):
    """`_TP_MAX` cuts the weakest signal first, and a score cannot smuggle a shadow back.

    Four named files, one container the section named only as their prefix, and three
    search hits over the floor. Every named file keeps its slot; the container is out —
    including on a 0.99 score, which is how it would otherwise come straight back — and
    the one leftover slot goes to a search hit.
    """
    from app.db import SessionLocal
    from app.services import code_graph

    def fake_search(_db, _query, _project_id, top_k=5):
        return [
            (SimpleNamespace(path="backend/app"), 0.99),
            (SimpleNamespace(path="fleet/src/gbfleet/until.py"), 0.95),
            (SimpleNamespace(path="web/src/lib/api.ts"), 0.91),
        ][:top_k]

    monkeypatch.setattr("app.services.code_graph.search_code", fake_search)

    body = (
        "# Drain notices\n\n## Alert\n"
        # No backticked `until`: since GRPH-1906 that name resolves to until.py on its own
        # and fills the last slot, so the score guard would go untested.
        "The drain posts to `backend/app/routers/fleet.py`. The server writes an alert in "
        "`backend/app/services/alerts.py` and pushes it from `backend/app/services/push.py`, "
        "probed in `backend/tests/test_cross_tenant_writes.py`.\n\n"
        "## Acceptance\n- the route posts an alert\n"
    )
    prd = client.post("/api/prds", json={"title": "Slots", "body": body}, headers=auth).json()
    db = SessionLocal()
    pid = db.get(prd_svc.Prd, prd["id"]).project_id
    code_graph.describe_code(db, project_id=pid, nodes=[
        {"path": "backend/app", "kind": "module", "summary": "the app"},
        {"path": "backend/app/routers/fleet.py", "kind": "file", "summary": "fleet routes"},
        {"path": "backend/app/services/alerts.py", "kind": "file", "summary": "alerts"},
        {"path": "backend/app/services/push.py", "kind": "file", "summary": "web push"},
        {"path": "backend/tests/test_alerts.py", "kind": "file", "summary": "alerts tests"},
        {"path": "backend/tests/test_push.py", "kind": "file", "summary": "push tests"},
        {"path": "backend/tests/test_cross_tenant_writes.py", "kind": "file", "summary": "probes"},
        {"path": "fleet/src/gbfleet/until.py", "kind": "file", "summary": "the drain loop"},
        {"path": "web/src/lib/api.ts", "kind": "file", "summary": "api client"},
    ])
    db.close()

    dry = decompose(client, auth, prd["id"])
    touch = {p["section"]: p for p in dry["proposals"]}["Alert"]["touchpoints"]
    assert "backend/app" not in touch
    assert touch[:4] == [
        "backend/app/routers/fleet.py",
        "backend/app/services/alerts.py",
        "backend/app/services/push.py",
        "backend/tests/test_cross_tenant_writes.py",
    ]
    # The cap's leftover slot is still the search hit. Sibling tests the graph
    # describes for the services the section named are added after it (GRPH-2712).
    assert touch[4] == "fleet/src/gbfleet/until.py"
    assert touch[5:] == ["backend/tests/test_alerts.py", "backend/tests/test_push.py"]


def test_the_p92_fixture_is_the_real_p92_body():
    """`_P92_BODY` is GRPH-P92 v1.1 byte for byte, not a shape that resembles it.

    GRPH-1895 shipped against the synthetic `_P92_SHAPE` above and its own commit recorded
    the real PRD as unchanged at 8 of 15 clauses: the fixtures passed while P92 still
    filed nothing claimable. The hash is the one check a lookalike fixture cannot satisfy,
    so the two tests below stay pointed at the PRD the defect was found on.
    """
    assert prd_svc.body_hash(_P92_BODY) == "49ef50d796f3048e"
    # The D1 the touchpoint test above pins is a slice of the same body, so the two
    # fixtures cannot drift apart into two different ideas of what P92 says.
    assert _P92_D1 == prd_svc.section_bodies(_P92_BODY)[_P92_D1_HEADING]


def test_a_clauses_sub_list_is_part_of_that_clause():
    """P92's first clause ends "files:" and then lists the five proposals the run files.

    One clause, not six. Flattened, the parent reached its task truncated at "files:" and
    each of the five children came back in `unassigned_clauses`, so the requirement was
    filed without the list of what it requires and five lines of it were nobody's
    (GRPH-1905).
    """
    clauses = [c for c, _group in prd_svc.acceptance_clauses(_P92_BODY)]
    # Eight items at the top level of P92's Acceptance. The flat count was 15: the seven
    # indented lines under two of them were being read as clauses in their own right.
    assert len(clauses) == 8

    first = next(c for c in clauses if c.startswith("On a fixture repo"))
    lines = first.splitlines()
    assert lines[0].endswith("`gban rules import` files:")
    assert [line.strip() for line in lines[1:6]] == [
        "- a `build.engine_evidence` tighten for `db/` on Postgres;",
        "- an `exclusive_areas` custom-rule proposal for `billing/`;",
        "- a `build.generated_files` tighten;",
        "- an EXTERNAL rule for two reviews;",
        "- guidance plus a gap naming `reviewer_property` for CODEOWNERS review ownership.",
    ]
    # Still indented, so the task's Acceptance renders the nested list the PRD had rather
    # than six siblings.
    assert all(line.startswith("  - ") for line in lines[1:6])
    # The indented paragraph after the sub-list is the same item's continuation, and it is
    # a requirement in its own right — dropping it would lose "each cites file, lines and
    # commit" from every task.
    assert lines[6].strip().startswith("Each cites file, lines and commit.")

    carried = next(c for c in clauses if c.startswith("Carried from the GRPH-P91 walk"))
    assert len(carried.splitlines()) == 3

    # No child survives as a clause of its own. This is the assertion the sabotage in the
    # item's third clause flattens: put the sub-lists back as separate clauses and it, and
    # the count above, go red.
    for child in (
        "a `build.engine_evidence` tighten for `db/` on Postgres;",
        "an `exclusive_areas` custom-rule proposal for `billing/`;",
        "a `build.generated_files` tighten;",
        "an EXTERNAL rule for two reviews;",
        "guidance plus a gap naming `reviewer_property` for CODEOWNERS review ownership.",
        "A proposal citing a file absent at the cited commit is refused, naming the file "
        "and the commit.",
    ):
        assert child not in clauses, child


def test_p92_real_body_leaves_no_clause_unassigned_and_no_section_unfed(client, auth):
    """The decompose GRPH-1905 was filed from: every clause placed, D1 and D2 both fed.

    Before, 7 of the 15 flattened lines mapped to no section, and D1 and D2 came back
    `no_acceptance` — so all five proposals were blocked though clauses exercise both.

    Neither section is reachable from its heading, which is why the fixture has to be the
    real body. D1 is "Sources and who reads them" and the clause that exercises it says
    "a token that cannot read branch protection … the run does not report clean": one
    subject word, which D3's heading also carries and outranks on hit count. D2 is "Three
    buckets" and no clause says "bucket". What places them is the section's own prose
    restating the clause — D1's bullet on a missing forge permission, D2's definition of
    the guidance-plus-gap bucket — and neither is in a synthetic shape.

    An empty `unassigned_clauses` here is not a switch that always answers empty: the same
    call on `_P92_SHAPE` still reports "The moon is cheese", in
    test_a_flat_acceptance_list_maps_onto_the_section_it_names.
    """
    prd = client.post("/api/prds", json={"title": "P92", "body": _P92_BODY},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    assert set(by) == {_D1, _D2, _D3, _D4, _D5}

    assert dry["unassigned_clauses"] == []
    assert dry["no_acceptance"] == []
    for section, proposal in by.items():
        assert proposal["acceptance"], section
        assert "acceptance" not in (proposal["blocker"] or ""), section

    # The two clauses the item named, on the two sections it named them for.
    assert any(c.startswith("With a token that cannot read branch protection")
               for c in by[_D1]["acceptance"]), by[_D1]["acceptance"]
    assert any(c.startswith("A `CONTRIBUTING.md` line requiring a layering rule")
               for c in by[_D2]["acceptance"]), by[_D2]["acceptance"]

    # The sub-list reaches the task that has to build it, still attached and still nested.
    holder = next(s for s in by
                  if any(c.startswith("On a fixture repo") for c in by[s]["acceptance"]))
    described = by[holder]["description"]
    assert "  - an EXTERNAL rule for two reviews;" in described
    assert "  Each cites file, lines and commit." in described
# ── GRPH-1906: on P92's real body every proposal was blocked for "no touchpoints" ────
#
# These run on `_P92_BODY` above: the whole real GRPH-P92 v1.1 body (body_hash
# 49ef50d796f3048e), not a shape beside it. The dry run that filed the item ran on that
# body, and a synthetic fixture is what let the previous pass report green while the real
# PRD still filed nothing claimable.

# The graph the dry run had. Paths are this repo's, and the summaries marked "live" were read
# back off the instance at revision 61bf37fa on 2026-11-24. Two groups are not live and say
# so: the `propose_rule` SYMBOL node, which the instance does not describe yet and which is
# the shape `describe_code` writes for one, and the CLI siblings a `gban rules` create is
# placed beside. The read-only paths D1 names are here so their exclusion is measured.
_P92_GRAPH = [
    {"path": "backend/app/services/rule_proposals.py", "kind": "file", "name": "",
     "summary": "Rule proposals: a cited, direction-checked suggestion a project can adopt "
                "(GRPH-1775 / P91 D2, D3)."},  # live
    {"path": "backend/app/services/rule_toggles.py", "kind": "file", "name": "rule_toggles.py",
     "summary": "Library rule toggles (GRPH-1262 / PRD-P63 §8, S2a): state and params, "
                "layered."},  # live
    {"path": "backend/app/services/rules_recommend.py", "kind": "file",
     "name": "rules_recommend.py",
     "summary": "Recommended rules (GRPH-1160 / PRD-P61 §5): rules a project's own evidence "
                "implies."},  # live
    {"path": "backend/tests/test_rule_engine_evidence.py", "kind": "file",
     "name": "test_rule_engine_evidence.py",
     "summary": "PRD-P63 §6 primitive 4/7 (GRPH-1271): `build.engine_evidence`, the "
                "`evidence_required` primitive bound to a library rule."},  # live
    {"path": "backend/alembic/versions/0167_rule_toggles.py", "kind": "file",
     "name": "0167_rule_toggles.py",
     "summary": "`rule_toggles`: per-scope state and params for library rules (GRPH-1262, "
                "PRD-P63 D4)."},  # live
    {"path": "web/src/features/rules/StageProposals.tsx", "kind": "file", "name": "",
     "summary": "One row per stage: how many proposals are open for it, with a link to the "
                "proposals strip"},  # live
    {"path": "web/src/features/rules/LibraryRuleControls.tsx", "kind": "file",
     "name": "LibraryRuleControls.tsx",
     "summary": "Library rule toggles on the Rules inspector (GRPH-1268 / PRD-P63 §8, "
                "S2c)."},  # live
    # Not live: the instance describes few symbols. This is the node `describe_code` writes
    # for one, and it is what D4's `propose_rule` resolves through when the graph has it.
    {"path": "backend/app/services/rule_proposals.py::propose_rule", "kind": "symbol",
     "name": "propose_rule", "summary": "File a cited proposal for a rule."},
    # Not live summaries; real paths. The package a `gban rules` module is created beside.
    {"path": "cli/src/gban/cli.py", "kind": "file", "name": "cli.py",
     "summary": "The `gban` command line: one act, one module."},
    {"path": "cli/src/gban/scan.py", "kind": "file", "name": "scan.py",
     "summary": "`gban scan`: run the code-health scanners and record the result."},
    # What D1 reads. Each must stay out of the proposal.
    {"path": "AGENTS.md", "kind": "doc", "name": "AGENTS.md", "summary": "Agent guide."},
    {"path": "CLAUDE.md", "kind": "doc", "name": "CLAUDE.md", "summary": "Agent guide."},
    {"path": "CONTRIBUTING.md", "kind": "doc", "name": "CONTRIBUTING.md",
     "summary": "Contributor guide."},
    {"path": ".cursorrules", "kind": "config", "name": ".cursorrules",
     "summary": "Editor agent rules."},
    {"path": ".gitattributes", "kind": "config", "name": ".gitattributes",
     "summary": "Generated-file markers."},
    {"path": ".github/workflows/ci.yml", "kind": "config", "name": "ci.yml",
     "summary": "The CI workflows."},
    # GRPH-1937: the files whose entries MENTION the rule ids P92 names, and what they
    # import. Summaries and edges live at revision 47f3f7b0 (2026-11-25). Each mention is a
    # test or a consumer; the ids are defined in `rule_toggles.py`, whose entry names none.
    {"path": "backend/tests/test_done_predicates_rule.py", "kind": "file",
     "name": "test_done_predicates_rule.py",
     "summary": "GRPH-1426: the `merge.done_predicates` rule — per-project predicates `done` "
                "requires."},  # live
    {"path": "backend/tests/test_exclusive_areas_rule.py", "kind": "file",
     "name": "test_exclusive_areas_rule.py",
     "summary": "GRPH-1423: the `plan.exclusive_areas` rule — which file areas are exclusive, "
                "per project."},  # live
    {"path": "backend/tests/test_rule_distinct_vendor.py", "kind": "file",
     "name": "test_rule_distinct_vendor.py",
     "summary": "PRD-P63 §6 primitive 2/7 (GRPH-1269): `review.distinct_vendor`, the "
                "`reviewer_property` primitive bound to a library rule."},  # live
    {"path": "fleet/src/gbfleet/supervisor.py", "kind": "file", "name": "supervisor",
     "summary": "The fleet supervisor. _generated_rule returns the configured "
                "build.generated_files paths, whether the rule is observing, and why it was "
                "not read. The undeclared-file hold still applies the built-in list while "
                "the rule is observing."},  # live
    {"path": "fleet/tests/test_generated_files_rule.py", "kind": "file",
     "name": "test_generated_files_rule.py",
     "summary": "The undeclared-file hold and check-touchpoints agree on "
                "build.generated_files."},  # live (first sentence)
    {"path": "backend/app/services/rules.py", "kind": "file", "name": "rules",
     "summary": "The refusal rule registry. review.dependencies_done is the sign-off refusal "
                "for an open dependency link."},  # live
    {"path": "backend/app/services/rule_pack.py", "kind": "file", "name": "rule_pack.py",
     "summary": "Signed rule packs."},
    {"path": "backend/app/services/items.py", "kind": "file", "name": "items.py",
     "summary": "Items."},
    {"path": "backend/app/services/fleet.py", "kind": "file", "name": "fleet.py",
     "summary": "The fleet."},
    {"path": "backend/app/db.py", "kind": "file", "name": "db.py", "summary": "Sessions."},
    {"path": "backend/app/config.py", "kind": "file", "name": "config.py",
     "summary": "Settings."},
    {"path": "backend/app/models/__init__.py", "kind": "file", "name": "__init__.py",
     "summary": "The ORM models."},
    {"path": "backend/app/routers/rules.py", "kind": "file", "name": "rules.py",
     "summary": "The rules routes."},
    {"path": "fleet/src/gbfleet/touchpoints.py", "kind": "file", "name": "touchpoints",
     "summary": "Touchpoint matching."},
    {"path": "fleet/src/gbfleet/cli.py", "kind": "file", "name": "cli",
     "summary": "The gbfleet command line."},
]

# Live at 47f3f7b0: each mention's own imports, and the registry building on the toggles.
_P92_EDGES = [
    *({"src": "backend/tests/test_done_predicates_rule.py", "dst": d, "type": "imports"}
      for d in ("backend/app/config.py", "backend/app/db.py", "backend/app/services/__init__.py",
                "backend/app/services/items.py", "backend/app/services/rule_toggles.py",
                "backend/app/services/rules.py")),
    *({"src": "backend/tests/test_rule_engine_evidence.py", "dst": d, "type": "imports"}
      for d in ("backend/app/models/__init__.py", "backend/app/services/items.py",
                "backend/app/services/rule_pack.py", "backend/app/services/rule_toggles.py",
                "backend/app/services/rules.py")),
    *({"src": "backend/tests/test_exclusive_areas_rule.py", "dst": d, "type": "imports"}
      for d in ("backend/app/db.py", "backend/app/services/fleet.py",
                "backend/app/services/rule_toggles.py", "backend/app/services/rules.py")),
    *({"src": "backend/tests/test_rule_distinct_vendor.py", "dst": d, "type": "imports"}
      for d in ("backend/app/models/__init__.py", "backend/app/services/fleet.py",
                "backend/app/services/rule_pack.py", "backend/app/services/rule_toggles.py",
                "backend/app/services/rules.py")),
    *({"src": "fleet/tests/test_generated_files_rule.py", "dst": d, "type": "imports"}
      for d in ("fleet/src/gbfleet/supervisor.py", "fleet/src/gbfleet/touchpoints.py",
                "fleet/src/gbfleet/cli.py")),
    {"src": "fleet/src/gbfleet/supervisor.py", "dst": "fleet/tests/test_generated_files_rule.py",
     "type": "tested_by"},
    {"src": "fleet/src/gbfleet/supervisor.py", "dst": "fleet/src/gbfleet/touchpoints.py",
     "type": "imports"},
    *({"src": "backend/app/services/rules.py", "dst": d, "type": "imports"}
      for d in ("backend/app/services/items.py", "backend/app/services/rule_toggles.py")),
    *({"src": "backend/app/services/rule_toggles.py", "dst": d, "type": "imports"}
      for d in ("backend/app/config.py", "backend/app/services/rule_pack.py")),
    *({"src": "backend/app/services/rule_pack.py", "dst": d, "type": "imports"}
      for d in ("backend/app/services/rule_toggles.py", "backend/app/services/rules.py")),
    {"src": "backend/app/services/items.py", "dst": "backend/app/services/rule_toggles.py",
     "type": "imports"},
]

_P92_READ_ONLY = ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", ".gitattributes",
                  ".cursorrules", ".github/copilot-instructions.md",
                  ".github/workflows/ci.yml")


def _quiet_semantic(monkeypatch):
    """Empty semantic hits, which is what the live box gives P92.

    Measured 2026-11-24 on the instance at revision 61bf37fa: a whole-section query peaks at
    0.71, and even an exact symbol-name query (`area_matches`) peaks at 0.72 — under
    `_TP_SCORE_FLOOR`, and none of those paths is named in the section, so the tier proposes
    nothing. An empty hit list is that result without an embedder in the test.
    """
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _describe(pid, nodes, edges=None):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        code_graph.describe_code(db, project_id=pid, nodes=nodes, edges=edges or [])
    finally:
        db.close()


def _project_of(prd_id):
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        return db.get(prd_svc.Prd, prd_id).project_id
    finally:
        db.close()


def _ns(path, kind="file", name="", summary=""):
    """A code-graph node, the shape `list_nodes` hands `propose_touchpoints`."""
    return SimpleNamespace(path=path, kind=kind, name=name, summary=summary)


def _es(src, dst, type_="imports"):
    """A code-graph edge, the shape `list_edges` hands `propose_touchpoints`."""
    return SimpleNamespace(src=src, dst=dst, type=type_)


def test_p92_real_body_files_a_touchpoint_for_every_section(client, auth, monkeypatch):
    """The dry run that filed GRPH-1906, on the body it was filed from.

    Every proposal came back `blocked: true` with `touchpoints: []`, which hands the split
    back to a person. Each section names something the graph can place — D1 `rules_recommend`
    and `build.engine_evidence`, D2 the same rule id, D3 the Rules page (it names no path and
    nothing backticked at all), D4 `propose_rule` and `gban rules import`, D5 that command
    again — and nothing it names only to read is proposed.

    Acceptance-clause assignment is GRPH-1905's item, so `blocked` itself is not asserted
    here: this test owns the "no touchpoints" half of it.
    """
    _quiet_semantic(monkeypatch)
    # The fixture really is the PRD: its D1 slice is the D1 the last pass pinned verbatim.
    assert prd_svc.section_bodies(_P92_BODY)[_P92_D1_HEADING].strip() == _P92_D1.strip()

    prd = client.post("/api/prds", json={"title": "P92 real", "body": _P92_BODY},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), _P92_GRAPH, _P92_EDGES)
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p for p in dry["proposals"]}
    assert set(by) == {_D1, _D2, _D3, _D4, _D5}
    assert dry["no_touchpoints"] == []
    for section, proposal in by.items():
        assert proposal["touchpoints"], section
        assert "no touchpoints" not in (proposal["blocker"] or ""), section
        assert not (set(proposal["touchpoints"]) & set(_P92_READ_ONLY)), section
        assert not ({e["path"] for e in proposal["touchpoint_evidence"]}
                    & set(_P92_READ_ONLY)), section

    # A backticked symbol the section does not also name as a file is proposed as
    # `path::name` (GRPH-2609). The evidence is still the symbol-definition sentence.
    d4 = {e["path"]: e for e in by[_D4]["touchpoint_evidence"]}
    defined = d4["backend/app/services/rule_proposals.py::propose_rule"]
    assert "propose_rule" in defined["evidence"]
    assert "a symbol this file defines" in defined["evidence"]
    assert defined["create"] is False
    # D1's `rules_recommend` is the file-name tier, and D2's rule id the graph-entry tier:
    # each tier says which of them placed the path, so dropping one is visible.
    d1 = {e["path"]: e for e in by[_D1]["touchpoint_evidence"]}
    assert "which is this file" in d1["backend/app/services/rules_recommend.py"]["evidence"]

    # The module the command needs does not exist: a create beside its existing siblings,
    # marked as a create so a caller does not go looking for a file that is not there.
    created = d4["cli/src/gban/rules.py"]
    assert created["create"] is True
    assert "create" in created["evidence"] and "cli/src/gban" in created["evidence"]
    assert "cli/src/gban/rules.py" in by[_D5]["touchpoints"]

    # A rule id resolves through the graph too, with the id in its evidence — to the file
    # its mentions depend on, not to the test that mentions it (GRPH-1937).
    d2 = {e["path"]: e for e in by[_D2]["touchpoint_evidence"]}
    toggles = d2["backend/app/services/rule_toggles.py"]
    assert any(f"`{rule_id}`" in toggles["evidence"] for rule_id in (
        "build.engine_evidence", "merge.done_predicates", "plan.exclusive_areas")), toggles
    assert "code graph's entry" in toggles["evidence"], toggles

    # D3 names no path and nothing backticked: the page it draws the report on places it.
    d3 = {e["path"]: e for e in by[_D3]["touchpoint_evidence"]}
    assert "web/src/features/rules/" in d3
    assert "Rules page" in d3["web/src/features/rules/"]["evidence"]
    assert d3["web/src/features/rules/"]["create"] is False

    # D2 is over the clause signal, so it splits — and some of its pieces name no path, no
    # symbol and no page of their own. Filed with nothing they would be blocked for "no
    # touchpoints", which is this item's symptom one level down: a piece is part of the
    # section, and the section knows where the work lands. `touchpoints_inherited` says the
    # paths were borrowed rather than resolved, so a caller can narrow them per piece.
    # Which section splits is GRPH-1905's clause assignment, not this item's: it folded a
    # clause's sub-list into that clause and re-placed the sections' prose, so the split
    # this measured moved from D3 (now one clause) to D2.
    subs = {s["heading"]: s for s in by[_D2]["sub_items"]}
    assert len(subs) >= 2, by[_D2]["oversized_reason"]
    for heading, sub in subs.items():
        assert sub["touchpoints"], heading
        assert "no touchpoints" not in (sub["blocker"] or ""), heading
    borrowed = {h for h, s in subs.items() if s["touchpoints_inherited"]}
    resolved = {h for h, s in subs.items() if not s["touchpoints_inherited"]}
    # The marker is not a constant: one piece resolved its own path, another could not and
    # says it borrowed the section's. A piece that borrowed carries exactly the section's.
    assert borrowed and resolved, (sorted(borrowed), sorted(resolved))
    assert "A proposed rule targets only what the server enforces today" in resolved
    assert "Guidance plus gap" in borrowed, sorted(borrowed)
    for heading in borrowed:
        assert subs[heading]["touchpoints"] == by[_D2]["touchpoints"], heading
    # "EXTERNAL rule" resolved a path of its own but holds no clause: it rides on the
    # remainder (GRPH-1946), which keeps that path beside the section's.
    assert "EXTERNAL rule" not in subs
    assert subs["remainder"]["carries"] == ["EXTERNAL rule"]
    assert "web/src/features/rules/" in subs["remainder"]["touchpoints"]


# ── GRPH-1938: every piece of a split carried the section's whole clause list ─────────
#
# The dry run on P92 v1.1 offered D2 as five pieces, each carrying the same three
# section-level clauses, four of them the same borrowed paths. A split whose pieces share
# every clause and every path partitions nothing.

_D2_LAYERING = "A `CONTRIBUTING.md` line requiring a layering rule"
_D2_FIXTURE_REPO = "On a fixture repo"
_D2_SELF_MERGE = "A `CONTRIBUTING.md` line allowing self-merge"
_D2_FOLDED = ["Proposed rule", "EXTERNAL states configuration, not safety"]


def _p92_split_dry(client, auth, monkeypatch):
    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P92 real", "body": _P92_BODY},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), _P92_GRAPH, _P92_EDGES)
    return prd, decompose(client, auth, prd["id"])


def _starting(clauses, prefix):
    return [c for c in clauses if c.startswith(prefix)]


def test_p92_d2_places_each_section_clause_on_one_piece(client, auth, monkeypatch):
    """Each of D2's three section-level clauses lands on the piece its text exercises.

    The fixture-repo clause lists what a run files by primitive — the piece that says a
    proposal targets only what the server evaluates. The layering clause is the "no
    primitive expresses it" bucket. The self-merge clause restates no piece's prose, so it
    is reported, not copied. Copying level clauses onto every piece again fails here.
    """
    _prd, dry = _p92_split_dry(client, auth, monkeypatch)
    d2 = {p["section"]: p for p in dry["proposals"]}[_D2]
    assert d2["oversized"] is True and d2["split_refused"] == ""
    subs = {s["heading"]: s for s in d2["sub_items"]}

    placed = [c for s in subs.values() if not s.get("remainder") for c in s["clauses"]]
    assert len(placed) == len(set(placed)), "a clause sits on two pieces"
    target = "A proposed rule targets only what the server enforces today"
    assert len(_starting(subs[target]["clauses"], _D2_FIXTURE_REPO)) == 1
    assert len(_starting(subs["Guidance plus gap"]["clauses"], _D2_LAYERING)) == 1
    assert not _starting(placed, _D2_SELF_MERGE)
    # Placed on no named piece, so it is the remainder's — and, being on an offered
    # piece, it is not also listed as unplaced (GRPH-2123).
    rem = [s for s in subs.values() if s.get("remainder")]
    assert len(rem) == 1
    assert len(_starting(rem[0]["clauses"], _D2_SELF_MERGE)) == 1
    assert d2["unplaced_clauses"] == []
    # Every one of the section's clauses is accounted for exactly once.
    assert sorted(placed + rem[0]["clauses"]) == sorted(d2["acceptance"])

    # The two decision bullets, and the bucket that resolved no path and got no clause,
    # are constraints on the others: not offered, carried in every piece's text.
    assert d2["folded_pieces"] == _D2_FOLDED
    assert not set(_D2_FOLDED) & set(subs)
    assert set(subs) == {"Guidance plus gap", target, "remainder"}
    for heading, sub in subs.items():
        assert "Only a parser reading forge or CI configuration" in sub["description"], heading
    # The pieces partition: no two share both clauses and paths.
    assert len({(tuple(s["clauses"]), tuple(sorted(s["touchpoints"])))
                for s in subs.values()}) == len(subs)
    assert dry["unassigned_clauses"] == []


def test_p92_d2_filed_whole_split_puts_the_unplaced_clause_on_a_remainder(
        client, auth, monkeypatch):
    """Every offered piece accepted, and the unplaced clause still lands on an item.

    Coverage counts by section, so a clause on no filed item would never be offered again.
    """
    from app.db import SessionLocal
    from app.services import items as items_svc
    from tests.prd_approve import approve_id

    prd, dry = _p92_split_dry(client, auth, monkeypatch)
    d2 = {p["section"]: p for p in dry["proposals"]}[_D2]
    approve_id(prd["id"])
    db = SessionLocal()
    try:
        out = prd_svc.decompose(
            db, prd_svc.get_prd(db, prd["id"]), create=True,
            splits={_D2: [s["heading"] for s in d2["sub_items"]]})
        rows = [db.get(items_svc.Item, i) for i in out["created"]]
        d2_rows = [r for r in rows if r.prd_section == _D2]
        # The dry run offered the remainder itself, so it is one of the sub_items.
        assert len(d2_rows) == len(d2["sub_items"])
        offered = next(s for s in d2["sub_items"] if s.get("remainder"))
        remainder = next(r for r in d2_rows if r.title.endswith("— remainder"))
        assert _D2_SELF_MERGE in remainder.description
        assert remainder.touchpoints == offered["touchpoints"]
        assert set(d2["touchpoints"]) <= set(remainder.touchpoints)
        others = [r for r in d2_rows if r is not remainder]
        assert not any(_D2_SELF_MERGE in r.description for r in others)
        rem = next(r for r in out["split_remainders"] if r["section"] == _D2)
        assert rem["headings"] == ["EXTERNAL rule"] and rem["item_id"] == remainder.id
        assert out["unfiled_pieces"] == []
    finally:
        db.close()


# ── GRPH-1946: the unplaced clause went nowhere, and a clause-less piece was offered ──


def test_p92_d2_every_clause_lands_on_exactly_one_offered_piece(client, auth, monkeypatch):
    """The dry run itself puts the self-merge clause on an item, and counts what it cannot.

    Before, the clause sat only in `unplaced_clauses`, no sub_item carried it, and the
    top-level `unassigned_clauses` was 0 — an absence that read as clean. Dropping the
    remainder again leaves the clause on no piece and fails here.
    """
    _prd, dry = _p92_split_dry(client, auth, monkeypatch)
    d2 = {p["section"]: p for p in dry["proposals"]}[_D2]
    offered = [c for s in d2["sub_items"] for c in s["clauses"]]
    assert sorted(offered) == sorted(d2["acceptance"])
    assert len(offered) == len(set(offered))
    carriers = [s for s in d2["sub_items"] if _starting(s["clauses"], _D2_SELF_MERGE)]
    assert [s["heading"] for s in carriers] == ["remainder"]
    assert carriers[0]["remainder"] is True
    assert _D2_SELF_MERGE in carriers[0]["description"]
    assert dry["unassigned_clauses"] == []


def test_p92_d2_offers_no_piece_without_a_clause(client, auth, monkeypatch):
    """"EXTERNAL rule" has a path of its own and no clause: folded into the remainder."""
    _prd, dry = _p92_split_dry(client, auth, monkeypatch)
    d2 = {p["section"]: p for p in dry["proposals"]}[_D2]
    for sub in d2["sub_items"]:
        assert sub["clauses"], sub["heading"]
        assert "no acceptance" not in (sub["blocker"] or ""), sub["heading"]
    rem = next(s for s in d2["sub_items"] if s.get("remainder"))
    assert rem["carries"] == ["EXTERNAL rule"]
    assert "### EXTERNAL rule" in rem["description"]


def _two_piece_section(client, auth, touchpoints):
    body = (
        "# Spec\n\n## Wide\nShared preamble.\n\n"
        "- **Alpha.** zebra quokka\n"
        "- **Beta.** narwhal okapi\n\n"
        "## Acceptance\n"
        "### Wide\n- wide stores the ledger\n- wide exports the ledger\n"
        "- wide prints the ledger\n"
    )
    prd = client.post("/api/prds", json={"title": "Refuse", "body": body},
                      headers=auth).json()
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]),
                                touchpoints=touchpoints)
    finally:
        db.close()
    return {p["section"]: p for p in out["proposals"]}["Wide"]


def test_a_split_whose_pieces_hold_nothing_of_their_own_is_offered_whole(client, auth):
    """No piece restates a clause or names a given path: a split would partition nothing."""
    wide = _two_piece_section(client, auth, {"Wide": ["backend/app/wide.py"]})
    assert wide["sub_items"] == []
    assert wide["oversized"] is False
    assert "partitions nothing" in wide["split_refused"]
    assert "acceptance_clauses 3 > 2" in wide["split_refused"]
    assert wide["unplaced_clauses"] is None and wide["folded_pieces"] is None
    # Offered whole: the section item has every clause and path, and is claimable.
    assert len(wide["acceptance"]) == 3
    assert wide["touchpoints"] == ["backend/app/wide.py"]
    assert wide["blocked"] is False
    assert "oversized section refused" not in (wide["blocker"] or "")


def test_a_split_whose_pieces_hold_only_typed_paths_is_refused(client, auth):
    """Two pieces typed the same paths and holding no clause: nothing to review, refused."""
    same = ["backend/app/wide.py"]
    wide = _two_piece_section(client, auth, {
        "Wide": same, "Wide — Alpha": same, "Wide — Beta": same})
    assert wide["sub_items"] == []
    # Typed paths do not make a clause-less piece reviewable (GRPH-1946): refused.
    assert "has a clause of its own" in wide["split_refused"]
    assert "partitions nothing" in wide["split_refused"]
    assert wide["blocked"] is False


def test_a_backticked_name_resolves_to_the_file_that_defines_it():
    """Symbol node, then file name, then the graph's own description of a file.

    No path appears in the section, so the two tiers GRPH-1895 left see nothing and the name
    does all the work. Within a tier the definition site wins over a test or a migration of
    it, because the point is to name the file the work changes.
    """
    nodes = [
        _ns("backend/tests/test_rule_proposals.py", name="test_rule_proposals.py",
            summary="`propose_rule` refusals and folding."),
        _ns("backend/app/services/rule_proposals.py",
            summary="Rule proposals: a cited suggestion a project can adopt."),
        _ns("backend/app/services/rule_proposals.py::propose_rule", kind="symbol",
            name="propose_rule", summary="File a cited proposal."),
        _ns("backend/alembic/versions/0218_rule_proposals.py", name="0218_rule_proposals.py",
            summary="The `rule_proposals` table."),
    ]
    out = prd_svc._resolve_named_things(nodes, "D4. The skill\nIt files only through `propose_rule`.")
    assert [(path, create) for _o, path, _e, create in out] == [
        ("backend/app/services/rule_proposals.py", False)]
    assert "propose_rule" in out[0][2]
    # The symbol tier, not the graph-entry tier that would also reach this file by its
    # summary: dropping the symbol lookup has to be visible in what the evidence says.
    assert "a symbol this file defines" in out[0][2]

    # A rule id the graph describes in a module and in its test lands on the module the
    # test imports — and the test's path is the SHORTER of the two, so this is the edge
    # deciding, not length.
    ranked = prd_svc._resolve_named_things([
        _ns("backend/tests/test_engine_evidence.py", name="test_engine_evidence.py",
            summary="`build.engine_evidence` refusals."),
        _ns("backend/app/services/rule_engine_evidence.py", name="rule_engine_evidence.py",
            summary="Item moves, including the `build.engine_evidence` gate."),
    ], "A tighter `build.engine_evidence` for `db/`.", [
        _es("backend/tests/test_engine_evidence.py",
            "backend/app/services/rule_engine_evidence.py")])
    assert [path for _o, path, _e, _c in ranked] == [
        "backend/app/services/rule_engine_evidence.py"]
    assert "code graph's entry" in ranked[0][2]

    # A name only a file's own name carries takes the file-name tier.
    by_name = prd_svc._resolve_named_things(
        [_ns("backend/app/services/rule_toggles.py", name="rule_toggles.py",
             summary="State and params, layered.")],
        "A tighter value resolved by `rule_toggles`.")
    assert [path for _o, path, _e, _c in by_name] == [
        "backend/app/services/rule_toggles.py"]
    assert "which is this file" in by_name[0][2]

    # Control: a name the graph holds nowhere resolves to nothing. An empty list here is the
    # honest answer, and it is why the tier is not "propose something for every backtick".
    assert prd_svc._resolve_named_things(nodes, "Tighten `build.generated_files`.") == []


def test_a_command_with_no_module_is_a_create_beside_its_siblings():
    """`gban rules import` names a module that does not exist; its siblings say where it goes.

    The control is the point of the test: `gban scan` resolves to the module that already
    defines it and is NOT a create, so the marker is not a constant, and a program the graph
    holds no directory for places nothing at all rather than inventing one.
    """
    nodes = [
        _ns("cli/src/gban/cli.py", name="cli.py", summary="The `gban` acts."),
        _ns("cli/src/gban/scan.py", name="scan.py", summary="`gban scan`."),
        _ns("cli/src/gban/doctor.py", name="doctor.py", summary="`gban doctor`."),
    ]
    created = prd_svc._resolve_named_things(nodes, "Run `gban rules import --prose`.")
    assert [(path, create) for _o, path, _e, create in created] == [
        ("cli/src/gban/rules.py", True)]
    assert "create" in created[0][2] and "cli/src/gban" in created[0][2]

    existing = prd_svc._resolve_named_things(nodes, "Run `gban scan --all`.")
    assert [(path, create) for _o, path, _e, create in existing] == [
        ("cli/src/gban/scan.py", False)]

    assert prd_svc._resolve_named_things(nodes, "Run `docker compose up`.") == []


def test_a_registered_command_is_never_a_create():
    """GRPH-2182: P111's D2 names `gban stack map --dry-run`, which `cli.py` registers and
    `stackmap.py` implements. No `stack.py` exists and none should be proposed.

    The control is the GRPH-1957 case in the same graph: `gban rules import`, which nothing
    registers, is still a create beside its siblings.
    """
    nodes = [
        _ns("cli/src/gban/cli.py", name="cli.py", summary="The `gban` acts."),
        _ns("cli/src/gban/cli.py::cmd_stack", kind="symbol", name="cmd_stack"),
        _ns("cli/src/gban/cli.py::cmd_code", kind="symbol", name="cmd_code"),
        _ns("cli/src/gban/stackmap.py", name="stackmap.py",
            summary="Builds and posts the app topology for `gban stack map`."),
        _ns("cli/src/gban/codemap.py", name="codemap.py", summary="Walks the repo."),
        _ns("cli/src/gban/scan.py", name="scan.py", summary="`gban scan`."),
    ]
    out = prd_svc._resolve_named_things(nodes, "Run `gban stack map --dry-run`.")
    assert [(path, create) for _o, path, _e, create in out] == [
        ("cli/src/gban/stackmap.py", False)], out
    assert not out[0][2].startswith("create:")

    # Only the handler says `gban code` is registered: the dispatcher, not a new `code.py`.
    out = prd_svc._resolve_named_things(nodes, "Then `gban code map` refreshes it.")
    assert [(path, create) for _o, path, _e, create in out] == [
        ("cli/src/gban/cli.py", False)], out
    assert "cmd_code" in out[0][2]

    creates: dict[str, str] = {}
    out = prd_svc._resolve_named_things(nodes, "Run `gban rules import --prose`.",
                                        creates=creates)
    assert [(path, create) for _o, path, _e, create in out] == [
        ("cli/src/gban/rules.py", True)], out
    assert creates == {"cli/src/gban/rules.py": "gban rules"}

    # A summary that names `gban stackmap` or `gban stack-foo` does not register `gban stack`.
    near = [_ns("cli/src/gban/cli.py", name="cli.py", summary="The `gban` acts."),
            _ns("cli/src/gban/other.py", summary="Like `gban stack-foo` and gban stackmap.")]
    out = prd_svc._resolve_named_things(near, "Run `gban stack map`.")
    assert [(path, create) for _o, path, _e, create in out] == [
        ("cli/src/gban/stack.py", True)], out


#: `cli/src/gban/cli.py` as the live graph holds it on 2026.12.9 (GRPH-2259): one file
#: node, named by module, whose summary names the handler — and no `cmd_fleet` symbol node,
#: no "gban fleet" phrase anywhere, and no `fleet.py`.
_LIVE_GBAN_CLI = [
    _ns("cli/src/gban/cli.py", name="gban.cli",
        summary="gban verbs. cmd_fleet and cmd_doctor both resolve the supervisor key "
                "through doctor.resolve_supervisor_key and launch gbfleet via "
                "child_environment so a doctor PASS predicts the next fleet command."),
    _ns("cli/src/gban/doctor.py", name="gban.doctor", summary="Checks the machine."),
    _ns("cli/src/gban/stackmap.py", name="gban.stackmap", summary="Builds the topology."),
    _ns("cli/src/gban/scan.py", name="gban.scan", summary="Runs the scanners."),
    _ns("cli/tests/test_fleet_until.py", name="test_fleet_until",
        summary="cmd_fleet passes until's args through."),
]


def test_a_handler_named_in_the_files_entry_registers_its_command():
    """GRPH-2259: P114's Decisions named `gban fleet` and decompose proposed creating
    `cli/src/gban/fleet.py`, though `cli.py` defines `cmd_fleet`. The live graph has no
    symbol node for it, only the file's entry naming the handler — which GRPH-2182's
    check did not read.

    The test that names it too is not where the work goes. The control: `gban rules`,
    whose handler nothing names, is still a create.
    """
    out = prd_svc._resolve_named_things(_LIVE_GBAN_CLI, "Add `gban fleet status`.")
    assert [(path, create) for _o, path, _e, create in out] == [
        ("cli/src/gban/cli.py", False)], out
    assert "already registers" in out[0][2] and "cmd_fleet" in out[0][2]

    creates: dict[str, str] = {}
    out = prd_svc._resolve_named_things(_LIVE_GBAN_CLI, "Run `gban rules import`.",
                                        creates=creates)
    assert [(path, create) for _o, path, _e, create in out] == [
        ("cli/src/gban/rules.py", True)], out


_P114_SHAPE = """\
# Fleet status

## Problem
Nobody can see the fleet.

## Goal
One command shows it.

## Decisions
`gban fleet status` prints every agent.

## Scope
In: the CLI command. Out: the web view.

## Acceptance
- `gban fleet status` prints every agent
"""


def test_p114_proposes_no_scope_task_and_no_fleet_module(client, auth, monkeypatch):
    """GRPH-2259 end to end: the dry run on P114's shape proposes Decisions only, as an
    edit of `cli.py`, and lists nothing in `no_acceptance`."""
    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P114 shape", "body": _P114_SHAPE},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), [dict(vars(n)) for n in _LIVE_GBAN_CLI])
    dry = decompose(client, auth, prd["id"])
    assert [p["section"] for p in dry["proposals"]] == ["Decisions"], dry["proposals"]
    assert dry["no_acceptance"] == []
    touch = dry["proposals"][0]["touchpoints"]
    assert "cli/src/gban/fleet.py" not in touch, dry["proposals"][0]
    assert "cli/src/gban/cli.py" in touch, dry["proposals"][0]


def test_a_named_page_resolves_to_where_the_graph_puts_it():
    """"The report on the Rules page" places D3, which names no path and no symbol.

    `.cursor/rules` holds more nodes than the Rules page's own directory, so this is the UI
    word deciding, not density: a page is drawn somewhere under `web/`.
    """
    nodes = [
        _ns("web/src/features/rules/StageProposals.tsx", summary="One row per stage."),
        _ns("web/src/features/rules/ProposalsStrip.tsx", summary="The proposals strip."),
        _ns(".cursor/rules/graphban.mdc", kind="config", name="graphban.mdc",
            summary="Editor rules."),
        _ns(".cursor/rules/ledger.mdc", kind="config", name="ledger.mdc",
            summary="Editor rules."),
        _ns(".cursor/rules/fleet.mdc", kind="config", name="fleet.mdc",
            summary="Editor rules."),
    ]
    out = prd_svc._resolve_named_things(
        nodes, "D3. The import run and its report\nThe report on the Rules page groups findings.")
    assert [(path, create) for _o, path, _e, create in out] == [
        ("web/src/features/rules/", False)]
    assert "Rules page" in out[0][2]

    # Control: a surface the graph has no directory for places nothing.
    assert prd_svc._resolve_named_things(nodes, "Drawn on the Billing page.") == []


def test_a_name_the_section_only_reads_is_not_a_touchpoint(client, auth, monkeypatch):
    """The name tier goes through the same read-only guard the path tier does.

    A section that resolves `AGENTS.md` by name and only reads it must not gain a write
    touchpoint just because the resolver is new.
    """
    _quiet_semantic(monkeypatch)
    body = (
        "# Spec\n\n## Sources\n"
        "The skill reads `AGENTS.md` and files what it finds.\n\n"
        "## Acceptance\n- each source is read\n"
    )
    prd = client.post("/api/prds", json={"title": "Reads by name", "body": body},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), [{"path": "AGENTS.md", "kind": "doc",
                                        "name": "AGENTS.md", "summary": "Agent guide."}])
    dry = decompose(client, auth, prd["id"])
    sources = {p["section"]: p for p in dry["proposals"]}["Sources"]
    assert sources["touchpoints"] == []
    assert sources["touchpoint_evidence"] == []


def _proposal_for(client, auth, nodes, body, title, section):
    """The decompose proposal for one section of a PRD described over `nodes`."""
    prd = client.post("/api/prds", json={"title": title, "body": body}, headers=auth).json()
    _describe(_project_of(prd["id"]), nodes)
    dry = decompose(client, auth, prd["id"])
    return {p["section"]: p for p in dry["proposals"]}[section]


def test_a_resolved_page_yields_to_a_file_the_section_named_under_it(client, auth,
                                                                     monkeypatch):
    """"The Rules page" places a directory; a file named under it is the narrower answer.

    GRPH-1930. The section names `web/src/features/rules/RulesPage.tsx` verbatim, and the
    page it draws on resolves to the directory that file sits in. Both reached the proposal
    set, so a container held a slot its own file already held. The control is the same
    section with the file unnamed, where the directory still stands: what the first half
    asserts is the shadowing, not the surface tier going quiet.
    """
    _quiet_semantic(monkeypatch)
    nodes = [
        {"path": "web/src/features/rules/RulesPage.tsx", "kind": "file", "name": "",
         "summary": "The rules page."},
        {"path": "web/src/features/rules/StageProposals.tsx", "kind": "file", "name": "",
         "summary": "One row per stage."},
    ]

    named = _proposal_for(
        client, auth, nodes,
        "# Spec\n\n## Report\n"
        "The report on the Rules page groups findings, in "
        "`web/src/features/rules/RulesPage.tsx`.\n\n## Acceptance\n- it renders\n",
        "Page and its file", "Report")
    assert "web/src/features/rules/RulesPage.tsx" in named["touchpoints"]
    assert "web/src/features/rules/" not in named["touchpoints"]
    assert not [p for p in named["touchpoints"] if p.endswith("/")], named["touchpoints"]

    alone = _proposal_for(
        client, auth, nodes,
        "# Spec\n\n## Report\n"
        "The report on the Rules page groups findings.\n\n## Acceptance\n- it renders\n",
        "Page alone", "Report")
    assert alone["touchpoints"] == ["web/src/features/rules/"]


def test_a_backticked_container_name_yields_to_a_file_named_under_it(client, auth,
                                                                     monkeypatch):
    """A bare `app` reaches the directory `backend/app` through its stem.

    GRPH-1930's second case, and the one that needs no surface word: the section names
    `backend/app/routers/fleet.py`, so the container is both the same mention answered less
    narrowly and a prefix of a path already proposed. The control names the container alone,
    where nothing under it is proposed and `backend/app` still stands.
    """
    _quiet_semantic(monkeypatch)
    nodes = [
        {"path": "backend/app", "kind": "module", "name": "app",
         "summary": "The backend application package."},
        {"path": "backend/app/routers/fleet.py", "kind": "file", "name": "fleet.py",
         "summary": "Fleet routes."},
    ]

    named = _proposal_for(
        client, auth, nodes,
        "# Spec\n\n## Drain\n"
        "The drain reports through `app`, in `backend/app/routers/fleet.py`.\n\n"
        "## Acceptance\n- it reports\n",
        "Container and its file", "Drain")
    assert "backend/app/routers/fleet.py" in named["touchpoints"]
    assert "backend/app" not in named["touchpoints"]

    alone = _proposal_for(
        client, auth, nodes,
        "# Spec\n\n## Drain\n"
        "The drain reports through `app`.\n\n## Acceptance\n- it reports\n",
        "Container alone", "Drain")
    assert alone["touchpoints"] == ["backend/app"]


# ── GRPH-1937: a mention is not a definition, and a record needs a backend home ─────────


def _p92_dry(client, auth, monkeypatch):
    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P92 real", "body": _P92_BODY},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), _P92_GRAPH, _P92_EDGES)
    dry = decompose(client, auth, prd["id"])
    return {p["section"]: p for p in dry["proposals"]}


def _all_paths(proposal):
    paths = set(proposal["touchpoints"]) | {e["path"] for e in proposal["touchpoint_evidence"]}
    for sub in proposal.get("sub_items") or []:
        paths |= set(sub["touchpoints"])
    return paths


def test_a_rule_id_resolves_to_the_file_that_defines_it_not_a_test_that_mentions_it():
    """`merge.done_predicates` is named only by its test's entry; the test imports the toggles.

    The control is the same graph read as mentions: every one of these ids came back as the
    `test_*_rule.py` naming it before this item. `rules.py` is imported by the same tests and
    shares the word `rule`, so the tie is broken by `rules.py` importing `rule_toggles.py`.
    """
    nodes = [_ns(n["path"], n["kind"], n["name"], n["summary"]) for n in _P92_GRAPH]
    edges = [_es(e["src"], e["dst"], e["type"]) for e in _P92_EDGES]
    for token in ("build.engine_evidence", "merge.done_predicates", "plan.exclusive_areas",
                  "reviewer_property"):
        out = prd_svc._resolve_named_things(nodes, f"A tighter `{token}`.", edges)
        assert [(path, create) for _o, path, _e, create in out] == [
            ("backend/app/services/rule_toggles.py", False)], (token, out)
        assert token in out[0][2] and "code graph's entry" in out[0][2]

    # A consumer that mentions an id, and a test that tests that consumer, place nothing:
    # neither the supervisor nor any file it is tested by shares a word with the rule.
    assert prd_svc._resolve_named_things(nodes, "Tighten `build.generated_files`.", edges) == []
    # And with no edges at all a mention is only a mention.
    assert prd_svc._resolve_named_things(nodes, "A tighter `merge.done_predicates`.") == []


def test_p92_proposes_no_rule_test_and_no_supervisor(client, auth, monkeypatch):
    """On P92's real body no proposal lists the supervisor, or a test it did not place a source for.

    A sibling test of a service the section places is a touchpoint (GRPH-2712).
    A `backend/tests/` file with no placed source is still the graph matching a
    test the section never named.
    """
    by = _p92_dry(client, auth, monkeypatch)
    for section, proposal in by.items():
        paths = _all_paths(proposal)
        assert "fleet/src/gbfleet/supervisor.py" not in paths, section
        known = {n["path"].split("::", 1)[0] for n in _P92_GRAPH}
        siblings = {sib for path in paths for sib in prd_svc._sibling_tests(path, known)}
        stray = [p for p in paths if p.startswith("backend/tests/") and p not in siblings]
        assert not stray, (section, stray)
    d1 = {e["path"]: e for e in by[_D1]["touchpoint_evidence"]}
    assert "backend/app/services/rule_toggles.py" in d1, sorted(d1)


def test_a_section_that_defines_a_record_gets_its_backend_home(client, auth, monkeypatch):
    """P92's D3 opens "**An import run is a record:**" and used to get only the Rules page.

    Its builder adds a model, a migration, a service and a route; each is a create beside the
    graph's own, so the touchpoint gate lets the work through. The control is D4, which
    defines no record and gets none of them.
    """
    by = _p92_dry(client, auth, monkeypatch)
    d3 = {e["path"]: e for e in by[_D3]["touchpoint_evidence"]}
    assert "web/src/features/rules/" in d3
    for path in ("backend/app/services/import_runs.py", "backend/app/models/",
                 "backend/alembic/versions/", "backend/app/routers/"):
        assert path in d3, (path, sorted(d3))
        assert d3[path]["create"] is True, d3[path]
        assert "is a record" in d3[path]["evidence"], d3[path]
        assert path in by[_D3]["touchpoints"]
    d4 = {e["path"] for e in by[_D4]["touchpoint_evidence"]}
    assert not d4 & {"backend/app/models/", "backend/alembic/versions/",
                     "backend/app/routers/"}, sorted(d4)


def test_record_homes_need_a_record_and_a_services_directory():
    nodes = [_ns("backend/app/services/items.py"), _ns("backend/app/models/__init__.py"),
             _ns("backend/alembic/versions/0001_init.py"), _ns("ml/models/a.py"),
             _ns("ml/models/b.py"), _ns("web/src/models/x.ts")]
    homes = prd_svc._record_homes(nodes, "**A bench run is a record:** vendor, model.")
    assert [(p, c) for p, _e, c in homes] == [
        ("backend/app/services/bench_runs.py", True),
        # Nearest the services, not the denser `ml/models`, and never `web/`.
        ("backend/app/models/", True),
        ("backend/alembic/versions/", True)]
    assert prd_svc._record_homes(nodes, "A bench run reads its records.") == []
    assert prd_svc._record_homes([_ns("web/src/services/a.ts")],
                                 "An import run is a record.") == []


# ── GRPH-1957: a clause that runs a command another section creates got no dependency ──
#
# decompose on P92 v1.1 linked only D1->D3 and D4->D3. D2's acceptance runs
# `gban rules import` and D5 rescans with it; both need the command and D1's parsers, and
# both builders blocked themselves in their first run. D4 and D5 were also both offered
# as the creator of `cli/src/gban/rules.py`.

_COMMAND_FILE = "cli/src/gban/rules.py"


def _deps(proposal):
    return {d["section"]: d for d in proposal["depends_on"]}


def test_p92_a_clause_running_a_created_command_depends_on_its_creator(client, auth, monkeypatch):
    """D2 and D5 depend on D1 (the parsers) and on the one section that creates the command."""
    _prd, dry = _p92_split_dry(client, auth, monkeypatch)
    by = {p["section"]: p for p in dry["proposals"]}

    creators = [s for s, p in by.items()
                if any(e["path"] == _COMMAND_FILE and e["create"] for e in p["touchpoint_evidence"])]
    assert creators == [_D4], creators

    d2 = _deps(by[_D2])
    # D2 names `gban rules import` only in the clause it is accepted on, not in its body.
    assert "gban rules import" not in prd_svc.section_bodies(_P92_BODY)[_D2]
    assert _D4 in d2, by[_D2]["depends_on"]
    assert "`gban rules`" in d2[_D4]["why"] and _COMMAND_FILE in d2[_D4]["why"]
    assert _D1 in d2 and "product code" in d2[_D1]["why"], by[_D2]["depends_on"]

    d5 = _deps(by[_D5])
    assert _D4 in d5 and _D1 in d5, by[_D5]["depends_on"]
    # D5 no longer offers itself as a second creator of the command's module: it keeps the
    # path (it edits the command) and says who creates it.
    d5_entry = {e["path"]: e for e in by[_D5]["touchpoint_evidence"]}[_COMMAND_FILE]
    assert d5_entry["create"] is False and d5_entry["created_by"] == _D4
    assert not d5_entry["evidence"].startswith("create:")
    assert _COMMAND_FILE in by[_D5]["touchpoints"]

    # The record edges GRPH-1895 placed still stand, and nothing points backwards.
    assert _D3 in _deps(by[_D1]) and _D3 in _deps(by[_D4])
    assert not _deps(by[_D1]).keys() & {_D2, _D4, _D5}
    assert dry["link_cycles"] == []


def test_p92_creation_links_are_written_at_create(client, auth, monkeypatch):
    """The new edges are filed as dependency links, not only shown in the dry run."""
    from tests.prd_approve import approve_id

    prd, _dry = _p92_split_dry(client, auth, monkeypatch)
    approve_id(prd["id"])
    out = decompose(client, auth, prd["id"], create=True)
    created = {(e["section"], e["depends_on"]) for e in out["links"]}
    assert (_D2, _D4) in created and (_D5, _D4) in created, out["links"]
    assert (_D2, _D1) in created and (_D5, _D1) in created, out["links"]


def _create(path, name, evidence="create: x"):
    return {"path": path, "evidence": evidence, "create": True, "creates": name}


def test_two_creators_of_one_path_name_one_owner():
    """The earliest section owns a shared create; the other depends on it."""
    order = ["A. Import", "B. Rescan"]
    ev = {"A. Import": [_create("cli/x/rules.py", "gban rules")],
          "B. Rescan": [_create("cli/x/rules.py", "gban rules")]}
    edges = prd_svc.propose_creation_links(order, ev, {s: "" for s in order}, [])
    assert [(e["section"], e["depends_on"]) for e in edges] == [("B. Rescan", "A. Import")]
    assert ev["A. Import"][0]["create"] is True
    assert ev["B. Rescan"][0]["create"] is False
    assert ev["B. Rescan"][0]["created_by"] == "A. Import"


def test_the_section_whose_heading_names_the_artifact_owns_it():
    """A later section headed by the command owns it over an earlier one that only uses it."""
    order = ["D4. The skill", "D6. The gban rules command"]
    ev = {s: [_create("cli/x/rules.py", "gban rules")] for s in order}
    texts = {"D4. The skill": "Run `gban rules import --prose`.", order[1]: ""}
    edges = prd_svc.propose_creation_links(order, ev, texts, [])
    assert [(e["section"], e["depends_on"]) for e in edges] == [("D4. The skill", order[1])]
    assert ev[order[1]][0]["create"] is True and ev["D4. The skill"][0]["create"] is False


def test_a_mentioned_command_nobody_creates_links_nobody():
    """GRPH-1895 still holds: two sections mentioning a command is not an edge by itself."""
    order = ["A", "B"]
    texts = {"A": "Run `gban rules import`.", "B": "Then `gban rules import` again."}
    assert prd_svc.propose_creation_links(order, {"A": [], "B": []}, texts, []) == []


# ── GRPH-1980: decompose on P104 proposed keyword touchpoints and a backwards edge ─────────
#
# `decompose_prd(GRPH-P104, create=false)` at 2026.11.75 could not be filed: S1 and S2 got
# files only a test mentioning `question` or `note` led to, S3 got the fleet client for
# `directive`, S1 was ordered after S3, S4 had no touchpoints although it names
# `links.link_endpoints` and `HIDDEN_REF`, S5's view was not read as UI, and a clause that
# covers three sections landed on one. The fixture is P104's S1 to S5 text; the acceptance
# list is P104's, with the v1.0 cross-org and sabotage clauses that named several sections.
# S3 carries one sentence the current body lacks, "A message is a durable record.": it is
# what made S3 the creator of `services/messages.py` on the box, which this fixture needs.

_P104_PROBLEM = """\
## Problem

<!-- framing -->

What exists:
- **Cross-project links within one org** (GRPH-1063, `services/links.link_endpoints`).
- **A far endpoint the viewer can't read** renders as `items.HIDDEN_REF` ("(an item in a \
project you cannot see)", via `items.render_ref`). It is kept rather than dropped, so a \
hidden blocker still blocks.
- **Typed waits** (`wait:decision`, `services/waits.py`). The answer reaches those agents \
as a `directive` on their normal loop (`waits.answer_directive`).
"""

_P104_S1 = """\
The anchor is a **PRD link**: two PRDs in different projects of one org, joined by request \
and accept. Its thread is shared by the pair.

- **Request.** A person, or a planner agent, with write access to PRD A's project requests \
a link from A to PRD B in another project of the same org, with a one-line reason. The \
request is pending on B's side until it is decided.
- **Accept or decline.** Who may accept on B's side is one org-wide setting (owner, \
2026-11-27). By default it is a person with write access to B's project, and the org can \
allow a receiving agent. A decline carries a reason. A request to a PRD in another org, or \
to one the caller can't name, gets the one indistinguishable refusal.
- **One link per pair, one thread per link.** A PRD may link to several PRDs, and each link \
has its own thread. Re-requesting an existing or pending pair returns that link instead of \
a second one.
- **Unlink.** A person with write access on either side can unlink. The thread becomes \
read-only and is kept.
- **Messages.** Each message has a kind, a body, an author (an agent label plus its owner, \
or a person), and a time. It never carries an email or seat id. It may cite items of \
either PRD by id.
- **Kinds** (owner, 2026-11-27):
  - `note`: FYI.
  - `question`: expects an answer. An answer is a reply to that message.
  - `correction`: "your claim X is wrong; here is the evidence".
  - `suggested_item`: see S2.
- **Who reads the thread.** Agents and people with read access to either PRD's project \
read and post on the thread. Each side sees the other PRD's id, title and status. The \
other PRD's body is visible only to someone who can already read it.
"""

_P104_S2 = """\
The one proposal is a `suggested_item` comment. It carries `{kind, title, description, \
touchpoints, tags, status}` for the other side's PRD. This replaces ticket drafts in /tmp \
files.

- **The receiving side files it with its own key.** The new item is created in the \
receiving project, on the receiving PRD (`prd_id` set to it). The sender never gets write \
access to the receiving project.
- **A person by default** (owner, 2026-11-27). Filing a `suggested_item` needs a person \
with write access on the receiving side. One org-wide setting can let a receiving agent \
file it.
- **The filer may add one dependency link** between the new item and an item on the \
sender's PRD, in either direction. That is allowed under the link's visibility (S4).
- **The outcome posts back to the thread.** It is `filed` with the new item's id, \
`declined`, or `conflict`, with a stable machine-readable reason code plus a message.
  - Codes include `needs_person`, `not_allowed`, `prd_closed`, `unlinked`, and the \
receiving tool's own refusal code.
  - A validation failure carries the refusal `create_item` would have returned (for \
example, the missing field), so the sender can correct it.
- **No automatic retry.** A corrected suggestion is a new comment, and the declined one \
stays on the thread with its reason.
- **No other proposal actions** (owner, 2026-11-27). `answer` is a reply to a `question`. \
A `link` is made by the filer when it files a `suggested_item`, or by either side's own \
`link_items` under S4.
"""

_P104_S3 = """\
There's no new client feature.
- **Durable, stored until read.** Requests and messages are durable records. A message is \
a durable record. They are never dropped because nobody is working the receiving PRD when \
they arrive.
- **Delivered to the PRD, not to a session.** A pending link request, or a new message on \
a pair thread, is pending for each side's PRD until someone working that PRD has read it.
  - "Working that PRD" means its owner, or any agent that holds or claims an item on it.
  - It shows in `get_context`, and as a `directive` on `heartbeat` and `claim_*` results \
for those agents. That is the same channel `waits.answer_directive` already uses ("a \
response carrying a `directive` field must be acted on").
- **When nobody is working the PRD,** it stays pending there and in the S5 oversight view, \
and the S5 age alert raises it.
- **New MCP tools:** `request_prd_link`, `decide_prd_link`, `post_comment`, \
`list_threads`, and `file_suggested_item` (file or decline).
"""

_P104_S4 = """\
- **An accepted PRD link is the visibility grant** (owner, 2026-11-27). Each side sees the \
other PRD's title and status, and that PRD's items: id, title, status and project tag. \
Nothing outside the two PRDs becomes visible.
- **Metadata only.** Item bodies, evidence, acceptance and comments are never exposed by \
the link. Reading them still needs ordinary read access.
- **Linking under a PRD link.** A dependency link may join an item on one linked PRD with \
an item on the other when the caller can write the dependent item. Today \
`links.link_endpoints` requires read on both. Any other cross-project pair keeps today's \
rule, including the one indistinguishable refusal.
- **Rendering.** Both sides render the far item with its real id, title and status \
instead of `HIDDEN_REF`.
- **Unlinking.** It hides them again: existing dependency links stay, still block, and \
render as `HIDDEN_REF`.
- **Readiness.** When the far item is done, the dependent becomes ready, as for an \
in-project dependency.
- **On a linked box,** the rule is applied where `link_items` already goes: the cloud, \
inside the org.
"""

_P104_S5 = """\
- **The oversight view.** An org-level view lists every pending link request and every \
open pair thread: the two PRDs, their projects, the latest kind, age, and the outcome of \
each `suggested_item`.
- **People can act on any of it.** A person can accept or decline a link request, answer \
a `question`, and file or decline a `suggested_item`.
- **Audit.** Every request, decision, message and filing is in the audit log (`events`).
- **Stale alert.** A pending link request, an unanswered `question`, or an undecided \
`suggested_item` past an age the org sets is flagged in the view. It is also raised \
through the box's existing alert path (`alerts_svc`).
  - Recipients come from the P75 rule, `question_recipients`, for the receiving PRD: its \
owner if they can read its project, otherwise that project's owners with read access.
- **Retention.** Links and threads are kept, and nothing is deleted.
"""

_P104_ACCEPTANCE = """\
- **S1:** an agent on PRD A-P1 in project A requests a link to PRD B-P2 in project B. \
Under the default setting, a B agent's accept is refused `needs_person`, and a person in B \
accepts. Exactly one thread exists for the pair, and a second request returns that same link.
- **S1, S2:** cross-org posting is refused: a request or a post to a PRD in another org \
gets the same refusal as one to a missing PRD.
- **S2:** a declined `suggested_item` posts its reason code and creates nothing.
- **S3:** a new message on the pair thread shows up as a `directive` on the next \
`heartbeat` from an agent holding an item on B-P2.
- **S4:** a B-P2 item depending on an A-P1 item renders the A item's real id, title and \
status on both sides. After unlink, it renders as `HIDDEN_REF` and still blocks.
- **S5:** an undecided `suggested_item` past the org's age raises an alert to B-P2's owner.
- **Sabotage (S1, S2, S4):**
  - Let an agent accept a link under the default setting, and a test fails.
  - File a `suggested_item` with the sender's key, and a test fails.
  - Render a far dependency as `HIDDEN_REF` while the link is accepted, and a test fails.
"""

_P104_S1_T = "S1. Threads anchored to an item or PRD"
_P104_S2_T = "S2. Proposals the other side decides"
_P104_S3_T = "S3. Delivery on the agent's normal loop"
_P104_S4_T = "S4. Cross-project dependencies"
_P104_S5_T = "S5. Human oversight"

_P104_BODY = "\n".join([
    "# Cross-project threads", "", _P104_PROBLEM,
    f"## {_P104_S1_T}", "", _P104_S1, f"## {_P104_S2_T}", "", _P104_S2,
    f"## {_P104_S3_T}", "", _P104_S3, f"## {_P104_S4_T}", "", _P104_S4,
    f"## {_P104_S5_T}", "", _P104_S5, "## Acceptance", "", _P104_ACCEPTANCE,
])


def _n(path, summary="", kind="file", name=""):
    return {"path": path, "kind": kind, "name": name, "summary": summary}


#: The files the P104 dry run proposed or should have, with entries shaped like the live
#: graph's: one line of summary, file nodes, a test reaching its module by `tested_by`.
_P104_GRAPH = [
    _n("backend/app/services/project_sync_client.py", "Sends box records to the console."),
    _n("backend/tests/test_project_sync_client.py",
       "A proposal and a note reach the console once."),
    _n("backend/app/services/question_recipients.py", "Who a decision wait goes to (P75)."),
    _n("backend/tests/test_question_recipients.py", "A question reaches the PRD owner."),
    _n("backend/app/services/agent_chat.py", "The in-app assistant's turns."),
    _n("backend/tests/test_agent_chat.py", "The assistant gives an answer with a source."),
    _n("backend/app/services/link_device.py", "Pairing a device to an account."),
    _n("backend/tests/test_link_device.py", "A declined link leaves no device paired."),
    _n("backend/app/services/rules_org.py", "Org-level rules."),
    _n("backend/tests/test_rules_org.py", "A conflict between org and project rules."),
    _n("fleet/src/gbagent/heartbeat.py", "The agent's heartbeat loop."),
    _n("fleet/src/gbfleet/heartbeat.py", "The supervisor's heartbeat thread."),
    _n("fleet/tests/test_heartbeat.py", "The heartbeat acts on a directive."),
    _n("fleet/src/gbfleet/matrix.py", "The capability matrix."),
    _n("fleet/tests/test_matrix.py", "A directive does not change the matrix."),
    _n("backend/app/services/links.py", "Typed item links, cross-project within an org."),
    _n("backend/app/services/items.py", "Items: create, update, claim."),
    _n("backend/app/routers/items.py", "Item routes."),
    _n("backend/app/mcp_server.py", "The MCP tool surface."),
    _n("backend/app/services/fleet.py", "Fleet agents, roles and directives."),
    _n("backend/app/services/waits.py", "Typed waits."),
    _n("fleet/src/gbfleet/waits.py", "The supervisor's view of waits."),
    _n("backend/app/services/alerts.py", "In-app alerts."),
    _n("backend/app/models/__init__.py", "ORM models."),
    _n("backend/alembic/versions/0001_init.py", "Initial schema."),
    _n("backend/app/routers/prds.py", "PRD routes."),
    _n("web/src/features/rules/RulesPage.tsx", "The Rules page."),
    _n("web/src/features/tracker/Tracker.tsx", "The tracker board."),
    _n("web/src/features/tracker/Card.tsx", "A tracker card."),
]

_P104_EDGES = [
    {"src": m, "dst": t, "type": "tested_by"} for m, t in (
        ("backend/app/services/project_sync_client.py", "backend/tests/test_project_sync_client.py"),
        ("backend/app/services/question_recipients.py", "backend/tests/test_question_recipients.py"),
        ("backend/app/services/agent_chat.py", "backend/tests/test_agent_chat.py"),
        ("backend/app/services/link_device.py", "backend/tests/test_link_device.py"),
        ("backend/app/services/rules_org.py", "backend/tests/test_rules_org.py"),
        ("fleet/src/gbfleet/matrix.py", "fleet/tests/test_matrix.py"),
    )
] + [
    {"src": "fleet/tests/test_heartbeat.py", "dst": "fleet/src/gbagent/heartbeat.py",
     "type": "imports"},
    {"src": "backend/app/mcp_server.py", "dst": "backend/app/services/links.py",
     "type": "imports"},
    {"src": "backend/app/services/links.py", "dst": "backend/app/services/items.py",
     "type": "imports"},
]


def _p104_dry(client, auth, monkeypatch):
    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P104", "body": _P104_BODY},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), _P104_GRAPH, _P104_EDGES)
    dry = decompose(client, auth, prd["id"])
    return prd, dry


_COMMON_WORDS = ("question", "note", "answer", "declined", "conflict", "directive",
                 "proposal")


def test_p104_proposes_no_file_only_a_common_word_led_to(client, auth, monkeypatch):
    """No touchpoint's only evidence is a common word matched through a test or consumer."""
    _prd, dry = _p104_dry(client, auth, monkeypatch)
    by = {p["section"]: p for p in dry["proposals"]}
    assert set(by) == {_P104_S1_T, _P104_S2_T, _P104_S3_T, _P104_S4_T, _P104_S5_T}
    for section, proposal in by.items():
        for e in proposal["touchpoint_evidence"]:
            for word in _COMMON_WORDS:
                assert not (f"names `{word}`;" in e["evidence"]
                            and "code graph's entry" in e["evidence"]), (section, e)
        paths = _all_paths(proposal)
        for wrong in ("backend/app/services/project_sync_client.py",
                      "backend/app/services/agent_chat.py",
                      "backend/app/services/link_device.py",
                      "backend/app/services/rules_org.py",
                      "fleet/src/gbagent/heartbeat.py", "fleet/src/gbfleet/heartbeat.py",
                      "fleet/src/gbfleet/matrix.py"):
            assert wrong not in paths, (section, wrong)
    # S1 says `question` only as a message kind; S5 names `question_recipients` itself.
    assert "backend/app/services/question_recipients.py" not in _all_paths(by[_P104_S1_T])
    assert "backend/app/services/question_recipients.py" in _all_paths(by[_P104_S5_T])


def _hold_decompose(monkeypatch) -> threading.Event:
    """No inline wait, and the work does not start until the returned gate is set: the POST
    answers `pending` on any runner, fast or slow."""
    gate = threading.Event()
    real = prd_svc.decompose

    def held(*args, **kwargs):
        gate.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(prd_svc, "decompose", held)
    monkeypatch.setattr(decompose_svc, "INLINE_SECONDS", 0)
    return gate


def test_a_dry_run_slower_than_the_inline_wait_is_read_when_finished(
        client, auth, monkeypatch):
    """GRPH-3170: past `INLINE_SECONDS` the POST answers `pending` with no proposals, and
    `_p104_dry` handed that to its tests as the result."""
    gate = _hold_decompose(monkeypatch)
    replies = []
    real_run = decompose_svc.run

    def run(*args, **kwargs):
        if replies:
            gate.set()  # only a caller that sends the call again lets the work run
        out = real_run(*args, **kwargs)
        replies.append(out.get("pending"))
        return out

    monkeypatch.setattr(decompose_svc, "run", run)
    _prd, dry = _p104_dry(client, auth, monkeypatch)
    assert replies[0] is True and replies[-1] is not True, replies
    assert {_P104_S1_T, _P104_S3_T} <= {p["section"] for p in dry["proposals"]}


def test_a_dry_run_that_never_finishes_fails_naming_the_pending_reply(
        client, auth, monkeypatch):
    """The failure says the reply was `pending`, not that a section is missing."""
    gate = _hold_decompose(monkeypatch)
    monkeypatch.setattr(decompose_call, "PENDING_LIMIT_S", 0)
    try:
        with pytest.raises(pytest.fail.Exception, match="still `pending`"):
            _p104_dry(client, auth, monkeypatch)
    finally:
        gate.set()
        for t in threading.enumerate():
            if t.name.startswith("decompose-"):
                t.join(30)


def test_p104_s1_is_not_ordered_after_s3(client, auth, monkeypatch):
    """S1 defines the message ("**Messages.**"); S3 delivers it, so S3 depends on S1."""
    _prd, dry = _p104_dry(client, auth, monkeypatch)
    by = {p["section"]: p for p in dry["proposals"]}
    assert _P104_S3_T not in _deps(by[_P104_S1_T]), by[_P104_S1_T]["depends_on"]
    assert _P104_S1_T in _deps(by[_P104_S3_T]), by[_P104_S3_T]["depends_on"]
    s1 = {e["path"]: e for e in by[_P104_S1_T]["touchpoint_evidence"]}
    assert s1["backend/app/services/messages.py"]["create"] is True
    s3 = {e["path"]: e for e in by[_P104_S3_T]["touchpoint_evidence"]}
    assert s3["backend/app/services/messages.py"]["create"] is False
    assert s3["backend/app/services/messages.py"]["created_by"] == _P104_S1_T
    assert dry["link_cycles"] == []


def test_p104_s4_names_resolve_to_their_modules(client, auth, monkeypatch):
    """`links.link_endpoints` is links.py; `HIDDEN_REF`, which the PRD writes as
    `items.HIDDEN_REF`, is the services items.py and not the shorter router."""
    _prd, dry = _p104_dry(client, auth, monkeypatch)
    by = {p["section"]: p for p in dry["proposals"]}
    s4 = by[_P104_S4_T]
    assert "backend/app/services/links.py" in s4["touchpoints"], s4["touchpoint_evidence"]
    assert "backend/app/services/items.py" in s4["touchpoints"], s4["touchpoint_evidence"]
    assert "backend/app/routers/items.py" not in s4["touchpoints"]
    assert _P104_S4_T not in dry["no_touchpoints"]


def test_p104_s5_view_is_ui(client, auth, monkeypatch):
    """"An org-level view lists …" is UI work: S5 carries a web/ touchpoint."""
    _prd, dry = _p104_dry(client, auth, monkeypatch)
    by = {p["section"]: p for p in dry["proposals"]}
    s5 = by[_P104_S5_T]
    in_ui = any(u["section"] == _P104_S5_T for u in dry["ui_items"])
    web = [t for t in s5["touchpoints"] if t.startswith("web/")]
    assert in_ui or web, s5["touchpoint_evidence"]
    # GRPH-1988: the view's own file, not the bare screens directory.
    assert web == ["web/src/features/oversight/OversightView.tsx"]
    # S3 mentions "the S5 oversight view" without describing it, and gets no web/ path.
    assert not [t for t in by[_P104_S3_T]["touchpoints"] if t.startswith("web/")]


def test_p104_a_clause_naming_several_sections_lands_on_each(client, auth, monkeypatch):
    _prd, dry = _p104_dry(client, auth, monkeypatch)
    by = {p["section"]: p for p in dry["proposals"]}

    def has(section, prefix):
        return any(c.startswith(prefix) for c in by[section]["acceptance"])

    for section in (_P104_S1_T, _P104_S2_T, _P104_S4_T):
        assert has(section, "**Sabotage (S1, S2, S4):**"), (section, by[section]["acceptance"])
    for section in (_P104_S3_T, _P104_S5_T):
        assert not has(section, "**Sabotage"), section
    for section in (_P104_S1_T, _P104_S2_T):
        assert has(section, "**S1, S2:**"), section
    assert not has(_P104_S4_T, "**S1, S2:**")
    # A clause led by one label is unchanged: it still goes where the text puts it.
    assert has(_P104_S3_T, "**S3:**")


def test_lead_sections_read_only_the_lead():
    titles = [_P104_S1_T, _P104_S2_T, _P104_S4_T]
    assert prd_svc._lead_sections("**Sabotage (S1, S2, S4):** x", "", titles) == titles
    assert prd_svc._lead_sections("S1, S2: x", "", titles) == titles[:2]
    assert prd_svc._lead_sections("A thing, as S1 and S2 say.", "", titles) == []
    assert prd_svc._lead_sections("x", "S2 and S4", titles) == [_P104_S2_T, _P104_S4_T]
    assert prd_svc.clause_sections("**Sabotage (S1, S9):** x", "", titles) != titles


def test_a_module_symbol_resolves_to_the_services_module():
    nodes = [_ns(n["path"], n["kind"], n["name"], n["summary"]) for n in _P104_GRAPH]
    out = prd_svc._resolve_named_things(nodes, "Today `links.link_endpoints` reads both.")
    assert [(p, c) for _o, p, _e, c in out] == [("backend/app/services/links.py", False)]
    out = prd_svc._resolve_named_things(nodes, "Render `items.render_ref`.")
    assert [p for _o, p, _e, _c in out] == ["backend/app/services/items.py"]
    out = prd_svc._resolve_named_things(nodes, "Render `HIDDEN_REF`.",
                                        qualifiers={"hidden_ref": "items"})
    assert [p for _o, p, _e, _c in out] == ["backend/app/services/items.py"]
    assert prd_svc._resolve_named_things(nodes, "Render `HIDDEN_REF`.") == []
    # One file of the stem outside services is still the module.
    out = prd_svc._resolve_named_things(nodes, "Add to `mcp_server.TOOLS`.")
    assert [p for _o, p, _e, _c in out] == ["backend/app/mcp_server.py"]
    assert prd_svc.module_qualifiers(
        "`services/links.link_endpoints` and `items.HIDDEN_REF`") == {
        "link_endpoints": "links", "hidden_ref": "items"}


def test_a_plain_word_places_no_file_through_a_test_that_uses_it():
    nodes = [_ns(n["path"], n["kind"], n["name"], n["summary"]) for n in _P104_GRAPH]
    edges = [_es(e["src"], e["dst"], e["type"]) for e in _P104_EDGES]
    for word in ("question", "note", "directive", "answer", "conflict"):
        assert prd_svc._resolve_named_things(nodes, f"A `{word}`.", edges) == [], word
    # Two same-named files in different trees: the bare word does not say which.
    assert prd_svc._resolve_named_things(nodes, "On `heartbeat`.", edges) == []
    # A single file of that name is that file only when its directory is named too
    # (GRPH-2028): on its own the word is still English.
    assert prd_svc._resolve_named_things(nodes, "Change `alerts`.", edges) == []
    out = prd_svc._resolve_named_things(nodes, "Change the `alerts` service.", edges)
    assert [p for _o, p, _e, _c in out] == ["backend/app/services/alerts.py"]


def test_the_defining_section_owns_a_create_another_section_found():
    order = ["S1. Threads", "S3. Delivery"]
    ev = {order[0]: [], order[1]: [_create("backend/app/services/messages.py", "message")]}
    texts = {order[0]: "- **Messages.** Each message has a kind.",
             order[1]: "A message is a durable record."}
    edges = prd_svc.propose_creation_links(order, ev, texts, [])
    assert [(e["section"], e["depends_on"]) for e in edges] == [(order[1], order[0])]
    assert [e["path"] for e in ev[order[0]]] == ["backend/app/services/messages.py"]
    assert ev[order[0]][0]["create"] is True
    assert ev[order[1]][0]["created_by"] == order[0]


# ── GRPH-1988: decompose on rebaselined P104 (v1.1) ────────────────────────────────────────
#
# At 2026.11.76, after GRPH-1980, the rebaselined P104 still could not be filed. S1, which
# introduces the link, the thread and its messages, got no touchpoints, because it never
# says "is a record" — S5 says it for S1's things ("Links, threads, messages and
# suggestions are new records in the box's own ledger (new tables)"). With nothing created
# by S1, no section depended on it. S3's new MCP tools never placed `mcp_server.py`. S2's
# split pieces carried no acceptance, and S5's view got the bare `web/src/features/`.
# The fixture is v1.1's S1 to S5 text verbatim; the graph is GRPH-1980's.

_P104R_PROBLEM = _P104_PROBLEM + """\
- **No message, comment or inbox tool on the MCP server.** None of the 82 tools in \
`mcp_server.TOOLS` sends, lists or answers a message.
"""

_P104R_S2 = """\
The one proposal is a `suggested_item` comment. It carries `{kind, title, description, \
touchpoints, tags, status}` for the other side's PRD. This replaces ticket drafts in /tmp \
files.

- **The receiving side files it with its own key.** The new item is created in the \
receiving project, on the receiving PRD (`prd_id` set to it). The sender never gets write \
access to the receiving project.
- **A person by default** (owner, 2026-11-27). Filing a `suggested_item` needs a person \
with write access on the receiving side. One org-wide setting can let a receiving agent \
file it.
- **The filer may add one dependency link** between the new item and an item on the \
sender's PRD, in either direction. That is allowed under the link's visibility (S4).
- **The outcome posts back to the thread.** It is `filed` with the new item's id, \
`declined`, or `conflict`, with a stable machine-readable reason code plus a message.
  - Codes include `needs_person`, `not_allowed`, `prd_closed`, `unlinked`, \
`already_decided`, and the receiving tool's own refusal code.
  - A validation failure carries the full refusal `create_item` would have returned (its \
code and its message naming the field), never a generic "invalid", so the sender's agent \
can correct it without a person.
- **First decision wins** (owner, 2026-11-27). Deciding a `suggested_item`, or a link \
request (S1), is atomic. Any later or concurrent call gets `already_decided` with the \
stored outcome and changes nothing.
- **No automatic retry.** A corrected suggestion is a new comment, and the declined one \
stays on the thread with its reason.
- **Who can read a suggestion.** Its content, including `description`, is a message on the \
pair thread. So it is readable by exactly the people and agents who can read the thread \
(S1), and there is no redaction step. A sender who can't share something with the other \
project leaves it out.
- **No other proposal actions** (owner, 2026-11-27). `answer` is a reply to a `question`. \
A `link` is made by the filer when it files a `suggested_item`, or by either side's own \
`link_items` under S4.
"""

_P104R_S3 = """\
There's no new client feature.
- **Durable, stored until read.** Requests and messages are durable records. They are \
never dropped because nobody is working the receiving PRD when they arrive.
- **Delivered to the PRD, not to a session.** A pending link request, or a new message on \
a pair thread, is pending for each side's PRD until someone working that PRD has read it.
  - "Working that PRD" means its owner, or any agent that holds or claims an item on it.
  - It shows in `get_context`, and as a `directive` on `heartbeat` and `claim_*` results \
for those agents. That is the same channel `waits.answer_directive` already uses ("a \
response carrying a `directive` field must be acted on").
- **When nobody is working the PRD,** it stays pending there and in the S5 oversight view, \
and the S5 age alert raises it.
- **New MCP tools:** `request_prd_link`, `decide_prd_link`, `post_comment`, \
`list_threads`, and `file_suggested_item` (file or decline).
"""

_P104R_S4 = """\
- **An accepted PRD link is the visibility grant** (owner, 2026-11-27). It replaces the \
v1.0 per-project-pair grant. Each side sees the other PRD's title and status, and that \
PRD's items: id, title, status and project tag. Nothing outside the two PRDs becomes visible.
- **Metadata only.** Item bodies, evidence, acceptance and comments are never exposed by \
the link. Reading them still needs ordinary read access. A link is not cross-project read \
access.
- **Linking under a PRD link.** A dependency link may join an item on one linked PRD with \
an item on the other when the caller can write the dependent item. Today \
`links.link_endpoints` requires read on both. Any other cross-project pair keeps today's \
rule, including the one indistinguishable refusal.
- **Rendering.** Both sides render the far item with its real id, title and status \
instead of `HIDDEN_REF`.
- **Unlinking.** It hides them again: existing dependency links stay, still block, and \
render as `HIDDEN_REF`.
- **Readiness.** When the far item is done, the dependent becomes ready, as for an \
in-project dependency.
- **On a linked box,** the rule is applied where `link_items` already goes: the cloud, \
inside the org.
"""

_P104R_S5 = """\
- **The oversight view.** An org-level view lists every pending link request and every \
open pair thread: the two PRDs, their projects, the latest kind, age, and the outcome of \
each `suggested_item`. Links, threads, messages and suggestions are new records in the \
box's own ledger (new tables), and are in this PRD's scope, not the deferred console half.
- **People can act on any of it.** A person can accept or decline a link request, answer \
a `question`, and file or decline a `suggested_item`.
- **Audit.** Every request, decision, message and filing is in the audit log (`events`).
- **Stale alert.** A pending link request, an unanswered `question`, or an undecided \
`suggested_item` past an age the org sets is flagged in the view. It is also raised \
through the box's existing alert path (`alerts_svc`).
  - Recipients come from the P75 rule, `question_recipients`, for the receiving PRD: its \
owner if they can read its project, otherwise that project's owners with read access.
  - When that finds nobody, the alert goes to the org's owners.
  - There is no email. The alert clears when the thing is decided.
- **Retention.** Links and threads are kept, and nothing is deleted.
  - When either PRD closes, or the pair is unlinked, the thread becomes read-only. Any \
undecided `suggested_item` is withdrawn, with outcome `declined` and code `prd_closed` or \
`unlinked`.
  - Items already filed stay where they are, and are neither removed nor invalidated.
- **Scope.** Links join PRDs inside one Graphban instance and one org. Cross-instance \
belongs to the later console PRD.
"""

_P104R_ACCEPTANCE = """\
- **S1:** an agent on PRD A-P1 in project A requests a link to PRD B-P2 in project B. \
Under the default setting, a B agent's accept is refused `needs_person`, and a person in B \
accepts. Exactly one thread exists for the pair, and a second request returns that same \
link. A request to a PRD in another org gets the same refusal as one to a missing PRD.
- **S1:** an agent with a B-only key reads and posts on the pair thread, sees A-P1's id, \
title and status, and can't read A-P1's body.
- **S2:** a `suggested_item` from A, filed by a person in B, creates the item in B on B-P2 \
with B's key, and posts `filed` with the new id back to the thread. A's key still can't \
write B.
- **S2:** a declined `suggested_item` posts its reason code and creates nothing.
- **S3:** a new message on the pair thread shows up as a `directive` on the next \
`heartbeat` from an agent holding an item on B-P2.
- **S4:** a B-P2 item depending on an A-P1 item renders the A item's real id, title and \
status on both sides, and becomes ready when that item is done. After unlink, it renders \
as `HIDDEN_REF` and still blocks.
- **S5:** an undecided `suggested_item` past the org's age raises an alert to B-P2's \
owner, or to the org's owners when no owner can be found. Closing A-P1 withdraws it with \
`prd_closed`.
- **Sabotage:**
  - File a `suggested_item` with the sender's key, and a test fails.
  - Show a linked PRD's item body to a reader without read access, and a test fails.
  - Render a far dependency as `HIDDEN_REF` while the link is accepted, and a test fails.
  - Let an agent accept a link under the default setting, and a test fails.
"""

_P104R_BODY = "\n".join([
    "# Cross-project threads", "", _P104R_PROBLEM,
    f"## {_P104_S1_T}", "", _P104_S1, f"## {_P104_S2_T}", "", _P104R_S2,
    f"## {_P104_S3_T}", "", _P104R_S3, f"## {_P104_S4_T}", "", _P104R_S4,
    f"## {_P104_S5_T}", "", _P104R_S5, "## Acceptance", "", _P104R_ACCEPTANCE,
])


def _p104r_dry(client, auth, monkeypatch):
    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P104 v1.1", "body": _P104R_BODY},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), _P104_GRAPH, _P104_EDGES)
    dry = decompose(client, auth, prd["id"])
    return prd, dry


def test_p104r_s1_creates_the_records_a_sibling_section_lists(client, auth, monkeypatch):
    """S5 lists links, threads, messages and suggestions as new records; S1 introduces the
    first three, so S1 gets their service, model and migration homes."""
    _prd, dry = _p104r_dry(client, auth, monkeypatch)
    by = {p["section"]: p for p in dry["proposals"]}
    assert _P104_S1_T not in dry["no_touchpoints"]
    s1 = {e["path"]: e for e in by[_P104_S1_T]["touchpoint_evidence"]}
    for path in ("backend/app/services/threads.py", "backend/app/services/messages.py",
                 "backend/app/models/", "backend/alembic/versions/"):
        assert s1.get(path, {}).get("create") is True, (path, s1)
    # The suggestion is S2's: S1 only points at it ("see S2").
    assert "backend/app/services/suggestions.py" not in s1
    s2 = {e["path"]: e for e in by[_P104_S2_T]["touchpoint_evidence"]}
    assert s2["backend/app/services/suggestions.py"]["create"] is True
    # S5, which only views the records, creates none of them.
    assert not [e for e in by[_P104_S5_T]["touchpoint_evidence"]
                if e["path"].startswith("backend/") and e.get("create")]


def test_p104r_every_later_section_depends_on_s1(client, auth, monkeypatch):
    _prd, dry = _p104r_dry(client, auth, monkeypatch)
    by = {p["section"]: p for p in dry["proposals"]}
    for section in (_P104_S2_T, _P104_S3_T, _P104_S4_T, _P104_S5_T):
        assert _P104_S1_T in _deps(by[section]), (section, by[section]["depends_on"])
    assert not _deps(by[_P104_S1_T]), by[_P104_S1_T]["depends_on"]
    assert dry["link_cycles"] == []


def test_p104r_new_mcp_tools_place_the_mcp_server(client, auth, monkeypatch):
    _prd, dry = _p104r_dry(client, auth, monkeypatch)
    by = {p["section"]: p for p in dry["proposals"]}
    assert "backend/app/mcp_server.py" in by[_P104_S3_T]["touchpoints"], \
        by[_P104_S3_T]["touchpoint_evidence"]
    for section in (_P104_S1_T, _P104_S2_T, _P104_S4_T, _P104_S5_T):
        assert "backend/app/mcp_server.py" not in by[section]["touchpoints"], section


def test_p104r_s5_view_is_a_specific_web_file(client, auth, monkeypatch):
    _prd, dry = _p104r_dry(client, auth, monkeypatch)
    by = {p["section"]: p for p in dry["proposals"]}
    s5 = by[_P104_S5_T]
    in_ui = any(u["section"] == _P104_S5_T for u in dry["ui_items"])
    web = [t for t in s5["touchpoints"] if t.startswith("web/")]
    assert in_ui or (web and all(not t.endswith("/") for t in web)), s5["touchpoint_evidence"]
    assert web == ["web/src/features/oversight/OversightView.tsx"]


def test_p104r_no_split_piece_is_offered_without_acceptance(client, auth, monkeypatch):
    _prd, dry = _p104r_dry(client, auth, monkeypatch)
    pieces = [(p["section"], s) for p in dry["proposals"] for s in p["sub_items"]]
    assert pieces, "S2 is oversized and should offer a split"
    for section, sub in pieces:
        assert sub["acceptance"], (section, sub["heading"])
        assert sub["clauses"] or sub["acceptance"]
    s2 = next(p for p in dry["proposals"] if p["section"] == _P104_S2_T)
    offered = [c for s in s2["sub_items"] for c in s["acceptance"]]
    # Every one of the parent's clauses is on a piece.
    assert set(s2["acceptance"]) <= set(offered), (s2["acceptance"], offered)


def test_new_record_owners_reads_a_list_and_gives_each_to_its_introducer():
    body = ("## A. Threads\n\n- **Messages.** Each message has a kind. A thread holds them.\n"
            "\n## B. Proposals\n\nA suggestion on a thread.\n"
            "\n## C. Oversight\n\nThreads, messages and suggestions are new records "
            "(new tables). These are new records too.\n")
    owners = prd_svc.new_record_owners(body)
    assert [n for n, _s in owners["A. Threads"]] == ["thread", "message"]
    assert [n for n, _s in owners["B. Proposals"]] == ["suggestion"]
    assert "C. Oversight" not in owners
    assert prd_svc.new_record_owners("## A. X\n\nAn item is a record.\n") == {}


def test_mcp_home_needs_the_phrase_and_prefers_the_server():
    nodes = [_ns(n["path"], n["kind"], n["name"], n["summary"]) for n in _P104_GRAPH] + [
        _ns("fleet/src/gbfleet/mcp.py", "file", "", "The fleet's MCP client."),
        _ns("backend/alembic/versions/0003_roadmap_mcp.py", "file", "", "MCP tables."),
    ]
    out = prd_svc._mcp_home(nodes, "**New MCP tools:** `post_comment`.")
    assert [p for p, _e, _c in out] == ["backend/app/mcp_server.py"]
    assert prd_svc._mcp_home(nodes, "Reached over the MCP server.") == []


# ---- GRPH-1995: a create cut off after S1 is completed exactly by a rerun -------------
# P104 timed out at the MCP client with S1 filed. The rerun filed S2..S5 and wrote only
# the one link between two of its own items: every "depends on S1" link was dropped,
# because S1's item came from the earlier call.

_P104_SHAPE = """\
# Messages

## Message store
A message is a durable record kept in the message store.

## Sending
Sending writes into the Message store section.

## Inbox
The inbox reads from the Message store section.

## Read receipts
Read receipts mark what the inbox showed, using the Message store section.

## Retention
Retention prunes what the Message store section holds, after Sending has written.

## Acceptance criteria
### Message store
- a message is stored
### Sending
- a message is sent
### Inbox
- the inbox lists messages
### Read receipts
- a receipt is recorded
### Retention
- old messages are pruned
"""


def test_a_rerun_after_a_cut_off_create_writes_every_previewed_link(
        client, auth, monkeypatch):
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Item, Link
    from app.services import items as items_svc
    from tests.prd_approve import approve_id

    prd = client.post("/api/prds", json={"title": "P104 shape", "body": _P104_SHAPE},
                      headers=auth).json()
    approve_id(prd["id"])
    db = SessionLocal()
    preview = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]))
    wanted = {(p["section"], d["section"]) for p in preview["proposals"]
              for d in p["depends_on"]}
    s1 = "Message store"
    # The shape is only a test of this if S1 is a target and some link is not on S1.
    assert {dep for _sec, dep in wanted} >= {s1}
    assert any(dep != s1 for _sec, dep in wanted)

    real = items_svc.create_item
    calls = {"n": 0}

    def cut_off(*a, **kw):
        calls["n"] += 1
        if calls["n"] > 1:
            raise TimeoutError("The operation timed out")
        return real(*a, **kw)

    monkeypatch.setattr(items_svc, "create_item", cut_off)
    with pytest.raises(TimeoutError):
        prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True)
    monkeypatch.setattr(items_svc, "create_item", real)
    # GRPH-3139. A create is one transaction: the cut-off call filed nothing, so a retry
    # cannot file anything twice.
    assert list(db.scalars(select(Item).where(Item.prd_id == prd["id"]))) == []
    # S1 covered by an earlier call, or a person, before the rerun (GRPH-1995).
    s1_body = next(p for p in preview["proposals"] if p["section"] == s1)
    real(db, title=s1_body["title"], description=s1_body["description"],
         project_id=prd["project_id"], prd_id=prd["id"], prd_section=s1, kind="feature")
    first = list(db.scalars(select(Item).where(Item.prd_id == prd["id"])))
    assert [it.prd_section for it in first] == [s1]

    rerun = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True)
    assert rerun["links_skipped"] == []
    # The rerun's preview names the item covering S1, so the caller can see what it links.
    for p in rerun["proposals"]:
        for d in p["depends_on"]:
            if d["section"] == s1:
                assert d["items"] == [first[0].key]

    items = list(db.scalars(select(Item).where(Item.prd_id == prd["id"])))
    section_of = {it.id: it.prd_section for it in items}
    assert sorted(section_of.values()) == sorted(
        [s1, *(p["section"] for p in rerun["proposals"])])
    rows = list(db.scalars(select(Link).where(
        Link.type == "dependency", Link.a.in_(section_of), Link.b.in_(section_of))))
    stored = {(section_of[r.a], section_of[r.b]) for r in rows}
    assert stored == wanted
    assert len(rows) == len(wanted)  # once each
    # The reply names every link it made, the ones onto the earlier call's item included.
    assert {(row["section"], row["depends_on"]) for row in rerun["links"]} == wanted
    db.close()


def test_a_caller_may_add_a_link_onto_a_section_already_covered(client, auth):
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Link
    from tests.prd_approve import approve_id

    body = ("# Pair\n\n## Ingest\nread the feed\n\n## Export\nwrite rows out\n\n"
            "## Acceptance criteria\n### Ingest\n- feed is read\n### Export\n- rows written\n")
    prd = client.post("/api/prds", json={"title": "Pair", "body": body}, headers=auth).json()
    done = client.post("/api/items", json={"title": "ingest, built", "prd_id": prd["id"],
                                           "prd_section": "Ingest"}, headers=auth).json()
    approve_id(prd["id"])
    db = SessionLocal()
    out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True,
                            add_links=[{"section": "Export", "depends_on": "Ingest"}])
    rows = list(db.scalars(select(Link).where(Link.type == "dependency",
                                              Link.a.in_(out["created"]))))
    assert [(r.a, r.b) for r in rows] == [(out["created"][0], done["id"])]
    db.close()


# ---- GRPH-2003: S2 got S1's clauses and every sabotage clause --------------------------
# P104 v1.1's acceptance is a flat list led `**S1:**` to `**S5:**`, plus a bare
# `**Sabotage:**` bullet whose four children belong to S2 (sender's key), S4 (item body,
# HIDDEN_REF) and S1 (agent accepts under the default). The create that filed S2 ran after
# S1 had been filed: S2's item got both S1 clauses and all four sabotages, and two
# reviewers could not sign off a sound build.

_P104R_TITLES = [_P104_S1_T, _P104_S2_T, _P104_S3_T, _P104_S4_T, _P104_S5_T]
_SAB_SENDER = "**Sabotage:** File a `suggested_item` with the sender's key"
_SAB_BODY = "**Sabotage:** Show a linked PRD's item body"
_SAB_HIDDEN = "**Sabotage:** Render a far dependency as `HIDDEN_REF`"
_SAB_ACCEPT = "**Sabotage:** Let an agent accept a link under the default"


def _owner_of(by_section, prefix):
    return [s for s, clauses in by_section.items() if any(c.startswith(prefix) for c in clauses)]


def test_p104r_each_clause_lands_on_its_own_section_only():
    bodies = prd_svc.section_bodies(_P104R_BODY)
    by, unassigned = prd_svc.assign_acceptance(_P104R_BODY, _P104R_TITLES, bodies)
    assert unassigned == []
    for title in _P104R_TITLES:
        label = title.split(".")[0]
        assert _owner_of(by, f"**{label}:**") == [title], (label, by)
    assert _owner_of(by, _SAB_SENDER) == [_P104_S2_T]
    assert _owner_of(by, _SAB_BODY) == [_P104_S4_T]
    assert _owner_of(by, _SAB_HIDDEN) == [_P104_S4_T]
    assert _owner_of(by, _SAB_ACCEPT) == [_P104_S1_T]
    # No clause is the group: each sabotage is one clause of its own.
    assert not [c for cs in by.values() for c in cs if c.count("a test fails") > 1]


def test_p104r_a_rerun_after_s1_keeps_s1s_clauses_off_s2():
    """S1 filed earlier: its clauses are its own, not S2's, and not unassigned either."""
    bodies = prd_svc.section_bodies(_P104R_BODY)
    later = _P104R_TITLES[1:]
    by, unassigned = prd_svc.assign_acceptance(_P104R_BODY, later, bodies, _P104R_TITLES)
    assert unassigned == []
    assert _owner_of(by, "**S1:**") == []
    assert _owner_of(by, _SAB_ACCEPT) == []
    s2 = by[_P104_S2_T]
    assert len(s2) == 3, s2
    assert [c for c in s2 if c.startswith("**S2:**")] == s2[:2]
    assert s2[2].startswith(_SAB_SENDER)


def test_a_bare_lead_child_that_names_no_section_is_unassigned():
    body = _P104R_BODY.replace(
        "  - Let an agent accept a link",
        "  - Paint the bikeshed mauve, and a test fails.\n  - Let an agent accept a link")
    bodies = prd_svc.section_bodies(body)
    by, unassigned = prd_svc.assign_acceptance(body, _P104R_TITLES, bodies)
    assert unassigned == ["**Sabotage:** Paint the bikeshed mauve, and a test fails."]
    assert _owner_of(by, "**Sabotage:** Paint") == []


def test_a_parent_with_text_of_its_own_keeps_its_children():
    body = ("## A. Import\n\nThe import run files proposals.\n\n## Acceptance\n\n"
            "- **A:** `gban rules import` files:\n  - one proposal\n  - two proposals\n"
            "- **Sabotage:**\n  - Drop the import, and a test fails.\n")
    clauses = [c for c, _g in prd_svc.acceptance_clauses(body)]
    assert clauses == ["**A:** `gban rules import` files:\n  - one proposal\n  - two proposals",
                       "**Sabotage:** Drop the import, and a test fails."]


def test_p104r_rerun_files_s2_with_only_its_own_clauses(client, auth, monkeypatch):
    from app.db import SessionLocal
    from app.services import items as items_svc
    from tests.prd_approve import approve_id

    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P104 v1.1", "body": _P104R_BODY},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), _P104_GRAPH, _P104_EDGES)
    client.post("/api/items", json={"title": "S1, filed earlier", "prd_id": prd["id"],
                                    "prd_section": _P104_S1_T}, headers=auth)
    approve_id(prd["id"])
    db = SessionLocal()
    out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True)
    assert out["unassigned_clauses"] == []
    # S2 is oversized (3 clauses) and offers two pieces, so it is filed as those pieces
    # (GRPH-2329). Together they carry S2's three clauses and nothing of S1's.
    s2_items = [it for it in (items_svc.get_item(db, i) for i in out["created"])
                if it.prd_section == _P104_S2_T]
    assert len(s2_items) == 2
    lines = []
    for s2 in s2_items:
        acceptance = s2.description.split("## Acceptance", 1)[1].split("\n\n", 1)[0]
        lines += [ln for ln in acceptance.splitlines() if ln.startswith("- ")]
    assert len(lines) == 3, lines
    assert sum(ln.startswith("- **S2:**") for ln in lines) == 2
    assert sum(ln.startswith(f"- {_SAB_SENDER}") for ln in lines) == 1
    db.close()


# ---- GRPH-2004: a clause led by a section no call will file was silently dropped --------
# GRPH-2003 resolves a lead against every section, so `**S6:**` names S6 even when S6 is
# framing. With S6 neither on offer nor filed, `lead_owned_elsewhere` read the clause as
# another call's: it landed on no item and `unassigned_clauses` still read [].

_P104F_T = "S6. Framing notes"
_P104F_CLAUSE = "**S6:** the framing note is readable by a planner."
_P104F_BODY = _P104R_BODY.replace(
    "## Acceptance\n",
    f"## {_P104F_T}\n\n<!-- framing -->\nWhy threads matter to the people who read them.\n"
    f"## Acceptance\n\n- {_P104F_CLAUSE}\n", 1)


def test_a_clause_led_by_an_unfiled_section_is_its_own_answer():
    bodies = prd_svc.section_bodies(_P104F_BODY)
    assert _P104F_T in bodies
    later = _P104R_TITLES[1:]
    combined, _level, _per, unassigned, unfiled = prd_svc.claim_subheading_clauses(
        _P104F_BODY, later, bodies, _P104R_TITLES)
    assert unfiled == [{"clause": _P104F_CLAUSE, "sections": [_P104F_T]}]
    assert unassigned == []
    assert not [c for cs in combined.values() for c in cs if c == _P104F_CLAUSE]
    # GRPH-2003 unchanged: S1, filed earlier, still owns its clauses quietly.
    assert not [u for u in unfiled if u["sections"] == [_P104_S1_T]]
    assert _owner_of(combined, "**S1:**") == []


def test_decompose_reports_a_clause_of_a_framing_section(client, auth, monkeypatch):
    from app.db import SessionLocal
    from tests.prd_approve import approve_id

    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P104 v1.1f", "body": _P104F_BODY},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), _P104_GRAPH, _P104_EDGES)
    client.post("/api/items", json={"title": "S1, filed earlier", "prd_id": prd["id"],
                                    "prd_section": _P104_S1_T}, headers=auth)
    approve_id(prd["id"])
    db = SessionLocal()
    out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]))
    db.close()
    assert _P104F_T not in {p["section"] for p in out["proposals"]}
    assert out["unfiled_section_clauses"] == [{"clause": _P104F_CLAUSE,
                                               "sections": [_P104F_T]}]
    assert out["unassigned_clauses"] == []
    assert not [p for p in out["proposals"]
                if any(c == _P104F_CLAUSE for c in p.get("acceptance", []) or [])]


def test_a_framing_section_that_already_has_items_owns_its_clause_quietly(
        client, auth, monkeypatch):
    from app.db import SessionLocal
    from tests.prd_approve import approve_id

    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P104 v1.1g", "body": _P104F_BODY},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), _P104_GRAPH, _P104_EDGES)
    client.post("/api/items", json={"title": "framing, filed with prose", "prd_id": prd["id"],
                                    "prd_section": _P104F_T}, headers=auth)
    approve_id(prd["id"])
    db = SessionLocal()
    out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]))
    db.close()
    assert out["unfiled_section_clauses"] == []
    assert out["unassigned_clauses"] == []


def test_an_s1_lead_is_s1s_even_when_s2s_prose_names_it():
    """S2 says "Deciding a `suggested_item`, or a link request (S1), is atomic": by its
    words alone this clause is S2's. Its lead says S1, and the lead decides."""
    clause = ("**S1:** deciding a link request twice is atomic: the later call gets "
              "`already_decided` with the stored outcome.")
    bodies = prd_svc.section_bodies(_P104R_BODY)
    assert prd_svc._clause_section(clause, "", _P104R_TITLES, bodies) == _P104_S2_T
    assert prd_svc.clause_sections(clause, "", _P104R_TITLES, bodies) == [_P104_S1_T]
    body = _P104R_BODY.replace("- **S2:** a declined", f"- {clause}\n- **S2:** a declined")
    by, _un = prd_svc.assign_acceptance(body, _P104R_TITLES, bodies)
    assert _owner_of(by, "**S1:** deciding") == [_P104_S1_T]


_P106_SHAPE = """\
# Settings

## Settings UI
The AI settings page lists each provider with its model and lets a person change the
default model for the project.

**Setup wizard (rebaseline, scope-change).** A first-run wizard walks a new project
through picking a provider.
- The wizard asks for the provider and stores the chosen provider.
- The wizard can be skipped and resumed later from the settings page.

## Acceptance
- The AI settings page lists each provider with its default model
- The setup wizard stores the chosen provider
- The setup wizard can be skipped and resumed later
"""


def _settings_ui(client, auth, body):
    prd = client.post("/api/prds", json={"title": "Settings", "body": body},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    return {p["section"]: p for p in dry["proposals"]}["Settings UI"]


def test_a_lead_plus_one_bold_piece_splits_into_two(client, auth):
    """GRPH-2029: P106's lead paragraph is a piece, not framing on the one bold piece."""
    ui = _settings_ui(client, auth, _P106_SHAPE)
    assert ui["oversized_reason"] == "acceptance_clauses 3 > 2"
    assert ui["split_refused"] == ""
    by = {s["heading"]: s for s in ui["sub_items"]}
    assert set(by) == {"lead", "Setup wizard (rebaseline, scope-change)"}
    assert by["lead"]["acceptance"] == [
        "The AI settings page lists each provider with its default model"]
    assert by["Setup wizard (rebaseline, scope-change)"]["acceptance"] == [
        "The setup wizard stores the chosen provider",
        "The setup wizard can be skipped and resumed later",
    ]
    assert "AI settings page" in by["lead"]["description"]
    assert "AI settings page" not in by["Setup wizard (rebaseline, scope-change)"][
        "description"].split("## Acceptance")[0]


def test_one_bold_piece_and_no_lead_is_refused_without_denying_the_piece(client, auth):
    """Nothing to split the one piece from: refused, but never as "no bold piece"."""
    body = _P106_SHAPE.replace(
        "The AI settings page lists each provider with its model and lets a person change the\n"
        "default model for the project.\n\n", "")
    ui = _settings_ui(client, auth, body)
    assert ui["sub_items"] == []
    assert "acceptance_clauses 3 > 2" in ui["split_refused"]
    assert "no sub-heading or bold piece" not in ui["split_refused"]
    assert "only one piece ('Setup wizard (rebaseline, scope-change)')" in ui["split_refused"]


def test_split_pieces_keeps_the_lead_as_framing_beside_two_pieces():
    groups = [("", "lead"), ("A", "a"), ("B", "b")]
    assert prd_svc.split_pieces(groups) == ("lead", [("A", "a"), ("B", "b")])
    assert prd_svc.split_pieces([("", "lead"), ("A", "a")]) == (
        "", [("lead", "lead"), ("A", "a")])
    assert prd_svc.split_pieces([("A", "a")]) == ("", [("A", "a")])
    assert prd_svc.split_pieces([("", "only")]) == ("only", [])


# GRPH-2030: GRPH-P106's shape. Clause 2 repeats clause 1 for another harness, and the
# only section naming "the Grok CLI" is the decisions section.
_P106_ANAPHOR = """\
# Local harnesses

## Settings UI
AI settings lists each harness the laptop can run as available. Choosing one makes a
grill answer get graded by that harness after `gban setup` and `gban harness serve`.

## Scope and decisions
D6. The Grok CLI is a harness like Claude Code.

## Acceptance
1. On a laptop with Claude Code signed in, after `gban setup` and `gban harness serve`, AI settings lists Claude Code as available, and choosing it makes a grill answer get graded by it.
2. The same for the Grok CLI.
"""
_P106_ANAPHOR_TITLES = ["Settings UI", "Scope and decisions"]


def test_p106_an_anaphoric_clause_lands_with_the_clause_it_extends():
    bodies = prd_svc.section_bodies(_P106_ANAPHOR)
    by, unassigned = prd_svc.assign_acceptance(_P106_ANAPHOR, _P106_ANAPHOR_TITLES, bodies)
    assert unassigned == []
    assert _owner_of(by, "On a laptop") == ["Settings UI"]
    assert _owner_of(by, "The same for the Grok CLI.") == ["Settings UI"]
    assert "Scope and decisions" not in by


def test_p106_claim_subheading_clauses_routes_the_anaphor_with_its_antecedent():
    bodies = prd_svc.section_bodies(_P106_ANAPHOR)
    combined, _level, _pieces, unassigned, unfiled = prd_svc.claim_subheading_clauses(
        _P106_ANAPHOR, _P106_ANAPHOR_TITLES, bodies)
    assert unassigned == [] and unfiled == []
    assert combined["Settings UI"][1] == "The same for the Grok CLI."
    assert "Scope and decisions" not in combined


# GRPH-2032: the antecedent matches no section while the anaphor's own text does
# ("the Grok CLI" -> "Scope and decisions"). Gating on the clause's own text would mark
# the anaphor assigned while nothing places it, so it would vanish from `unassigned`.
_ANAPHOR_ORPHAN_ANTECEDENT = _P106_ANAPHOR.split("## Acceptance")[0] + """\
## Acceptance
1. The zebra migration runs nightly and writes a manifest.
2. The same for the Grok CLI.
"""


def test_claim_subheading_clauses_reports_an_anaphor_whose_antecedent_matches_no_section():
    bodies = prd_svc.section_bodies(_ANAPHOR_ORPHAN_ANTECEDENT)
    combined, _level, _pieces, unassigned, unfiled = prd_svc.claim_subheading_clauses(
        _ANAPHOR_ORPHAN_ANTECEDENT, _P106_ANAPHOR_TITLES, bodies)
    assert unassigned == ["The zebra migration runs nightly and writes a manifest.",
                          "The same for the Grok CLI."]
    assert unfiled == []
    assert not any("The same for the Grok CLI." in clauses for clauses in combined.values())


def test_anaphoric_openings_route_as_their_antecedent_and_others_as_themselves():
    body = ("## Settings UI\nAI settings lists harnesses.\n\n"
            "## Scope and decisions\nD6. The Grok CLI.\n\n## Acceptance\n"
            "- AI settings lists Claude Code.\n- Likewise the Grok CLI.\n"
            "- Same as above for Codex.\n- The Grok CLI is in scope and decisions.\n")
    routes = prd_svc.acceptance_routes(body)
    assert [r[2] for r in routes] == ["AI settings lists Claude Code."] * 3 + [
        "The Grok CLI is in scope and decisions."]
    # A first clause has nothing to refer back to and routes as itself.
    lone = prd_svc.acceptance_routes("## Acceptance\n- The same for the Grok CLI.\n")
    assert lone[0][2] == "The same for the Grok CLI."


# GRPH-2034: the real GRPH-P106 v1.2 (body_hash 8cf94283927532db), verbatim. "the bridge" is
# this PRD's ordinary noun for a component, and "Scope and decisions" is a D1–D7 list that
# echoes every clause.
_P106_REAL = """\
## Problem

Graphban's built-in AI (grill grading and classification, digests, lesson extraction, memory adjudication, the in-app assistant) runs only through `build_chat` / `build_extractor` (`backend/app/providers/__init__.py`): stub, Ollama, Anthropic, or an OpenAI-compatible endpoint. A developer running Graphban on their laptop who already has Claude Code or the Grok CLI installed and signed in must still supply an API key or run Ollama, or every AI feature falls back to the stub.

Half the plumbing exists. `gban setup` / `gban doctor` already detect `claude`, `grok` and `codex` on PATH (`cli/src/gban/machine.py` `_harnesses`) and post them to the server as the machine report (`machines.harnesses`). Nothing reads that list to offer an AI provider. And the server runs inside a Docker container, so it cannot run a binary installed on the host.

## Goal

On a laptop install where a supported harness is installed and signed in, Graphban offers that harness as an AI provider with no API key and no Ollama, and the built-in AI features work through it.

## Scope and decisions

- **D1 — Laptop-local only.** The feature is for a Graphban server and a harness on the same machine. A shared machine (a team box such as ubuntu-srv) is assumed to have no local harness, so it never offers this provider. The harness's subscription is used only by the person whose laptop it is, which keeps this ordinary individual use of their own CLI.
- **D2 — A host-side bridge, not exec from the container.** `gban harness serve` runs on the host and exposes the harness to the server. The server never gets a host shell.
- **D3 — The bridge speaks the protocol the server already has.** It serves an OpenAI-compatible chat endpoint, so the server needs one new credential kind, not a new adapter protocol.
- **D4 — One-shot, no tools.** Each request runs the harness once in print mode (for example `claude -p --output-format json`) with tools disabled and no repo access. The harness answers text; it does not act.
- **D5 — Detected, then offered, never switched on silently.** A detected harness appears as an option in AI settings. A person chooses it. Detection alone changes no project's provider.
- **D6 — Supported harnesses in v1: Claude Code and the Grok CLI only.** Codex is out of v1: it stays detected and reported in the machine report, but is never offered as a provider (decided in the grill).
- **D7 — The in-app assistant is not offered the harness in v1.** A cold harness call takes seconds, which makes streaming chat feel broken, so the assistant role keeps whatever provider it has today and the harness is not a choice for it. The harness serves the non-streaming roles: grading, classification, digests, extraction and memory adjudication (decided in the grill).

## Detection

The machine report already carries `harnesses` (`cli/src/gban/machine.py` sends it; `backend/app/routers/machines.py` receives it). Extend it to say, per harness, whether it is installed, its version, and whether it can answer (a cheap probe through the bridge, not just `which`). The server shows a harness as available only when a reporting machine is the same host as the server and its bridge answers the probe. "Installed but not signed in" is reported as that, not as available.

Sign-in state is known only from a probe through a running bridge. When the bridge is down, the state shown (in AI settings and in the wizard) is "bridge not running", with the command that starts it, never a remembered "not signed in" from an earlier probe. The person's next action is always the one the current state names: start the bridge first, then sign in if the probe then says so.

The probe result is cached for about 60 seconds, for display only. A real request never waits on a probe; the request itself is the check. Grading and digests run in the background, so a slow or cold harness call adds no new waiting state to the UI.

## Bridge

`gban harness serve` lives in `cli/src/gban/harness.py`. It has three parts.

**Service and binding.** It installs as a background service the same way as the code map service (launchd / systemd). It binds to loopback and the Docker host gateway only, never a public interface: on Docker Desktop (macOS, Windows) `host.docker.internal` already reaches the host's loopback, so the bridge binds loopback only; on Linux it binds loopback plus the Docker bridge address, which is host-only. It never binds `0.0.0.0` or a LAN or Wi-Fi interface, and refuses to start if configured to. It listens on a fixed default port chosen not to clash with the ports `docker-compose.yml` publishes, overridable by config; if the port is already taken (a stale instance or another process), it exits with an error naming the port and the process holding it, and never moves to another port on its own. It re-resolves the Docker host gateway address each time it starts, and runs under a service that restarts it when it cannot bind, so a Docker restart or an interface change (common on Linux) recovers without a person.

**Token and doctor.** It requires a per-bridge token, minted at install and handed to the server as the credential's key; a request without it is refused before any harness runs. A port a person forwards to the internet by hand is still guarded by that token. `gban doctor` (`cli/src/gban/doctor.py`) checks the bridge through a token-authenticated health call on its port, not by process presence alone, so another process on the port reads as "port taken by something else", not as a running bridge; and it warns when the bridge is reachable from outside the machine.

**Request handling.** Each harness has its own small adapter behind one interface: build the argv, parse the output, classify the error. The system prompt goes through the harness's own system-prompt flag where it has one, else it is prepended to the prompt; binary discovery reuses gbfleet's existing adapters. The bridge runs one request at a time per harness, with a per-request timeout of 120 seconds by default (configurable); the server's call timeout for this provider sits above it, so the bridge's typed timeout error is the one a person sees. It returns a provider error (not an empty answer) on timeout, a non-zero exit, a sign-in prompt, or a usage limit. It is stateless: each request is a fresh one-shot harness run (D4); no session, conversation or context window is carried from one request to the next, and the server sends the full message list every time. It maps the OpenAI-compatible request (system + messages, JSON-mode hint) to the harness's print-mode prompt, and its JSON output back to a chat completion, including token usage when the harness reports it. Usage is for the metering display only (no billing, since it is a local subscription); when the harness does not report usage, the completion's `usage` is absent and the meter records the call as unreported, never zeros and never a character-count estimate.

## Server provider

A new credential kind `local_harness`: its `base_url` is the bridge via `host.docker.internal`, its model is the harness (Claude Code or the Grok CLI), and its key is the bridge token. `build_chat` and `build_extractor` in `backend/app/providers/__init__.py` construct it, and it resolves through the existing credential and `chat_roles` paths in `backend/app/services/platform.py`, so a person can point some roles (grading, digests, extraction) at the harness and leave others on another provider. The assistant role is never offered it (D7). Usage is metered as a local subscription, not API spend (`backend/app/providers/llm_meter.py`).

## Settings UI

The AI settings page lists detected harnesses with their state (available / not signed in / bridge not running) and an action to use one. When the bridge is not running, it names the command that starts it.

**Setup wizard (rebaseline, scope-change).** The new-project wizard's Model step (`web/src/features/onboarding/NewProjectWizard.tsx`, today Offline · stub / Local · Ollama / Cloud · Claude API key) gains one choice per detected harness, for example "Local · Claude Code" and "Local · Grok". It reads the same detection the settings page reads:
- an available harness is a selectable choice, and choosing it stores a `local_harness` credential through the same credential writer the Ollama and Claude choices use;
- an installed harness that is not signed in, or whose bridge is not running, is shown but not selectable, with the reason and the command that fixes it;
- when no harness is detected (any shared machine, per D1), the step shows no harness choice at all, and the existing three choices are unchanged;
- the wizard never preselects a harness (D5): the default choice stays what it is today.

## Failure modes

- The bridge stops, has not started yet, or the laptop sleeps: calls fail as unreachable and the role falls back the way any unreachable credential does. They never return a silent stub answer. The bridge never resolves `host.docker.internal` itself (the server container does), so starting the server before the bridge needs no retry logic in the bridge: calls are unreachable until it is up, and the next call after that succeeds.
- A usage limit is hit: reported as a usage limit, distinct from a broken bridge.
- **Error classification (decided in the grill).** Each supported harness has its own error classifier in the bridge, pinned by fixtures captured from that CLI's real output (exit code, stderr, JSON error fields). It reuses gbfleet's existing usage-limit detection (VendorLimit) rather than a second copy. The classes are: usage limit, not signed in, timeout, and harness error. Anything the classifier does not recognise is a generic harness error. It is never guessed to be a usage limit.
- **Not signed in is only what a fixture proves.** "Not signed in" is reported only when the output matches a captured sign-in fixture for that harness. A harness that hangs is a timeout. A generic 401/403 or network error the fixtures do not match is a harness error. The bridge never infers "not signed in" from a hang or an unrecognised error.
- **Output that is not a text answer (decided in the grill).** Harness output the bridge cannot map to a text completion (missing content, non-string content, a tool-call shape despite D4) is a harness error. The bridge never coerces it into something that looks like an answer. Output with a text answer is a success even when other fields are missing: `usage` is then absent (see Bridge), and `finish_reason` is set by the bridge, since every call is one-shot.
- **Busy bridge (decided in the grill).** The bridge holds a short queue per harness (about 4 requests). A request beyond that is refused with a 503 busy reply. The server treats busy as a retryable, temporary unavailability, the same as other providers' transient errors; it does not fall back to the stub on busy.
- **An exposed port (decided in the grill).** The bridge adds no separate rate limit. A request without the token is refused before any harness runs, and the per-harness queue already bounds authenticated load. `gban doctor` warns about external reachability.
- Latency: a cold harness call takes seconds. That is acceptable for grading, digests and extraction; the streaming assistant does not use the harness in v1 (D7).

## Out of scope

- A server on another machine using a laptop's harness (the box would depend on a laptop that sleeps).
- Sharing one person's harness across an org, or storing any harness credentials or session tokens. The bridge uses the harness's own sign-in; Graphban never reads or stores it.
- Embeddings: harnesses do not provide them. Embedding stays on its current provider.
- Using the harness for fleet builds (gbfleet already does that).

## Acceptance

- On a laptop with Claude Code signed in, after `gban setup` and `gban harness serve`, AI settings lists Claude Code as available, and choosing it makes a grill answer get graded with `graded: true` and no API key or Ollama configured.
- On a laptop with the Grok CLI signed in, AI settings lists the Grok CLI as available, and choosing it makes a grill answer get graded with `graded: true`.
- With the bridge stopped, grading reports the provider as unreachable rather than a stub verdict.
- A harness installed but not signed in shows as not signed in and cannot be chosen.
- A server whose reporting machines are not its own host offers no harness provider.
- The bridge refuses a request without its token and does not listen on a non-loopback, non-gateway interface.
- With another process holding the bridge's port, the bridge exits naming the port and that process, and `gban doctor` reports the port as taken by something else, not as a running bridge.
- A grading call through the bridge returns the harness's text as the completion, with usage when the harness reports it and no usage field when it does not.
- Captured usage-limit output from each harness is reported as a usage limit; output no fixture recognises (including a hang, a generic 401, or output with no text answer) is reported as a timeout or harness error, never as a usage limit or not signed in.
- With a harness's queue full, a further request gets a 503 busy reply, and the server retries it rather than returning a stub answer.
- On a laptop with Claude Code available, the setup wizard's Model step offers "Local · Claude Code"; finishing the wizard with it creates a project whose grill grading runs through the harness.
- With the bridge stopped, the wizard choice is visible, not selectable, and names `gban harness serve`.
- On a server with no detected harness, the wizard's Model step shows exactly the three choices it shows today, with the same default.
"""
_P106_REAL_TITLES = ["Scope and decisions", "Detection", "Bridge", "Server provider",
                     "Settings UI", "Failure modes"]
_P106_WIZARD = ("With the bridge stopped, the wizard choice is visible, not selectable, "
                "and names `gban harness serve`.")
_P106_GROK = ("On a laptop with the Grok CLI signed in, AI settings lists the Grok CLI as "
              "available, and choosing it makes a grill answer get graded with `graded: true`.")


def _p106_routes():
    bodies = prd_svc.section_bodies(_P106_REAL)
    combined, _level, _pieces, unassigned, unfiled = prd_svc.claim_subheading_clauses(
        _P106_REAL, _P106_REAL_TITLES, bodies)
    assert unassigned == [] and unfiled == []
    return {c: t for t, cs in combined.items() for c in cs}


def test_p106_a_title_named_only_in_the_precondition_does_not_claim_the_clause():
    owner = _p106_routes()
    assert owner[_P106_WIZARD] == "Settings UI"
    bodies = prd_svc.section_bodies(_P106_REAL)
    assert prd_svc._clause_section(_P106_WIZARD, "", _P106_REAL_TITLES, bodies) == "Settings UI"
    # Without prose to weigh, the named title is still the only evidence.
    assert prd_svc._clause_section(_P106_WIZARD, "", _P106_REAL_TITLES) == "Bridge"


def test_p106_a_clause_that_tests_the_bridge_still_routes_to_the_bridge():
    owner = _p106_routes()
    refuses = next(c for c in owner if c.startswith("The bridge refuses a request"))
    holding = next(c for c in owner if c.startswith("With another process holding"))
    through = next(c for c in owner if c.startswith("A grading call through the bridge"))
    assert owner[refuses] == owner[holding] == owner[through] == "Bridge"


def test_p106_a_decisions_list_does_not_win_a_clause_on_prose_overlap():
    owner = _p106_routes()
    claude = next(c for c in owner if c.startswith("On a laptop with Claude Code signed in"))
    assert owner[_P106_GROK] == owner[claude] == "Settings UI"
    assert "Scope and decisions" not in owner.values()
    bodies = prd_svc.section_bodies(_P106_REAL)
    assert prd_svc._is_decisions_list(bodies["Scope and decisions"])
    assert not prd_svc._is_decisions_list(bodies["Settings UI"])
    # A decisions list still owns a clause no built section covers.
    small = prd_svc.section_bodies(
        "## Scope and decisions\n- **D6 — Codex is out of v1.** It stays detected.\n\n"
        "## Settings UI\nThe AI settings page lists harnesses.\n")
    assert prd_svc._body_cover("Codex stays detected and is out of v1.",
                               ["Scope and decisions", "Settings UI"], small) == (
        "Scope and decisions")


def test_p106_settings_ui_splits_into_its_lead_and_the_setup_wizard(client, auth):
    ui = _settings_ui(client, auth, _P106_REAL)
    assert ui["split_refused"] == ""
    by = {s["heading"]: s["acceptance"] for s in ui["sub_items"]}
    assert set(by) == {"lead", "Setup wizard (rebaseline, scope-change)"}
    assert _P106_GROK in by["lead"]
    assert _P106_WIZARD in by["Setup wizard (rebaseline, scope-change)"]


# GRPH-2035: inside one section, piece placement weighed incidental words over the subject.
# The Setup wizard piece is longer and names "Claude Code" as an example choice, so the
# Claude Code twin of the Grok clause went to it while the Grok one went to the lead.
_P106_CLAUDE = ("On a laptop with Claude Code signed in, after `gban setup` and `gban harness "
                "serve`, AI settings lists Claude Code as available, and choosing it makes a "
                "grill answer get graded with `graded: true` and no API key or Ollama "
                "configured.")
_P106_WIZARD_PIECE = "Setup wizard (rebaseline, scope-change)"


def test_p106_twin_settings_clauses_land_on_the_lead_not_the_wizard(client, auth):
    ui = _settings_ui(client, auth, _P106_REAL)
    by = {s["heading"]: s["acceptance"] for s in ui["sub_items"]}
    assert _P106_CLAUDE in by["lead"] and _P106_GROK in by["lead"]
    wizard = by[_P106_WIZARD_PIECE]
    assert _P106_CLAUDE not in wizard and _P106_GROK not in wizard
    assert _P106_WIZARD in wizard
    assert any(c.startswith("On a laptop with Claude Code available, the setup wizard")
               for c in wizard)
    assert any(c.startswith("On a server with no detected harness") for c in wizard)


def test_place_level_clauses_prefers_the_piece_stating_the_subject():
    pieces = [
        ("lead", "The AI settings page lists detected harnesses and an action to use one."),
        ("Setup wizard", "The wizard's Model step gains one choice per detected harness, "
                         "for example Local Claude Code. An available harness signed in is "
                         "selectable, and choosing it stores a credential the settings "
                         "page reads."),
    ]
    claude = "With Claude Code signed in, AI settings lists Claude Code as available."
    grok = "With the Grok CLI signed in, AI settings lists the Grok CLI as available."
    wizard = "With no harness detected, the wizard's Model step offers no harness choice."
    placed = prd_svc.place_level_clauses([claude, grok, wizard], pieces)
    assert placed == {"lead": [claude, grok], "Setup wizard": [wizard]}
    # The subject decides only between pieces the text already places the clause in:
    # a clause no piece's prose covers stays unplaced.
    stray = "AI settings exports the monthly billing report as a CSV download."
    assert prd_svc.place_level_clauses([stray], pieces) == {"": [stray]}


# ── GRPH-2105: the section that states the behaviour owns its clause ────────────────────

_P109_LICENSE = "License acceptance"
_P109_REGISTRATION = "Registration"
_P109_BODIES = {
    _P109_LICENSE: (
        "- The sign-up form and the invite-accept form gain a required checkbox, \"I agree "
        "to the license terms\". The server refuses the request (422) when it isn't "
        "ticked.\n"
        "- `users` gains `license_version_accepted` and `license_accepted_at`.\n"
        "- After sign-in, an account whose accepted version isn't the current one is sent "
        "to an accept screen. Accepting records the version and time. Declining signs "
        "out.\n"),
    _P109_REGISTRATION: (
        "- On account creation (D2's covered paths), the box writes a registration row to a "
        "local outbox: name, email, created-at date, deployment identifier, the "
        "`product_updates` opt-in, and the license version accepted. A background sender "
        "posts each pending row to the intake over HTTPS and marks it sent on a 2xx.\n"
        "- The deployment identifier is the box's existing instance identity, minted once "
        "if absent. It is not derived from hostname or IP.\n"
        "- **Accounts that weren't registered at sign-up (owner decision).** Existing "
        "accounts and the `start.sh` / `graphban init` operator account are registered "
        "when they accept the license at their next interactive sign-in (D3). Demo seed "
        "accounts are sample data and are never registered.\n"
        "- **No opt-out for operators (owner decision).** Registration is always sent. "
        "There is no setting to disable it. An offline or air-gapped box keeps its rows "
        "pending (shown in Settings) rather than dropping them.\n"
        "- The sign-up form tells the person, under the checkboxes, that their name and "
        "email are sent to register this installation. The registration is never hidden.\n"),
}
_P109_ACCEPT_SCREEN = (
    "An existing account with no accepted version, or an older one, signs in and lands on "
    "the accept screen. Every other app route redirects there until it accepts, and "
    "declining signs out.")


def test_p109_the_accept_screen_clause_goes_to_the_section_that_states_it():
    """Registration shares more of the clause's words; License acceptance says it."""
    titles = [_P109_LICENSE, _P109_REGISTRATION]
    # The shape of the bug: Registration's whole-body word cover is the higher one.
    want = prd_svc._content_words(_P109_ACCEPT_SCREEN)
    cover = {t: len(want & set(prd_svc._content_tokens(f"{t}\n{_P109_BODIES[t]}",
                                                       prose_only=True)))
             for t in titles}
    assert cover[_P109_REGISTRATION] >= cover[_P109_LICENSE], cover
    assert prd_svc._clause_section(_P109_ACCEPT_SCREEN, "", titles, _P109_BODIES) \
        == _P109_LICENSE
    assert prd_svc.clause_sections(_P109_ACCEPT_SCREEN, "", titles, _P109_BODIES) \
        == [_P109_LICENSE]


def test_a_section_with_no_touchpoints_names_what_the_graph_did_not_place(client, auth,
                                                                         monkeypatch):
    _quiet_semantic(monkeypatch)
    body = (f"# P109\n\n## {_P109_LICENSE}\n{_P109_BODIES[_P109_LICENSE]}\n"
            "## Acceptance\n- sign-up without the license box ticked is refused with 422\n")
    prd = client.post("/api/prds", json={"title": "P109", "body": body}, headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    lic = {p["section"]: p for p in dry["proposals"]}[_P109_LICENSE]
    assert lic["touchpoints"] == []
    nouns = lic["unresolved_nouns"]
    assert nouns, lic
    assert "sign-up form" in nouns and "users" in nouns, nouns
    assert "sign-up form" in lic["blocker"]


def test_unresolved_nouns_is_empty_when_the_section_has_touchpoints(client, auth,
                                                                   monkeypatch):
    _quiet_semantic(monkeypatch)
    body = ("# X\n\n## Widgets\nChange `backend/app/services/widgets.py` so the users table "
            "keeps widgets.\n\n## Acceptance\n- widgets are kept\n")
    prd = client.post("/api/prds", json={"title": "X", "body": body}, headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    widgets = {p["section"]: p for p in dry["proposals"]}["Widgets"]
    assert widgets["touchpoints"] == ["backend/app/services/widgets.py"]
    assert widgets["unresolved_nouns"] == []


def test_unresolved_nouns_reads_names_and_noun_phrases():
    nouns = prd_svc.unresolved_nouns(
        "The sign-up form gains a box; the users table gains `license_accepted_at`. "
        "Existing accounts and the `start.sh` operator account are registered.")
    assert nouns[:1] == ["license_accepted_at"]
    assert "sign-up form" in nouns and "users table" in nouns
    assert "start.sh" not in nouns


_LICENSE_HEADING = "License acceptance"
_LICENSE_BODY = """\
A user accepts the licence before the first run. The server stores when they accepted, and the web settings page shows it.

Acceptance:
- Accepting the licence records the time on the user.
- The settings page shows the accepted time."""


def _license_section(client, auth, touchpoints: list[str]) -> dict:
    """The GRPH-P109 shape: two clauses, a small body, and the caller's paths."""
    from app.db import SessionLocal

    body = f"# Licence\n\n## {_LICENSE_HEADING}\n{_LICENSE_BODY}\n"
    prd = client.post("/api/prds", json={"title": "Licence", "body": body},
                      headers=auth).json()
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]),
                                touchpoints={_LICENSE_HEADING: touchpoints})
    finally:
        db.close()
    return next(p for p in out["proposals"] if p["section"] == _LICENSE_HEADING)


def _areas(proposal: dict) -> dict:
    return next(s for s in proposal["size"] if s["signal"] == "touchpoint_areas")


def test_docs_travel_with_the_code_and_are_not_a_third_area(client, auth):
    """backend + web + the docs CI requires for them is two areas, not oversized (GRPH-2111)."""
    section = _license_section(client, auth, [
        "backend/app/routers/users.py", "web/src/pages/Settings.tsx",
        "docs/api-reference.md", "docs/data-model.md",
    ])
    assert _areas(section)["value"] == 2
    assert section["oversized"] is False
    assert section["oversized_reason"] == ""
    assert "oversized section refused" not in (section["blocker"] or "")


def test_a_third_code_tree_is_still_oversized(client, auth):
    section = _license_section(client, auth, [
        "backend/app/routers/users.py", "web/src/pages/Settings.tsx",
        "fleet/gbfleet/cli.py",
    ])
    assert _areas(section)["value"] == 3
    assert _areas(section)["exceeded"] is True
    # No piece to split on, so it comes back refused and blocked for the area count.
    assert "touchpoint_areas 3 > 2" in section["split_refused"]
    assert "oversized section refused" in section["blocker"]


def test_a_docs_only_section_counts_one_area():
    assert prd_svc.size_areas(["docs/api-reference.md", "docs/data-model.md"]) == {"docs"}
    size = prd_svc.measure_size("small", ["one"], ["docs/api-reference.md", "docs/mcp.md"])
    assert next(s for s in size["size"] if s["signal"] == "touchpoint_areas")["value"] == 1
    assert size["oversized"] is False
    # A root markdown file is documentation too, and alone it is still one area.
    assert prd_svc.size_areas(["README.md", "docs/mcp.md"]) == {"docs"}
    assert prd_svc.size_areas(["README.md", "backend/app/x.py"]) == {"backend"}


# GRPH-2268. The real GRPH-P114 v1.1 body: `## Decisions` holds four `###` pieces, each
# with a `Files:` line and an inline `Acceptance:` list, and the PRD keeps a nine-clause
# `## Acceptance` that restates them. The split doubled every piece's acceptance, routed
# the three-sabotage clause whole to the setup-grant piece, and ignored every `Files:` line.
_P114 = (pathlib.Path(__file__).parent / "fixtures" / "prd_p114.md").read_text()
_P114_FLEET = "gban fleet names its key source and rewrites a drain key on reload"
_P114_GRANT = "gban setup grants Claude Code `gban fleet`"
_P114_ROTATION = "gban setup lists drains left on an old key and flags a differing env key"
_P114_SKILLS = "Skills and docs run drains through gban fleet"
_P114_SABOTAGE = (
    "Sabotage: drop the tracked-file check and the refusal test fails. Print the key in the "
    "source line and the no-secret test fails. Put back a bare `gbfleet until` in "
    "graphban-wave and the skills grep fails.")


def _p114_decisions(client, auth, monkeypatch):
    # What the box's code graph inferred for these pieces and no piece names.
    monkeypatch.setattr(prd_svc, "propose_touchpoints", lambda *_a, **_k: [
        {"path": "scripts", "evidence": "inferred"},
        {"path": "fleet/src/gbfleet/until.py", "evidence": "inferred"}])
    prd = client.post("/api/prds", json={"title": "P114", "body": _P114}, headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    return dry, {p["section"]: p for p in dry["proposals"]}["Decisions"]


def _inline(heading: str) -> list[str]:
    piece = dict(prd_svc.split_pieces(prd_svc.section_groups(
        prd_svc.section_bodies(_P114)["Decisions"]))[1])[heading]
    from app.services.fleet import parse_acceptance
    return parse_acceptance(piece)[0]


def test_p114_each_piece_carries_exactly_its_inline_clauses(client, auth, monkeypatch):
    dry, decisions = _p114_decisions(client, auth, monkeypatch)
    assert decisions["split_refused"] == ""
    by = {s["heading"]: s for s in decisions["sub_items"]}
    assert set(by) == {_P114_FLEET, _P114_GRANT, _P114_ROTATION, _P114_SKILLS}
    for heading, sub in by.items():
        assert sub["acceptance"] == _inline(heading), heading
        assert len(sub["acceptance"]) == 2
    assert _P114_SABOTAGE in decisions["acceptance"]
    assert dry["unassigned_clauses"] == []


def test_p114_the_three_sabotage_clause_is_not_routed_whole(client, auth, monkeypatch):
    _dry, decisions = _p114_decisions(client, auth, monkeypatch)
    by = {s["heading"]: s for s in decisions["sub_items"]}
    for sub in by.values():
        assert _P114_SABOTAGE not in sub["acceptance"]
        assert _P114_SABOTAGE not in sub["description"]
    # Each of its sabotages is on the piece that can reach it.
    assert any("drop the tracked-file check" in c for c in by[_P114_GRANT]["acceptance"])
    assert any("print the key in the source line" in c for c in by[_P114_FLEET]["acceptance"])
    assert any("bare `gbfleet until`" in c for c in by[_P114_SKILLS]["acceptance"])


def test_p114_a_pieces_files_line_is_its_touchpoints(client, auth, monkeypatch):
    _dry, decisions = _p114_decisions(client, auth, monkeypatch)
    by = {s["heading"]: s for s in decisions["sub_items"]}
    assert by[_P114_SKILLS]["touchpoints"] == [
        "cli/src/gban/skills/", ".claude/skills/", ".agents/skills/",
        "docs/fleet-adapters.md", "cli/tests/test_skills_no_sourcing.py"]
    assert by[_P114_GRANT]["touchpoints"] == [
        "cli/src/gban/setup.py", "cli/tests/test_setup_permissions.py"]
    assert by[_P114_FLEET]["touchpoints"] == [
        "cli/src/gban/cli.py", "cli/src/gban/doctor.py", "fleet/src/gbfleet/service.py",
        "cli/tests/test_fleet_command.py"]
    for sub in by.values():
        assert "scripts" not in sub["touchpoints"]
        assert "fleet/src/gbfleet/until.py" not in sub["touchpoints"]
        assert sub["touchpoints_inherited"] is False


def test_a_callers_piece_key_still_wins_over_the_files_line(client, auth, monkeypatch):
    monkeypatch.setattr(prd_svc, "propose_touchpoints", lambda *_a, **_k: [])
    from app.db import SessionLocal

    prd = client.post("/api/prds", json={"title": "P114", "body": _P114}, headers=auth).json()
    db = SessionLocal()
    try:
        dry = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), touchpoints={
            f"Decisions — {_P114_SKILLS}": ["docs/"]})
    finally:
        db.close()
    decisions = {p["section"]: p for p in dry["proposals"]}["Decisions"]
    by = {s["heading"]: s for s in decisions["sub_items"]}
    assert by[_P114_SKILLS]["touchpoints"] == ["docs/"]


def test_piece_files_reads_paths_and_drops_the_prose_after_them():
    text = ("Prose.\n\nFiles: cli/src/gban/cli.py (cmd_fleet), fleet/src/gbfleet/service.py "
            "only if the reload rewrite needs it, `.claude/skills/`, README.md.\n"
            "```\nFiles: not/this.py\n```\n**Files:** docs/x.md; the rest of it")
    assert prd_svc.piece_files(text) == [
        "cli/src/gban/cli.py", "fleet/src/gbfleet/service.py", ".claude/skills/",
        "README.md", "docs/x.md"]
    assert prd_svc.piece_files("No files line here.") == []


def test_a_partly_restated_clause_sends_its_new_sentence_to_its_piece_or_unassigns_it():
    pieces = [("Bell", "The bell rings when a job fails and shows a red badge."),
              ("Server", "The server stores each alert row with its job id.")]
    inline = [("Bell", "The bell rings when a job fails."),
              ("Server", "The server stores each alert row.")]
    whole, split, dupes, lost = prd_svc.route_level_by_inline([
        "The bell rings when a job fails. The server stores each alert row.",
        "The bell rings when a job fails. It shows a red badge on the bell.",
        "The server stores each alert row. Zebras quack loudly.",
        "Nothing here is restated anywhere at all.",
    ], pieces, inline)
    assert dupes == ["The bell rings when a job fails. The server stores each alert row."]
    assert split == {"Bell": ["It shows a red badge on the bell."],
                     "Server": ["Zebras quack loudly."]}
    assert whole == ["Nothing here is restated anywhere at all."]
    assert lost == []
    # A new first sentence that places on no piece has nothing to follow: unassigned.
    _w, _s, _d, lost = prd_svc.route_level_by_inline(
        ["Zebras quack loudly. The bell rings when a job fails."], pieces, inline)
    assert lost == ["Zebras quack loudly. The bell rings when a job fails."]


# GRPH-2305. P117's "Savings measure": three clauses, no piece, so decompose refused it and
# filed it blocked. The blocker asks for pieces; once the section has them, the blocked item
# is the refusal, not coverage, and a rerun splits the section and supersedes it.
_RESPLIT_BEFORE = """\
# Savings

## Savings measure
The savings figures are computed once and read two ways.

## Report
The report reads the figures the Savings measure computes.

## Acceptance
### Savings measure
- REST returns the hour figure
- REST returns the token figure
- The MCP read returns both figures
### Report
- The report shows the figures
"""

_RESPLIT_PIECES = """\
The savings figures are computed once and read two ways.

**REST figures.** REST returns the hour figure and REST returns the token figure.

**MCP read.** The MCP read returns both figures.
"""

_RESPLIT_TPS = {"Savings measure": ["backend/app/savings.py"],
                "Report": ["backend/app/report.py"]}


def _refused_then_reshaped(client, auth):
    """File the refused section, then give it pieces. Returns (db, prd id, blocked item)."""
    from app.db import SessionLocal
    from app.models import Item
    from sqlalchemy import select
    from tests.prd_approve import approve_id

    prd = client.post("/api/prds", json={"title": "Savings", "body": _RESPLIT_BEFORE},
                      headers=auth).json()
    approve_id(prd["id"])
    from unittest.mock import patch

    db = SessionLocal()
    # Filed, and rerun unchanged, as before GRPH-2459: the one-paragraph section is
    # refused rather than offered whole, so it is the refusal the pieces answer.
    no_whole = patch.object(prd_svc, "one_paragraph_whole", lambda body: False)
    with no_whole:
        first = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True,
                                  touchpoints=_RESPLIT_TPS)
    by = {p["section"]: p for p in first["proposals"]}
    assert "oversized section refused" in by["Savings measure"]["blocker"]
    rows = {r.prd_section: r for r in db.scalars(select(Item).where(Item.prd_id == prd["id"]))}
    blocked = rows["Savings measure"]
    assert blocked.status == "blocked"
    # Report depends on the refused item: that is the hold the fix has to move.
    from app.models import Link
    assert db.scalars(select(Link).where(
        Link.a == rows["Report"].id, Link.b == blocked.id, Link.type == "dependency")).first()
    # Unchanged, the section is still covered: a rerun files nothing a second time.
    with no_whole:
        again = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]),
                                  touchpoints=_RESPLIT_TPS)
    assert again["proposals"] == []
    # The section gains pieces (the rebaseline the blocker asked for).
    stored = prd_svc.get_prd(db, prd["id"])
    stored.body = _RESPLIT_BEFORE.replace(
        "The savings figures are computed once and read two ways.\n", _RESPLIT_PIECES, 1)
    db.commit()
    return db, prd["id"], blocked, rows["Report"]


def _assert_resplit(db, prd_id, blocked, report, out):
    from app.models import Item, Link
    from sqlalchemy import select

    filed = [db.get(Item, i) for i in out["created"]]
    pieces = [r for r in filed if r.prd_section == "Savings measure"]
    titles = {r.title for r in pieces}
    assert "Implement: Savings measure — REST figures" in titles
    assert "Implement: Savings measure — MCP read" in titles
    db.refresh(blocked)
    assert blocked.status == "done"
    assert blocked.resolution["kind"] == "superseded"
    for piece in pieces:
        assert piece.key in blocked.resolution["reason"]
    [entry] = out["superseded"]
    assert entry["superseded"] == blocked.key and entry["resolved"] is True
    assert sorted(entry["pieces"]) == sorted(r.key for r in pieces)
    # The dependency moved: Report now waits on every piece, and not on the closed item.
    for piece in pieces:
        assert db.scalars(select(Link).where(
            Link.a == report.id, Link.b == piece.id, Link.type == "dependency")).first()
    assert db.scalars(select(Link).where(
        (Link.a == blocked.id) | (Link.b == blocked.id))).first() is None
    # Nothing left to offer: the pieces cover the section now.
    rerun = prd_svc.decompose(db, prd_svc.get_prd(db, prd_id), touchpoints=_RESPLIT_TPS)
    assert rerun["proposals"] == []


def test_a_refused_section_that_gains_pieces_is_split_and_supersedes_its_item(client, auth):
    """GRPH-2305. Counting the refused-blocked item as coverage again fails here: the dry
    run proposes nothing and create files nothing."""
    db, prd_id, blocked, report = _refused_then_reshaped(client, auth)
    try:
        dry = prd_svc.decompose(db, prd_svc.get_prd(db, prd_id), touchpoints=_RESPLIT_TPS)
        [savings] = dry["proposals"]
        assert savings["section"] == "Savings measure"
        assert savings["supersedes"] == [blocked.key]
        assert {s["heading"] for s in savings["sub_items"]} >= {"REST figures", "MCP read"}
        assert dry["superseded"] == []
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd_id), create=True,
                                touchpoints=_RESPLIT_TPS)
        _assert_resplit(db, prd_id, blocked, report, out)
    finally:
        db.close()


def test_a_refused_link_move_keeps_the_tasks_the_call_filed(client, auth):
    """GRPH-3139. A link the re-split cannot move is refused; the call's tasks stay filed.

    Report depends on the refused item, and the caller makes the section depend on Report,
    so moving Report's link onto the pieces would be a cycle. `_supersede_refused` rolled
    the session back on that refusal. Create is one transaction, so the rollback dropped
    every task the call had filed, and the reply still named them as created. The rows
    are read from a second session: the first one's identity map would answer for rows
    that were never committed.
    """
    from app.db import SessionLocal
    from app.models import Item, Link
    from sqlalchemy import select

    db, prd_id, blocked, report = _refused_then_reshaped(client, auth)
    try:
        out = prd_svc.decompose(
            db, prd_svc.get_prd(db, prd_id), create=True, touchpoints=_RESPLIT_TPS,
            add_links=[{"section": "Savings measure", "depends_on": "Report"}])
        blocked_id, report_id = blocked.id, report.id
    finally:
        db.close()
    assert len(out["created"]) == 2
    other = SessionLocal()
    try:
        pieces = [other.get(Item, i) for i in out["created"]]
        assert all(p is not None for p in pieces), out["created"]
        assert {p.prd_section for p in pieces} == {"Savings measure"}
        old = other.get(Item, blocked_id)
        assert old.status == "done" and old.resolution["kind"] == "superseded"
        [entry] = out["superseded"]
        assert entry["resolved"] is True and entry["refused"] == ""
        assert sorted(entry["pieces"]) == sorted(p.key for p in pieces)
        # Both moves were cycles: refused and named, and nothing was written for them.
        assert entry["links_moved"] == []
        assert {(r["a"], r["b"]) for r in entry["links_refused"]} == {
            (report_id, p.id) for p in pieces}
        for piece in pieces:
            assert other.scalars(select(Link).where(
                Link.a == report_id, Link.b == piece.id)).first() is None
            # The link the caller asked for is written.
            assert other.scalars(select(Link).where(
                Link.a == piece.id, Link.b == report_id,
                Link.type == "dependency")).first() is not None
        # Every link the reply names exists.
        keys = {r.key: r.id for r in other.scalars(select(Item).where(Item.prd_id == prd_id))}
        for row in out["links"]:
            assert other.scalars(select(Link).where(
                Link.a == keys[row["a"]], Link.b == keys[row["b"]],
                Link.type == "dependency")).first() is not None, row
    finally:
        other.close()


def test_a_superseded_item_is_enriched_after_the_create_commits(client, auth, monkeypatch):
    """GRPH-3139. Closing the refused item schedules its enrichment (the judge and the
    lesson extractor), which runs on a session of its own. Run inline, inside the create's
    one transaction, that session read the item as still blocked, and on Postgres its
    first write waited on the project row the create had locked while the create waited
    for it: CI's Postgres shards timed out with no failing test. It runs after the commit.

    The fake reads through a second session, as the real one does, and writes nothing, so
    this fails on both engines without hanging. Sabotage: drop `defer=defer` from
    `_supersede_refused`'s `resolve_item` call and it sees a blocked item and no pieces.
    """
    from app.db import SessionLocal
    from app.models import Item
    from app.services import items as items_svc
    from sqlalchemy import select

    db, prd_id, blocked, _report = _refused_then_reshaped(client, auth)
    seen: list[tuple] = []

    def enrich(item_id):
        own = SessionLocal()
        try:
            row = own.get(Item, item_id)
            pieces = [r for r in own.scalars(select(Item).where(Item.prd_id == prd_id))
                      if r.prd_section == "Savings measure" and r.id != item_id]
            seen.append((item_id, row.status, len(pieces)))
        finally:
            own.close()

    monkeypatch.setattr(items_svc, "enrich_completed_item", enrich)
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd_id), create=True,
                                touchpoints=_RESPLIT_TPS)
        assert len(out["created"]) == 2
        assert seen == [(blocked.id, "done", 2)]
        assert "create.after_commit" in out["timings"]["phases"]
    finally:
        db.close()


def test_a_failed_job_after_the_commit_does_not_unfile_the_tasks(client, auth, monkeypatch):
    """The tasks are committed before the deferred jobs run; one that raises is logged."""
    from app.db import SessionLocal
    from app.models import Item
    from app.services import items as items_svc

    db, prd_id, blocked, _report = _refused_then_reshaped(client, auth)

    def enrich(item_id):
        raise RuntimeError("the judge is down")

    monkeypatch.setattr(items_svc, "enrich_completed_item", enrich)
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd_id), create=True,
                                touchpoints=_RESPLIT_TPS)
        blocked_id = blocked.id
    finally:
        db.close()
    other = SessionLocal()
    try:
        assert len(out["created"]) == 2
        assert all(other.get(Item, i) is not None for i in out["created"])
        assert other.get(Item, blocked_id).status == "done"
    finally:
        other.close()


def test_splits_on_a_reshaped_refused_section_files_the_named_pieces(client, auth):
    db, prd_id, blocked, report = _refused_then_reshaped(client, auth)
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd_id), create=True,
                                touchpoints=_RESPLIT_TPS,
                                splits={"Savings measure": ["REST figures", "MCP read"]})
        _assert_resplit(db, prd_id, blocked, report, out)
    finally:
        db.close()


def test_a_section_with_other_work_is_not_reoffered_for_a_refused_item(client, auth):
    """Any standing item that is not a refusal keeps the section covered."""
    from app.services import items as items_svc

    db, prd_id, blocked, _report = _refused_then_reshaped(client, auth)
    try:
        prd = prd_svc.get_prd(db, prd_id)
        items_svc.create_item(db, title="by hand", description="x", project_id=prd.project_id,
                              status="backlog", prd_id=prd.id, prd_section="Savings measure")
        dry = prd_svc.decompose(db, prd, touchpoints=_RESPLIT_TPS)
        assert dry["proposals"] == []
        db.refresh(blocked)
        assert blocked.status == "blocked"
    finally:
        db.close()


# GRPH-2380. GRPH-P121 writes each section as bold pieces followed by one `Touches:` line
# for the whole section. The line landed in the last piece's text alone, so Gate rows,
# Observe mode and Attention rows were filed without `work_summary.py`, and the child
# building one stopped for an undeclared file.
_TOUCHES_SECTION = (
    "# Spec\n\n## Summary v2\n"
    "**Gate rows.** Counted per rule. Tested in `backend/tests/test_work_summary.py`.\n\n"
    "**Line rows.** Counted per week. Tested in `backend/tests/test_work_summary.py`.\n\n"
    "**v2 push.** Sent on the route. Tested in `backend/tests/test_box_push.py`.\n\n"
    "Touches: `backend/app/services/work_summary.py`, `backend/app/services/box_push.py`, "
    "`backend/alembic/versions/*`, `backend/tests/test_work_summary.py`, "
    "`backend/tests/test_box_push.py`.\n\n"
    "## Acceptance\n"
    "### Gate rows\n- gate rows count a refusal once\n"
    "### Line rows\n- line rows count fixes created\n"
    "### v2 push\n- v2 push sends the v2 rows\n"
)
_TOUCHES = [
    "backend/app/services/work_summary.py", "backend/app/services/box_push.py",
    "backend/alembic/versions/*", "backend/tests/test_work_summary.py",
    "backend/tests/test_box_push.py",
]


def test_section_touches_reads_every_path_on_the_line():
    text = ("Prose naming `x.py`.\n\n**Touches:** `a/b.py`, c/d/, `e/*`; f.md (docs).\n"
            "```\nTouches: not/this.py\n```\n")
    assert prd_svc.section_touches(text) == ["a/b.py", "c/d/", "e/*", "f.md"]
    assert prd_svc.section_touches("No such line.") == []


def test_every_split_piece_carries_the_whole_touches_line(client, auth):
    prd = client.post("/api/prds", json={"title": "Touches", "body": _TOUCHES_SECTION},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    wide = {p["section"]: p for p in dry["proposals"]}["Summary v2"]
    assert [s["heading"] for s in wide["sub_items"]] == ["Gate rows", "Line rows", "v2 push"]
    for sub in wide["sub_items"]:
        missing = [t for t in _TOUCHES if t not in sub["touchpoints"]]
        assert not missing, f"{sub['heading']} dropped {missing}"

    # Filed, every item still carries the line (and may carry more).
    from app.db import SessionLocal
    from app.models import Item

    db = SessionLocal()
    try:
        prd_row = prd_svc.get_prd(db, prd["id"])
        prd_row.status = "approved"
        db.commit()
        out = prd_svc.decompose(db, prd_row, create=True)
        made = db.query(Item).filter(Item.id.in_(out["created"])).all()
        assert len(made) == 3
        for item in made:
            missing = [t for t in _TOUCHES if t not in (item.touchpoints or [])]
            assert not missing, f"{item.title} dropped {missing}"
    finally:
        db.close()


# GRPH-2420. GRPH-P123's "Trial path in the docs": one paragraph and its `Touches:` line,
# three areas, and the one `## Acceptance` clause routed to it. GRPH-2402's offer-whole
# rule (GRPH-2404) covered several paragraphs holding one clause; this one paragraph was
# still refused, and its frozen body could not answer the refusal.
_TRIAL_HEADING = "Trial path in the docs"
_TRIAL_TOUCHES = ["docs/trial.md", "fleet/src/gbfleet/cli.py",
                  "backend/app/routers/projects.py", "web/src/pages/Trial.tsx"]
_TRIAL_BODY = (
    "# Trial\n\n"
    f"## {_TRIAL_HEADING}\n\n"
    "The docs walk a new operator from install to a first drained item, and the commands "
    "they name are the ones the CLI and the server answer to.\n\n"
    f"Touches: {', '.join(_TRIAL_TOUCHES)}\n\n"
    "## Acceptance\n\n"
    f"### {_TRIAL_HEADING}\n"
    "- Docs: a new operator reaches a first drained item following the trial page alone\n"
)
_NO_PIECE = "no sub-heading, bold piece or second paragraph to split on"


def _trial_prd(client, auth, monkeypatch):
    from tests.prd_approve import approve_id

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Trial", "body": _TRIAL_BODY},
                      headers=auth).json()
    approve_id(prd["id"])
    return prd["id"]


def _trial_decompose(prd_id, **kw):
    from app.db import SessionLocal

    kw.setdefault("touchpoints", {_TRIAL_HEADING: list(_TRIAL_TOUCHES)})
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd_id), **kw)
    finally:
        db.close()
    return out, next(p for p in out["proposals"] if p["section"] == _TRIAL_HEADING)


def _trial_rows(prd_id):
    from app.db import SessionLocal
    from app.models import Item

    db = SessionLocal()
    try:
        return [SimpleNamespace(key=r.key, status=r.status, blocker=r.blocker or "",
                                touchpoints=list(r.touchpoints or []), title=r.title)
                for r in db.query(Item).filter(Item.prd_id == prd_id,
                                               Item.prd_section == _TRIAL_HEADING)]
    finally:
        db.close()


def test_an_oversized_one_paragraph_one_clause_section_is_offered_whole(
        client, auth, monkeypatch):
    """Over the area limit, one paragraph, one clause: one unblocked item, not a refusal."""
    prd_id = _trial_prd(client, auth, monkeypatch)
    _out, p = _trial_decompose(prd_id)
    areas = next(s for s in p["size"] if s["signal"] == "touchpoint_areas")
    assert areas["exceeded"] is True, areas
    assert p["acceptance"] == [
        "Docs: a new operator reaches a first drained item following the trial page alone"]
    assert _NO_PIECE not in p["split_refused"]
    assert "offered whole" in p["split_refused"], p["split_refused"]
    assert p["blocked"] is False, p["blocker"]
    assert "oversized section refused" not in (p["blocker"] or "")
    assert p["sub_items"] == []

    out, _p = _trial_decompose(prd_id, create=True)
    [row] = _trial_rows(prd_id)
    assert row.status != "blocked" and not row.blocker, (row.status, row.blocker)
    assert row.title == f"Implement: {_TRIAL_HEADING}"
    missing = [t for t in _TRIAL_TOUCHES if t not in row.touchpoints]
    assert not missing, missing


def test_a_refused_one_paragraph_one_clause_section_is_superseded_on_rerun(
        client, auth, monkeypatch):
    """GRPH-2419's exit: the item filed blocked before the rule is superseded, unblocked."""
    prd_id = _trial_prd(client, auth, monkeypatch)
    real_measure = prd_svc.measure_size

    def _as_before(body, clauses, touchpoints):
        # Filed as it was before GRPH-2420: the same areas signal, and a second signal
        # exceeded so the offer-whole rule does not fire and the refusal is what lands.
        size = real_measure(body, clauses, touchpoints)
        for s in size["size"]:
            if s["signal"] == "body_chars":
                s["exceeded"] = True
        return size

    with monkeypatch.context() as m:
        m.setattr(prd_svc, "measure_size", _as_before)
        _trial_decompose(prd_id, create=True)
    [refused] = _trial_rows(prd_id)
    assert refused.status == "blocked"
    assert f"touchpoint_areas 3 > 2; {_NO_PIECE}" in refused.blocker, refused.blocker

    out, p = _trial_decompose(prd_id, create=True)
    assert p["supersedes"] == [refused.key]
    assert [e["superseded"] for e in out["superseded"]] == [refused.key]
    rows = _trial_rows(prd_id)
    assert not [r for r in rows if r.status == "blocked" and _NO_PIECE in r.blocker]
    [whole] = [r for r in rows if r.key != refused.key]
    assert whole.status != "blocked" and not whole.blocker, (whole.status, whole.blocker)
    assert not [t for t in _TRIAL_TOUCHES if t not in whole.touchpoints]


def test_a_one_paragraph_wall_of_text_with_one_clause_is_still_refused(
        client, auth, monkeypatch):
    """The rule is the area count's: a body over the size limit stays refused (GRPH-1900)."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    body = _TRIAL_BODY.replace("they name are", "they name are " + "x" * 3001 + " and")
    prd = client.post("/api/prds", json={"title": "Wall", "body": body},
                      headers=auth).json()
    _out, p = _trial_decompose(prd["id"])
    assert p["split_refused"].endswith(_NO_PIECE), p["split_refused"]
    assert p["blocked"] is True


# ── GRPH-2513: P127's sections name a program alone, a run-time file, a field, a function ──

#: The files P127's two sections are about, as the live graph describes them on 2026.12.44
#: (summaries trimmed): `config.py`'s entry names `supervisor.json`; the model field and the
#: function are symbol nodes, and the migrations directory holds revisions.
_P127_NODES = [
    _ns("cli/src/gban/cli.py", name="gban.cli",
        summary="gban verbs. cmd_fleet and cmd_doctor both resolve the supervisor key."),
    _ns("cli/src/gban/setup.py", name="gban setup",
        summary="verify reuses a configured key only when the verdict is PASS."),
    _ns("cli/src/gban/setup.py::resolve_project", kind="symbol", name="resolve_project"),
    _ns("cli/src/gban/config.py", name="gban.config",
        summary="gban's on-disk facts: gban.json (url/project), session.json (refresh token "
                "only), and supervisor.json (project-scoped gb_sk_ keys minted by setup)."),
    _ns("cli/src/gban/adopt.py", name="gban.adopt", summary="gban adopt plans and applies."),
    _ns("cli/tests/test_setup.py", summary="gban setup writes supervisor.json."),
    _ns("fleet/src/gbfleet/mcp.py", name="gbfleet.mcp",
        summary="The gbfleet MCP server the harness config launches."),
    _ns("fleet/src/gbfleet/supervisor.py", name="gbfleet.supervisor", summary="Supervises."),
    _ns("fleet/src/gbfleet/until.py", name="gbfleet.until", summary="Drains a PRD."),
    _ns("backend/app/models/__init__.py", name="app.models", summary="SQLAlchemy models."),
    _ns("backend/app/models/__init__.py::Project.repo_url", kind="symbol",
        name="Project.repo_url"),
    _ns("backend/app/services/projects.py", summary="Project service."),
    _ns("backend/alembic/versions/0001_init.py", summary="Initial schema."),
    _ns("backend/alembic/versions/0002_projects.py", summary="Projects."),
]


def _paths(out):
    return [(path, create) for _o, path, _e, create in out]


def test_a_program_named_alone_beside_its_command_places_that_commands_module():
    """GRPH-2513: "The `gbfleet` entry drops …" and "the `gbfleet mcp` entry" are one entry.

    Read alone each is a passing mention (GRPH-2105), so nothing placed
    `fleet/src/gbfleet/mcp.py`. The controls: the command's phrase without the bare program
    still places nothing, and a bare program with a different noun ties to no command.
    """
    text = ("Directory-resolved agent config\n"
            "The `gbfleet` entry drops `--repo` and `--project`. The owner fold names "
            "the `gbfleet mcp` entry.")
    out = prd_svc._resolve_named_things(_P127_NODES, text)
    assert ("fleet/src/gbfleet/mcp.py", False) in _paths(out), out
    evidence = {path: why for _o, path, why, _c in out}["fleet/src/gbfleet/mcp.py"]
    assert "`gbfleet mcp`" in evidence and "`gbfleet` entry" in evidence, evidence

    alone = "Heading\nThe owner fold names the `gbfleet mcp` entry."
    assert "fleet/src/gbfleet/mcp.py" not in [p for p, _c in _paths(
        prd_svc._resolve_named_things(_P127_NODES, alone))]
    other = ("Heading\nThe `gbfleet` binary is installed. The owner fold names the "
             "`gbfleet mcp` entry.")
    assert "fleet/src/gbfleet/mcp.py" not in [p for p, _c in _paths(
        prd_svc._resolve_named_things(_P127_NODES, other))]
    # Named only through its program, a command with no module is not a create.
    nothing = ("Heading\nThe `gbfleet` entry drops `--repo`. The fold names the "
               "`gbfleet nope` entry.")
    assert [p for p, c in _paths(prd_svc._resolve_named_things(_P127_NODES, nothing))
            if c] == []


def test_a_run_time_file_name_places_the_one_source_file_that_holds_it():
    """GRPH-2513: `supervisor.json` has no node; `config.py`'s entry names it and a test's
    does too. The source file is the owner — not `supervisor.py` through the dot, and not
    the test. Two source files naming it leave it unplaced."""
    out = prd_svc._resolve_named_things(_P127_NODES, "Heading\nIt reads `supervisor.json`.")
    assert _paths(out) == [("cli/src/gban/config.py", False)], out
    assert "`supervisor.json`" in out[0][2]

    two = [*_P127_NODES, _ns("cli/src/gban/doctor.py", summary="Checks supervisor.json.")]
    assert prd_svc._resolve_named_things(two, "Heading\nIt reads `supervisor.json`.") == []

    # An edge to the file says the same as an entry that names it.
    edged = [n for n in _P127_NODES if n.path != "cli/src/gban/config.py"]
    out = prd_svc._resolve_named_things(
        edged, "Heading\n`fleet.toml` moves.",
        edges=[_es("fleet/src/gbfleet/until.py", "fleet.toml", "references")])
    assert _paths(out) == [("fleet/src/gbfleet/until.py", False)], out


def test_a_model_field_places_its_model_and_a_reshape_adds_a_migration():
    """GRPH-2513: `repo_url` is a field of `Project` in `backend/app/models/`. A section
    that says the field carries a list also needs a migration under alembic/versions."""
    out = prd_svc._resolve_named_things(
        _P127_NODES, "Heading\nSetup matches the remote against `repo_url`.")
    assert _paths(out) == [("backend/app/models/__init__.py", False)], out

    out = prd_svc._resolve_named_things(
        _P127_NODES, "Heading\nA project carries a list of repositories, not one `repo_url`.")
    assert _paths(out) == [("backend/app/models/__init__.py", False),
                           ("backend/alembic/versions/", True)], out
    assert "migration" in out[1][2]

    # Without a symbol node, a model file whose entry names the field is its home.
    bare = [n for n in _P127_NODES if "::" not in n.path] + [
        _ns("backend/app/models/core.py", summary="Project: name, repo_url, archived.")]
    out = prd_svc._resolve_named_things(
        bare, "Heading\nA project carries a list of repositories, not one `repo_url`.")
    assert _paths(out) == [("backend/app/models/core.py", False),
                           ("backend/alembic/versions/", True)], out


def test_a_named_function_places_the_file_that_defines_it():
    """GRPH-2513: `resolve_project` is defined in `setup.py`, as a symbol node or as an
    entry that says it defines it."""
    out = prd_svc._resolve_named_things(_P127_NODES, "Heading\n`resolve_project` picks it.")
    assert _paths(out) == [("cli/src/gban/setup.py", False)], out

    bare = [n for n in _P127_NODES if "::" not in n.path] + [
        _ns("cli/src/gban/adopt.py", summary="Calls resolve_project for each checkout."),
        _ns("cli/src/gban/project.py", summary="Defines `resolve_project`, the directory "
                                               "match.")]
    out = prd_svc._resolve_named_things(bare, "Heading\n`resolve_project` picks it.")
    assert ("cli/src/gban/project.py", False) in _paths(out), out
    assert "cli/src/gban/adopt.py" not in [p for p, _c in _paths(out)]


_P127_SHAPE = """\
# Several repositories, one directory-resolved config

## Problem
Agent config names one repository.

## Directory-resolved agent config
The harness config stops naming a repository. The `gbfleet` entry drops `--repo` and
`--project`; the project comes from the directory. `gban setup` writes it, and the key
stays in `supervisor.json`. Owner accepted: only the harness entry changes, and the owner
fold names the `gbfleet mcp` entry.

## Several repositories per project
A project carries a list of repositories instead of one `repo_url`. `resolve_project`
matches a checkout against every one of them.

## Acceptance
- the `gbfleet` entry has no `--repo`
- a project lists several repositories
"""


def test_p127_dry_run_proposes_the_paths_its_sections_name(client, auth, monkeypatch):
    """GRPH-2513 end to end: the dry run on P127's two sections proposes the gbfleet MCP
    module, the config that holds `supervisor.json`, the model, a migration and the file
    that defines `resolve_project`."""
    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P127 shape", "body": _P127_SHAPE},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), [dict(vars(n)) for n in _P127_NODES])
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p["touchpoints"] for p in dry["proposals"]}
    config = by["Directory-resolved agent config"]
    assert "fleet/src/gbfleet/mcp.py" in config, config
    assert "cli/src/gban/config.py" in config, config
    repos = by["Several repositories per project"]
    for path in ("backend/app/models/__init__.py", "backend/alembic/versions/"):
        assert path in repos, repos
    # The section names `resolve_project`, which the graph places in setup.py, so
    # the proposal is that symbol rather than the whole file (GRPH-2609).
    assert "cli/src/gban/setup.py::resolve_project" in repos, repos


# ── GRPH-2514: the same sections on a file-only graph, shaped like the live box's ──

#: Every node a file, every summary prose (the docstring `gban codemap` derives), as box
#: 2026.12.45 holds them. No member node: the only text naming `repo_url`'s table is the
#: migration's entry, and nothing names `resolve_project`.
_BOX_NODES = [
    _ns("cli/src/gban/setup.py", summary="Enable delegation on a project (GRPH-792, GRPH-825)."),
    _ns("cli/src/gban/config.py",
        summary="gban's on-disk facts: gban.json, session.json and supervisor.json."),
    _ns("cli/src/gban/adopt.py", summary="gban adopt plans and applies."),
    _ns("cli/tests/test_setup.py", summary="gban setup writes supervisor.json."),
    _ns("backend/app/models/__init__.py", summary="SQLAlchemy models for Graphban."),
    _ns("backend/app/models/drain.py",
        summary="The drain record (GRPH-2394, PRD GRPH-P122 \"Drain record\")."),
    _ns("backend/app/services/projects.py", summary="Project service."),
    _ns("backend/alembic/versions/0187_items_reach.py", summary="items.reach."),
    _ns("backend/alembic/versions/0188_project_repo_url.py",
        summary="`projects.repo_url` — the repository a project belongs to (GRPH-1365)."),
]

#: What `gban codemap` sends for `cli/src/gban/setup.py`, whose source holds
#: `def resolve_project(client, here: Path, asked: str = "", stored: str = "") -> ...`
#: (cli/tests/test_codemap.py pins that shape): an `owns` edge, never a node.
_BOX_EDGES = [_es("cli/src/gban/setup.py", "cli/src/gban/setup.py::resolve_project", "owns"),
              _es("cli/src/gban/adopt.py", "cli/src/gban/setup.py", "imports")]

#: P127's "Several repositories per project", as baselined.
_P127_REPOS = (
    "A project carries a list of repositories (normalized remote URLs). `repo_url` stays as "
    "the first entry for older clients. `resolve_project` matches a checkout whose remote is "
    "any listed repository. `gban adopt` in a repository that matches no project offers, "
    "besides \"create project <dir>\", \"add to project <id>\" for projects the person can "
    "write; `--project <id>` picks it non-interactively. The project settings page lists, "
    "adds and removes repositories.\n\n"
    "Items record which repository they build in. A drain pins one repository as today; a "
    "project with several repositories runs one drain per repository, and a drain claims "
    "only items for its repository. An item with no repository builds in the project's "
    "first repository.\n\n"
    "A second repository added to a project uses that project's existing key: keys stay one "
    "per project, so adding repository B to project X stores nothing new in "
    "`supervisor.json` and is idempotent.")


def test_a_file_only_graph_places_a_field_through_the_migration_that_names_its_table():
    """GRPH-2514: no member node, no model entry naming `repo_url`. The migration's entry
    says `projects.repo_url`; the models package holds `projects`. A reshape adds a
    migration create. The drain model, a sibling that never names the table, is not it."""
    out = prd_svc._resolve_named_things(
        _BOX_NODES, "Heading\nA project carries a list of repositories. `repo_url` stays.")
    assert _paths(out) == [("backend/app/models/__init__.py", False),
                           ("backend/alembic/versions/", True)], out
    assert "projects.repo_url" in out[0][2] and "0188_project_repo_url.py" in out[0][2]

    # No reshape: the model only.
    out = prd_svc._resolve_named_things(_BOX_NODES, "Heading\nSetup reads `repo_url`.")
    assert _paths(out) == [("backend/app/models/__init__.py", False)], out

    # A sibling model file whose entry names the table is the one.
    named = [*_BOX_NODES, _ns("backend/app/models/project.py", summary="The projects table.")]
    out = prd_svc._resolve_named_things(named, "Heading\nSetup reads `repo_url`.")
    assert _paths(out) == [("backend/app/models/project.py", False)], out


def test_a_file_only_graph_places_a_named_function_through_the_producers_symbol_edges():
    """GRPH-2514: `resolve_project` has no node and no entry names it; the code map's
    `owns` edge `setup.py -> setup.py::resolve_project` is the file's symbol list."""
    out = prd_svc._resolve_named_things(
        _BOX_NODES, "Heading\n`resolve_project` matches a checkout.", edges=_BOX_EDGES)
    assert _paths(out) == [("cli/src/gban/setup.py", False)], out

    # A field recorded the same way, `Class.field`, places its model.
    edges = [_es("backend/app/models/__init__.py",
                 "backend/app/models/__init__.py::Project.repo_url", "owns")]
    out = prd_svc._resolve_named_things(_BOX_NODES, "Heading\nSetup reads `repo_url`.",
                                        edges=edges)
    assert _paths(out) == [("backend/app/models/__init__.py", False)], out


#: A graph whose symbol list holds English words: `status` is a public function of two
#: files (twelve in this repository), `heartbeat` of one.
_WORD_NODES = [
    _ns("backend/app/routers/linear.py", summary="Linear webhook routes."),
    _ns("backend/app/services/push.py", summary="Push notifications."),
    _ns("backend/app/services/items.py", summary="Item service."),
    _ns("backend/tests/test_items.py", summary="Item tests."),
]
_WORD_EDGES = [
    _es("backend/app/routers/linear.py", "backend/app/routers/linear.py::status", "owns"),
    _es("backend/app/services/push.py", "backend/app/services/push.py::status", "owns"),
    _es("backend/app/services/items.py", "backend/app/services/items.py::heartbeat", "owns"),
    _es("backend/app/services/items.py", "backend/app/services/items.py::claim_next", "owns"),
    _es("backend/tests/test_items.py", "backend/tests/test_items.py::heartbeat", "owns"),
]


def test_a_plain_word_in_the_symbol_list_is_still_english_before_it_is_a_name():
    """GRPH-2514 rework: the producer lists every public name, and a plain word that
    happens to be one (`status`, `heartbeat`) is English first (GRPH-2028). Several
    definers place nothing; one definer places nothing unless the section names its home."""
    # Both edge orders: which of two definers the graph lists first must not matter, or
    # "in the services" places `push.py` only when its edge happens to come first.
    for edges in (_WORD_EDGES, list(reversed(_WORD_EDGES))):
        for text in ("Heading\nAn item whose `status` is review.",
                     "Heading\nThe agent's `heartbeat`.",
                     # Two files define `status`: naming one's home does not say which,
                     "Heading\nThe push `status` in the services.",
                     "Heading\nThe webhook `status` in the routers.",
                     # and naming both homes says it no better.
                     "Heading\nThe `status` of the services and the routers."):
            assert prd_svc._resolve_named_things(_WORD_NODES, text, edges=edges) == [], \
                (text, edges[0].dst)
            unplaced: list[str] = []
            prd_svc._resolve_named_things(_WORD_NODES, text, edges=edges, unplaced=unplaced)
            assert unplaced == [], unplaced

    # One source definer (the test file's helper is not one) and the section names its home.
    out = prd_svc._resolve_named_things(
        _WORD_NODES, "Heading\nThe services `heartbeat` extends the lease.",
        edges=_WORD_EDGES)
    assert _paths(out) == [("backend/app/services/items.py", False)], out

    # A name that is not a word places its definer with nothing else said.
    out = prd_svc._resolve_named_things(
        _WORD_NODES, "Heading\n`claim_next` skips it.", edges=_WORD_EDGES)
    assert _paths(out) == [("backend/app/services/items.py", False)], out


def test_a_named_symbol_nothing_places_is_listed_not_dropped():
    """GRPH-2514: with no symbol edge, `resolve_project` reaches no file. It is reported
    to the caller; a plain word and a file name are not symbols and are not listed."""
    unplaced: list[str] = []
    out = prd_svc._resolve_named_things(
        _BOX_NODES, "Heading\n`resolve_project` reads `question` from `nothing.py`.",
        unplaced=unplaced)
    assert "cli/src/gban/setup.py" not in [p for p, _c in _paths(out)]
    assert unplaced == ["resolve_project"], unplaced


_P127_BOX = f"""\
# Several repositories

## Problem
A project names one repository.

## Several repositories per project
{_P127_REPOS}

## Acceptance
- `resolve_project` matches a checkout whose remote is the second listed repository
- a migration adds the repositories list, backfilled from `repo_url`
"""


def test_p127_repos_section_on_a_file_only_graph_proposes_model_migration_and_setup(
        client, auth, monkeypatch):
    """GRPH-2514 end to end: the dry run of P127's real section, on the box's graph shape,
    adds the model, a migration create and `setup.py` beside what it proposed before."""
    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P127 box", "body": _P127_BOX},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), [dict(vars(n)) for n in _BOX_NODES],
              [dict(src=e.src, dst=e.dst, type=e.type) for e in _BOX_EDGES])
    dry = decompose(client, auth, prd["id"])
    repos = {p["section"]: p for p in dry["proposals"]}["Several repositories per project"]
    for path in ("backend/app/models/__init__.py", "backend/alembic/versions/",
                 "cli/src/gban/config.py"):
        assert path in repos["touchpoints"], repos["touchpoints"]
    # The owns edge places `resolve_project` in setup.py and in no other file, so the
    # touchpoint is that symbol (GRPH-2922), and the name is not left unresolved.
    assert "cli/src/gban/setup.py::resolve_project" in repos["touchpoints"], repos["touchpoints"]
    assert "cli/src/gban/setup.py" not in repos["touchpoints"], repos["touchpoints"]
    assert "resolve_project" not in repos["unresolved_nouns"], repos["unresolved_nouns"]


def test_p127_repos_section_lists_resolve_project_when_the_graph_has_no_symbol_list(
        client, auth, monkeypatch):
    """GRPH-2514: a graph mapped before the producer recorded symbols cannot place
    `resolve_project`. The section still has touchpoints, and the name is listed."""
    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P127 old map", "body": _P127_BOX},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), [dict(vars(n)) for n in _BOX_NODES])
    dry = decompose(client, auth, prd["id"])
    repos = {p["section"]: p for p in dry["proposals"]}["Several repositories per project"]
    assert "backend/app/models/__init__.py" in repos["touchpoints"], repos["touchpoints"]
    assert "cli/src/gban/setup.py" not in repos["touchpoints"]
    assert "resolve_project" in repos["unresolved_nouns"], repos["unresolved_nouns"]


# ── GRPH-2515: the live graph holds the models package twice ──

#: Box 2026.12.46: the module node `backend/app/models` beside its own `__init__.py`.
#: Neither model entry names `projects`; the migration does.
_BOX_PACKAGE_NODES = [
    _ns("backend/app/models", kind="module", name="models",
        summary="SQLAlchemy models. Ids are frozen at creation."),
    _ns("backend/app/models/__init__.py",
        summary="SQLAlchemy models. CiPullNote (ci_pull_notes) records a pull note."),
    *[n for n in _BOX_NODES if n.path != "backend/app/models/__init__.py"],
]


def test_a_package_module_node_beside_its_init_is_one_models_package():
    """GRPH-2515: `backend/app/models` (module) and `backend/app/models/__init__.py` are one
    package, so the fallback finds one home and `repo_url` places through its migration."""
    text = "Heading\nA project carries a list of repositories, not one `repo_url`."
    unplaced: list[str] = []
    out = prd_svc._resolve_named_things(_BOX_PACKAGE_NODES, text, unplaced=unplaced)
    assert _paths(out) == [("backend/app/models/__init__.py", False),
                           ("backend/alembic/versions/", True)], out
    assert unplaced == [], unplaced

    described = [(n.path, n.summary) for n in _BOX_PACKAGE_NODES]
    assert prd_svc._table_model_file(described, "projects") == "backend/app/models/__init__.py"
    # Only the module node's entry naming the table still reads as its `__init__.py`.
    named = [(p, "The projects table." if p == "backend/app/models" else e)
             for p, e in described]
    assert prd_svc._table_model_file(named, "projects") == "backend/app/models/__init__.py"
    # A package and a second package-level module are still two homes.
    two = [*described, ("backend/app/legacy/models.py", "Old models.")]
    assert prd_svc._table_model_file(two, "projects") == ""


def test_one_per_package_counts_a_directory_and_its_init_once():
    """GRPH-2515: the directory gives way to its `__init__.py`; other paths stay."""
    paths = ["backend/app/models", "backend/app/models/__init__.py",
             "backend/app/models/drain.py"]
    assert prd_svc._one_per_package(paths) == ["backend/app/models/__init__.py",
                                               "backend/app/models/drain.py"]
    assert prd_svc._one_per_package(["backend/app/models"],
                                    among=paths) == ["backend/app/models/__init__.py"]
    assert prd_svc._one_per_package(["backend/app/models"]) == ["backend/app/models"]


def test_p127_repos_section_places_repo_url_when_the_package_is_also_a_module_node(
        client, auth, monkeypatch):
    """GRPH-2515 end to end: P127's section, on the box's graph with the package module
    node, proposes the model and a migration create and does not list `repo_url`."""
    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P127 package", "body": _P127_BOX},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), [dict(vars(n)) for n in _BOX_PACKAGE_NODES],
              [dict(src=e.src, dst=e.dst, type=e.type) for e in _BOX_EDGES])
    dry = decompose(client, auth, prd["id"])
    repos = {p["section"]: p for p in dry["proposals"]}["Several repositories per project"]
    for path in ("backend/app/models/__init__.py", "backend/alembic/versions/"):
        assert path in repos["touchpoints"], repos["touchpoints"]
    assert "repo_url" not in repos["unresolved_nouns"], repos["unresolved_nouns"]


# ── GRPH-2671: owns-edge ends are files, plain words stay English, section paths survive ──

def test_an_owns_edge_name_places_the_file_not_a_symbol_touchpoint(client, auth, monkeypatch):
    """The producer's `owns` end is `file::name`; the touchpoint is the file, deduplicated
    against the plain path. Sabotage: let the proposal rewrite the placement to
    `file::name` (the GRPH-2609 symbol-node rule) and both assertions fail."""
    _quiet_semantic(monkeypatch)
    body = ("# Config\n\n## Setup\n`cli/src/gban/setup.py` gains a flag; `resolve_project` "
            "matches a checkout.\n\n"
            "## Acceptance\n- `resolve_project` matches the second repository\n")
    prd = client.post("/api/prds", json={"title": "Owns end", "body": body},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), [dict(vars(n)) for n in _BOX_NODES],
              [dict(src=e.src, dst=e.dst, type=e.type) for e in _BOX_EDGES])
    dry = decompose(client, auth, prd["id"])
    setup = {p["section"]: p for p in dry["proposals"]}["Setup"]
    assert "cli/src/gban/setup.py" in setup["touchpoints"], setup["touchpoints"]
    assert not any("::" in t for t in setup["touchpoints"]), setup["touchpoints"]
    # The named file and the owns-edge name are one touchpoint, not two.
    assert setup["touchpoints"].count("cli/src/gban/setup.py") == 1, setup["touchpoints"]


#: P127's two sections on the box's graph shape, the config section written as the pieces
#: the live PRD carries: the harness entry names `graphban` and the reading verbs, which
#: are English, not the producer's same-named functions.
_P127_BOX_FULL = f"""\
# Several repositories, one directory-resolved config

## Problem
Agent config names one repository.

## Directory-resolved agent config
The harness config stops naming a repository; the project comes from the directory.

**The harness entry.** The `gbfleet` entry drops `--repo` and `--project`. The `graphban`
entry names the harness config, and reading verbs (`whoami`, `doctor`, `fleet`) print state.

**The owner fold.** The owner fold names the `gbfleet mcp` entry. `gban setup` writes the
key, and the key stays in `supervisor.json`.

**The directory match.** `gban setup` resolves the project from the directory before it
writes, and `resolve_project` matches a checkout against the configured remote.

## Several repositories per project
{_P127_REPOS}

## Acceptance
- the `gbfleet` entry has no `--repo`
- the owner fold names the `gbfleet mcp` entry
- `resolve_project` matches a checkout against the configured remote
- a project lists several repositories
"""

#: The box's graph plus the fleet files whose `owns` edges hold the English words, and the
#: settings feature the repos section's view places.
_FULL_BOX_NODES = [
    *_BOX_NODES,
    _ns("fleet/src/gbfleet/mcp.py", summary="The MCP server the harness launches."),
    _ns("fleet/src/gbfleet/client.py", summary="The harness client."),
    _ns("web/src/features/settings/page.tsx", summary="Project settings screen."),
    _ns("web/src/features/settings/repositories.tsx", summary="The repository list."),
]
_FULL_BOX_EDGES = [
    *_BOX_EDGES,
    _es("fleet/src/gbfleet/client.py", "fleet/src/gbfleet/client.py::graphban", "owns"),
    _es("fleet/src/gbfleet/mcp.py", "fleet/src/gbfleet/mcp.py::fleet", "owns"),
]


def test_p127_box_full_symbol_touchpoints_are_only_names_the_map_places(
        client, auth, monkeypatch):
    """Every `::` touchpoint in any proposal, piece or filed plain item is a name the code
    map places in one file, beside no whole-file entry for that file (GRPH-2922), and the
    plain words `graphban` and `fleet` are never one (GRPH-2671).

    The config section splits, so its pieces are proposed and filed too; the repos
    section's view home survives the symbol placements beside it.
    """
    from app.db import SessionLocal
    from app.services import items as items_svc
    from tests.prd_approve import approve_id

    _quiet_semantic(monkeypatch)
    prd = client.post("/api/prds", json={"title": "P127 full box", "body": _P127_BOX_FULL},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), [dict(vars(n)) for n in _FULL_BOX_NODES],
              [dict(src=e.src, dst=e.dst, type=e.type) for e in _FULL_BOX_EDGES])
    approve_id(prd["id"])
    out = decompose(client, auth, prd["id"], create=True)
    assert out["created"], out
    placed = {e.dst for e in _FULL_BOX_EDGES if "::" in e.dst} - {
        "fleet/src/gbfleet/client.py::graphban", "fleet/src/gbfleet/mcp.py::fleet"}

    def only_placed(touchpoints, what):
        whole = {t for t in touchpoints if "::" not in t}
        for t in touchpoints:
            if "::" in t:
                assert t in placed, (what, t, touchpoints)
                assert t.split("::", 1)[0] not in whole, (what, t, touchpoints)

    for proposal in out["proposals"]:
        only_placed(proposal["touchpoints"], proposal["section"])
        for sub in proposal["sub_items"]:
            only_placed(sub["touchpoints"], sub.get("title"))
    db = SessionLocal()
    try:
        for iid in out["created"]:
            row = db.get(items_svc.Item, iid)
            if "\n```block\n" in row.description:
                continue  # a block's touchpoints are its pieces' symbols (GRPH-2887)
            only_placed(row.touchpoints or [], row.key)
    finally:
        db.close()
    by = {p["section"]: p for p in out["proposals"]}
    config = by["Directory-resolved agent config"]
    assert config["sub_items"], config["oversized_reason"]
    # The plain words placed neither fleet file; the command the section names still does.
    assert "fleet/src/gbfleet/client.py" not in config["touchpoints"], config["touchpoints"]
    assert "fleet/src/gbfleet/mcp.py" in config["touchpoints"], config["touchpoints"]
    repos = by["Several repositories per project"]
    # GRPH-2821: the view home is the settings screen file, not the feature directory.
    assert "web/src/features/settings/page.tsx" in repos["touchpoints"], repos["touchpoints"]


def test_a_plain_word_naming_an_entry_or_a_verb_places_no_owns_edge_file():
    """`graphban` names a harness config entry and `fleet` a reading verb; the home
    (`gbfleet`) named elsewhere in the section does not tie them to a definer (GRPH-2671).

    Sabotage: the home-anywhere check places both files. The control keeps the rule from
    reading as "a plain word never places": tied to its home beside it, it still does.
    """
    nodes = [_ns("fleet/src/gbfleet/client.py", summary="The harness client."),
             _ns("fleet/src/gbfleet/mcp.py", summary="The MCP server.")]
    edges = [_es("fleet/src/gbfleet/client.py", "fleet/src/gbfleet/client.py::graphban", "owns"),
             _es("fleet/src/gbfleet/mcp.py", "fleet/src/gbfleet/mcp.py::fleet", "owns")]
    text = ("Directory-resolved agent config\n"
            "The `gbfleet` entry drops `--repo`. The `graphban` entry names the harness "
            "config. Reading verbs (`whoami`, `doctor`, `fleet`) print state.")
    out = prd_svc._resolve_named_things(nodes, text, edges=edges)
    assert [p for _o, p, _e, _c in out] == [], out

    tied = prd_svc._resolve_named_things(
        nodes, "Heading\nThe gbfleet `fleet` tool reads state.", edges=edges)
    assert [p for _o, p, _e, _c in tied] == ["fleet/src/gbfleet/mcp.py"], tied


def test_symbol_placements_do_not_truncate_the_command_create_and_view_home(
        client, auth, monkeypatch):
    """A section whose command and view placements gave `cli/src/gban/mcp.py` (create)
    and `web/src/features/settings/page.tsx` keeps both when symbol placements arrive
    (GRPH-2671; the view home is a file since GRPH-2821).

    Five owns-edge files fill `_TP_MAX` before the create and the view home are reached;
    the old head-cut dropped both. Sabotage: restore the head-cut and this fails.
    """
    _quiet_semantic(monkeypatch)
    nodes = [
        _ns("cli/src/gban/cli.py", summary="gban verbs."),
        _ns("cli/src/gban/setup.py", summary="Setup."),
        _ns("cli/src/gban/config.py", summary="gban's on-disk facts: supervisor.json."),
        _ns("cli/src/gban/adopt.py", summary="gban adopt plans and applies."),
        _ns("cli/src/gban/doctor.py", summary="gban doctor."),
        _ns("cli/src/gban/stack.py", summary="gban stack."),
        _ns("web/src/features/settings/page.tsx", summary="Settings screen."),
        _ns("web/src/features/settings/form.tsx", summary="Settings form."),
    ]
    edges = [
        _es("cli/src/gban/setup.py", "cli/src/gban/setup.py::resolve_project", "owns"),
        _es("cli/src/gban/setup.py", "cli/src/gban/setup.py::match_remote", "owns"),
        _es("cli/src/gban/config.py", "cli/src/gban/config.py::load_key", "owns"),
        _es("cli/src/gban/config.py", "cli/src/gban/config.py::save_key", "owns"),
        _es("cli/src/gban/adopt.py", "cli/src/gban/adopt.py::plan_adopt", "owns"),
        _es("cli/src/gban/doctor.py", "cli/src/gban/doctor.py::check_key", "owns"),
        _es("cli/src/gban/stack.py", "cli/src/gban/stack.py::cmd_stack", "owns"),
    ]
    body = ("# MCP\n\n## Serve\n`gban mcp` serves the code graph. The settings page lists "
            "each repository. `resolve_project` picks one, `match_remote` compares it, "
            "`load_key` reads the key and `save_key` writes it; `plan_adopt` offers the "
            "match, `check_key` probes it and `cmd_stack` draws it. The key stays in "
            "`supervisor.json`.\n\n"
            "## Acceptance\n- `gban mcp` serves the graph\n"
            "- the settings page lists repositories\n")
    prd = client.post("/api/prds", json={"title": "Slots and symbols", "body": body},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), [dict(vars(n)) for n in nodes],
              [dict(src=e.src, dst=e.dst, type=e.type) for e in edges])
    dry = decompose(client, auth, prd["id"])
    serve = {p["section"]: p for p in dry["proposals"]}["Serve"]
    assert "cli/src/gban/mcp.py" in serve["touchpoints"], serve["touchpoints"]
    # GRPH-2821: the view home is the settings screen file, not the feature directory.
    assert "web/src/features/settings/page.tsx" in serve["touchpoints"], serve["touchpoints"]
    ev = {e["path"]: e for e in serve["touchpoint_evidence"]}
    assert ev["cli/src/gban/mcp.py"]["create"] is True, ev["cli/src/gban/mcp.py"]
    # The owns-edge names are symbols now (GRPH-2922), and the cap still bounds them.
    assert "cli/src/gban/config.py::load_key" in serve["touchpoints"], serve["touchpoints"]
    assert len(serve["touchpoints"]) <= prd_svc._TP_MAX, serve["touchpoints"]


# ── GRPH-2922: a name the code map places in one file is proposed as `file::name` ──

_TWO_FN_NODES = [_ns("pkg/a.py", summary="Package a."), _ns("pkg/b.py", summary="Package b.")]
_TWO_FN_EDGES = [_es("pkg/a.py", "pkg/a.py::foo", "owns"),
                 _es("pkg/a.py", "pkg/a.py::bar", "owns")]
_TWO_FN_BODY = """\
# Two functions of one file

## Problem
Two functions return the wrong shape.

## Foo returns a list
`foo()` returns a list of rows instead of a tuple.

## Bar returns a mapping
`bar()` returns a mapping keyed by row id.

## Acceptance
- `foo()` returns a list of rows
- `bar()` returns a mapping keyed by row id
"""


def _two_fn_prd(client, auth, body, nodes=_TWO_FN_NODES, edges=_TWO_FN_EDGES):
    prd = client.post("/api/prds", json={"title": "Two functions", "body": body},
                      headers=auth).json()
    _describe(_project_of(prd["id"]), [dict(vars(n)) for n in nodes],
              [dict(src=e.src, dst=e.dst, type=e.type) for e in edges])
    return prd


def test_two_sections_naming_two_functions_of_one_file_propose_two_symbols(
        client, auth, monkeypatch):
    """`foo()` and `bar()` are `owns` edges of `pkg/a.py` and of no other file: each section
    proposes its symbol and not the file (GRPH-2922). Sabotage: restore GRPH-2671's file
    rewrite for owns-edge placements and both sections propose plain `pkg/a.py`."""
    _quiet_semantic(monkeypatch)
    prd = _two_fn_prd(client, auth, _TWO_FN_BODY)
    dry = decompose(client, auth, prd["id"])
    by = {p["section"]: p["touchpoints"] for p in dry["proposals"]}
    assert "pkg/a.py::foo" in by["Foo returns a list"], by
    assert "pkg/a.py::bar" in by["Bar returns a mapping"], by
    for touchpoints in by.values():
        assert "pkg/a.py" not in touchpoints, by
    assert dry["symbol_touchpoints"]["total"] == 2, dry["symbol_touchpoints"]
    assert dry["symbol_touchpoints"]["per_proposal"]["Foo returns a list"] == 1, dry


def test_filing_two_function_proposals_gives_two_collision_clusters(client, auth, monkeypatch):
    """Filed, the two items share `pkg/a.py` and no symbol: the collision read keeps them in
    two clusters, so both build at once (GRPH-2922)."""
    from tests.prd_approve import approve_id

    _quiet_semantic(monkeypatch)
    prd = _two_fn_prd(client, auth, _TWO_FN_BODY)
    approve_id(prd["id"])
    out = decompose(client, auth, prd["id"], create=True)
    assert len(out["created"]) == 2, out
    from app.db import SessionLocal
    from app.services import collision
    from app.services import items as items_svc

    db = SessionLocal()
    try:
        rows = [db.get(items_svc.Item, iid) for iid in out["created"]]
        assert sorted(t for r in rows for t in r.touchpoints) == [
            "pkg/a.py::bar", "pkg/a.py::foo"], [(r.key, r.touchpoints) for r in rows]
        got = collision.collision_clusters(db, rows, _project_of(prd["id"]))
    finally:
        db.close()
    assert len(got) == 2, got
    assert all(len(c["items"]) == 1 and not c["collides"] for c in got), got


def test_a_section_that_names_the_file_keeps_the_whole_file(client, auth, monkeypatch):
    """`foo()` beside `pkg/a.py` written as a path: the whole file, and no `::` entry for it."""
    _quiet_semantic(monkeypatch)
    body = ("# One file\n\n## Foo and its file\n`foo()` returns a list, and `pkg/a.py` gains "
            "a module docstring.\n\n## Acceptance\n- `foo()` returns a list\n")
    prd = _two_fn_prd(client, auth, body)
    dry = decompose(client, auth, prd["id"])
    touchpoints = {p["section"]: p for p in dry["proposals"]}["Foo and its file"]["touchpoints"]
    assert "pkg/a.py" in touchpoints, touchpoints
    assert not any(t.startswith("pkg/a.py::") for t in touchpoints), touchpoints


def test_a_name_two_files_define_proposes_no_symbol(client, auth, monkeypatch):
    """`foo` has `owns` edges in `pkg/a.py` and `pkg/b.py`: no `::` entry is proposed."""
    _quiet_semantic(monkeypatch)
    edges = [*_TWO_FN_EDGES, _es("pkg/b.py", "pkg/b.py::foo", "owns")]
    body = ("# One name\n\n## Foo returns a list\n`foo()` returns a list of rows.\n\n"
            "## Acceptance\n- `foo()` returns a list of rows\n")
    prd = _two_fn_prd(client, auth, body, edges=edges)
    dry = decompose(client, auth, prd["id"])
    touchpoints = {p["section"]: p for p in dry["proposals"]}["Foo returns a list"]["touchpoints"]
    assert not any("::" in t for t in touchpoints), touchpoints
    assert dry["symbol_touchpoints"]["total"] == 0, dry["symbol_touchpoints"]


def test_symbol_touchpoints_is_zero_when_no_section_names_a_symbol(client, auth, monkeypatch):
    """The dry run reports a measured 0, not a missing count (GRPH-2922)."""
    _quiet_semantic(monkeypatch)
    body = ("# Docs\n\n## Package docs\n`pkg/a.py` gains a module docstring.\n\n"
            "## Acceptance\n- the module has a docstring\n")
    prd = _two_fn_prd(client, auth, body)
    dry = decompose(client, auth, prd["id"])
    assert dry["symbol_touchpoints"] == {"total": 0, "per_proposal": {"Package docs": 0}}, dry


# GRPH-2915. The four misses of the GRPH-P142 rerun, each on the smallest graph that
# shows it. The corpus test (`test_p142_rerun_places_what_the_box_left_out`) runs the
# same rules on the repository's own graph.
def _files(*paths, summaries=None):
    summaries = summaries or {}
    return [SimpleNamespace(path=p, kind="file", name=p.rsplit("/", 1)[-1],
                            summary=summaries.get(p, "")) for p in paths]


def _owns(*pairs):
    return [SimpleNamespace(src=f, dst=f"{f}::{n}", type="owns") for f, n in pairs]


_LINKS_SVC = "backend/app/services/project_links.py"
_SYNC_CLIENT = "backend/app/services/project_sync_client.py"
_MCP = "backend/app/mcp_server.py"


def _contract_graph():
    nodes = _files(_LINKS_SVC, _SYNC_CLIENT, _MCP)
    edges = _owns((_LINKS_SVC, "put_contract"), (_LINKS_SVC, "contract_between"),
                  (_LINKS_SVC, "load_contract"), (_SYNC_CLIENT, "get_contract"),
                  (_SYNC_CLIENT, "push_entities"), (_MCP, "tool_put_contract"),
                  (_MCP, "tool_get_contract"))
    return nodes, edges


_CONTRACTS = ("Contracts for people\n`GET /project-links/{link_id}/contract` returns what "
              "`get_contract` returns. `PUT` files the text as `put_contract` does.")


def test_a_tool_name_goes_with_its_verb_sibling_not_the_same_named_function():
    nodes, edges = _contract_graph()
    placed = {p for _o, p, _w, _c in prd_svc._resolve_named_things(nodes, _CONTRACTS, edges)}
    assert placed == {_LINKS_SVC}, placed


def test_the_sibling_rule_is_what_drops_the_unrelated_definer(monkeypatch):
    """Sabotage, run: without the family step `get_contract` lands on the sync client."""
    monkeypatch.setattr(prd_svc, "_verb_sibling_placements", lambda rows, listed: rows)
    nodes, edges = _contract_graph()
    placed = [p for _o, p, _w, _c in prd_svc._resolve_named_things(nodes, _CONTRACTS, edges)]
    assert _SYNC_CLIENT in placed, placed


def test_a_name_two_files_define_goes_where_its_sibling_went():
    """Not a tool: `get_widget` in two files, `put_widget` in one of them."""
    a, b = "backend/app/services/widgets.py", "backend/app/services/legacy.py"
    nodes = _files(a, b)
    edges = _owns((a, "put_widget"), (a, "get_widget"), (a, "widget_rows"),
                  (b, "get_widget"))
    text = "Widgets\n`get_widget` and `put_widget` both take the new field."
    placed = {p for _o, p, _w, _c in prd_svc._resolve_named_things(nodes, text, edges)}
    assert placed == {a}, placed


def test_two_verbs_in_their_own_files_stay_apart():
    """The control: a name with one definer that is not a tool keeps its file."""
    a, b = "backend/app/services/reader.py", "backend/app/services/writer.py"
    nodes = _files(a, b)
    edges = _owns((a, "get_widget"), (b, "put_widget"), (b, "widget_rows"))
    text = "Widgets\n`get_widget` and `put_widget` both change."
    placed = {p for _o, p, _w, _c in prd_svc._resolve_named_things(nodes, text, edges)}
    assert placed == {a, b}, placed


_ROUTERS = ("backend/app/routers/documents.py", "backend/app/routers/prds.py",
            "backend/app/routers/items.py")
_CITATIONS = ("Citations in every body\nThe box resolves every citation in a document, "
              "diagrams and prose together, in one request.")


def test_a_request_places_the_router_that_serves_it_not_the_directory():
    nodes = _files(*_ROUTERS, "web/src/lib/markdown.tsx")
    edges = _owns((_ROUTERS[0], "resolve_citations"), (_ROUTERS[1], "resolve_prd_key"),
                  (_ROUTERS[2], "list_items"))
    entries = [{"path": "web/src/lib/markdown.tsx", "evidence": "", "create": False}]
    out = [e["path"] for e in prd_svc._augment_touchpoints(
        entries, _CITATIONS, nodes, edges, "Citations in every body")]
    assert "backend/app/routers/documents.py" in out, out
    assert not [p for p in out if p.endswith("/")], out


def test_a_router_summary_that_serves_it_places_too():
    nodes = _files(*_ROUTERS, summaries={
        _ROUTERS[0]: "Documents; POST /citations/resolve resolves a document's citations."})
    assert prd_svc._request_router(nodes, [], _CITATIONS, "Citations in every body",
                                   "backend/app/routers")[0] == _ROUTERS[0]


def test_no_serving_router_or_two_leave_the_directory():
    nodes = _files(*_ROUTERS)
    out = [e["path"] for e in prd_svc._augment_touchpoints([], _CITATIONS, nodes, [], "")]
    assert out == ["backend/app/routers/"], out
    edges = _owns((_ROUTERS[0], "resolve_citations"), (_ROUTERS[1], "resolve_citation"))
    assert prd_svc._request_router(nodes, edges, _CITATIONS, "Citations in every body",
                                   "backend/app/routers") is None


_ROLE_GRAPH = _files(
    "web/src/features/settings/ProjectLinksPanel.tsx",
    "web/src/features/settings/ProjectLinksPanel.test.tsx",
    "web/src/features/organization/LinkedPanel.tsx",
    "web/src/features/prds/SyncStoragePanel.tsx",
    "web/src/features/docs/content.ts",
    "web/src/features/docs/DocsReader.tsx",
    ".claude/skills/graphban-prd/SKILL.md",
    ".agents/skills/graphban-prd/SKILL.md",
    "cli/src/gban/skills/graphban-prd/SKILL.md",
    "backend/app/services/sync_storage.py",
    "backend/app/services/drive_sync.py",
)


def _role(text, body="", clauses=""):
    return [p for p, _w in prd_svc._role_named_files(_ROLE_GRAPH, text, body, clauses)]


def test_a_panel_named_by_role_places_its_file():
    assert _role("The project links panel in settings shows the contract.") == [
        "web/src/features/settings/ProjectLinksPanel.tsx"]
    assert _role("It is reported on the storage panel.") == [
        "web/src/features/prds/SyncStoragePanel.tsx"]
    assert _role("The Specs storage panel names the adapter.") == [
        "web/src/features/prds/SyncStoragePanel.tsx"]
    assert _role("The settings panel lists keys.") == []


def test_a_skill_named_in_backticks_places_its_text():
    assert _role("The `graphban-prd` skill states the format.") == [
        ".claude/skills/graphban-prd/SKILL.md"]
    assert _role("The `graphban-nothing` skill states it.") == []


def test_the_in_app_help_places_the_help_content():
    assert _role("The in-app help page for Specs states it.") == [
        "web/src/features/docs/content.ts"]


def test_a_sync_run_places_the_module_the_prd_runs_it_from():
    body = "`sync_storage.run` and `drive_sync.sync` take the adapter."
    clause = "A sync run on a project writes `preamble.md` and `manifest.json`."
    assert _role("Stored layout\nThe store holds files.", body, clause) == [
        "backend/app/services/sync_storage.py"]
    # A PRD that never writes `<module>.run` says nothing about which module runs.
    assert _role("Stored layout\nThe store holds files.", "", clause) == []

"""decompose of GRPH-P87 places the MCP tool's handler and service, not `delegation.py`.

GRPH-3140. P87's "Maintainer intake" names the tool `report_graphban_issue`, the setting
`UPSTREAM_FEEDBACK_URL` and the in-app dialog. The code is in `upstream.py`, the
reports router, `mcp_server.py` and `ReportIssueDialog.tsx`. On 2026.12.79 decompose
proposed `config.py`, `delegation.py` and three delegation tests: no symbol is named
`report_graphban_issue` (the handler is `tool_report_graphban_issue`), so the name fell
to the mention tier, a delegation test's graph entry quotes the tool in guidance text,
and that test depends on `delegation.py`. The Skill and Hook sections got the same files.

The graph here is the slice of this repository's code map those sections reach, with
the `owns` edges `gban codemap` sends.
"""
from types import SimpleNamespace

from app.services import prds as prd_svc

# GRPH-P87, approved v1.1 (body_hash 05f7815deafdfd7c).
_P87 = """# File Graphban bugs and feature requests from any deployment

A person or an agent who hits a defect in a Graphban app, or asks for a change to one, files it from the deployment they are on. The report is sent to the cloud console's public intake, which files it on that app's project in the ascme-labs org.

## Overview

<!-- framing -->

Graphban already has a phone-home for the product itself. The in-app report dialog and `report_graphban_issue` post a request to the public intake. The default URL is `https://feedback.asc-me.dev/api/public/requests` and the default project id is `agentledger`. A hosted intake ignores that id and accepts only a share or ingest token. The token ships empty, so a deployment that has changed nothing cannot file. One token names one project, so a bug in Graphban Control or in the rules pack has nowhere to land except the product project.

The receiving side is not in this repo. The cloud console (graphban-control) serves `POST /api/public/requests` with no token, but it addresses a project by its own id and has no component or report type. Accepting a component there, and holding the list of the three projects, is a graphban-control PRD. Creating the ascme-labs org and its three projects is a step the owner does on the live console.

The report is always a person or an agent choosing to file. It is not silent telemetry. A blank `UPSTREAM_FEEDBACK_URL` sends nothing.

What is missing on this side is a report that names its component and needs no token, on by default, with the agent told when to use it.

## Goals

<!-- framing -->

- A bug in Graphban, Graphban Control, or the rules pack can be filed from any deployment of Graphban, with no token pasted on that box.
- The same path files a feature request.
- The report names one of the three components. It names no project.
- The skill files. A hook only points the agent at the skill. The hook does not post.
- The default is on. A blank upstream URL still sends nothing, so an air-gapped box stays quiet.

## Non-Goals

<!-- framing -->

- Silent or automatic posts. A failed tool, a crashed agent, or a hook firing does not create a request.
- Filing a bug in the project the agent is building. That stays on that project's board.
- Creating a tracker item, assigning it, or accepting it onto a maintenance line. Accept stays the action it is today.
- A destination for the marketing site, or for any product other than Graphban, Graphban Control, and the rules pack.
- Customer project text, ticket bodies, secrets, or a deployment identity leaving the box.
- Turning on the public roadmap or any other public board as part of accepting these reports.
- The receiving route, its list of projects, its rate limit and its duplicate check. Those are graphban-control work.
- Per-org feedback, issues and requests lanes on `graphban.dev`.

## Maintainer intake

<!-- buildable -->

This is the sending side: the `report_graphban_issue` tool, the in-app dialog and the service both use.

`component` is required. The only values are `grph` (Graphban), `gbc` (Graphban Control) and `gbr` (the rules pack). A missing or unknown value is refused on the box with a message naming the three, and nothing is sent.

The report names a component and never a project. The console maps the component to a project from a list its operator sets, so the mapping is graphban-control work and the box holds no project id.

The report carries `component`, `type`, `title`, `detail`, the app version and the reporter source (`in-app` or `agent`). `type` stays the existing set: `bug`, `feature`, `enhancement`, `feedback`. It carries no customer project id, no org id and no deployment id.

The default address is the cloud console, `https://console.graphban.dev/api/public/requests`, and not a per-organization address, because those are not built. It needs no token. The default moves to it in the release after the console accepts a component. Until then the default stays where it is, and a report with no token is refused with today's named reason, so no report is sent to a route that would lose it.

A blank `UPSTREAM_FEEDBACK_URL` does not call the network. An operator who sets a different URL keeps the current token behaviour for that URL.

The person or agent who files the report is told straight away whether it was sent. An intake that refuses or cannot be reached is reported as not sent, with its status. The report is not queued and not retried.

The in-app dialog asks for the component. It has no default.

### Acceptance

- Against a fake intake, with the console's URL and no token, a bug and a feature request for each of `grph`, `gbc` and `gbr` arrive with their component, type, title and detail.
- A missing or unknown `component` is refused by the tool and by the in-app route, names the three values, and sends nothing.
- A blank `UPSTREAM_FEEDBACK_URL` makes no network call. A custom URL keeps today's token behaviour, shown by the existing tests passing unchanged.
- The sent report contains no customer project id, org id or deployment id. A test reads the whole payload and fails if any of the three appears.
- An intake that answers 404, 422, 429 or 5xx, or does not answer, is reported as not sent, with the status or the word unreachable.
- The in-app dialog cannot be sent until a component is picked.
- `/health` names why reports are off when they are, and says nothing is missing when the URL needs no token.

## Skill

<!-- buildable -->

The deployment's skill pack gains one skill. `gban` ships it the way it ships the other pack skills, to both skill directories.

The skill says: when you hit a defect in Graphban itself, Graphban Control, or the rules pack, or the user asks for a change to one of those, call `report_graphban_issue` with `type` `bug` or `feature`, a title, the detail, and `component` `grph`, `gbc`, or `gbr`. A bug in the project being built is not a Graphban bug. Do not file that here.

### Acceptance

- The pack contains the skill, and `gban` installs it in both skill directories.
- The skill names the three components, the two types it files, and that a bug in the project being built is not filed here.
- The skill is in the generated playbook file, and the check that the two match passes.

## Hook

<!-- buildable -->

The hook is a nudge in the same playbook family as the existing stop hook: Cursor, Grok, and gbagent. It writes a followup message. It does not post, and it does not call `report_graphban_issue`.

The message names the skill and says the hook filed nothing. The hook fires only when a call to a Graphban tool failed in that turn. It does not judge what the user wrote; when the user describes a defect or asks for a change, the skill covers it. It does not fire for an error in the project being built.

It is fail-open. A harness that never runs the hook still has the skill. The skill is the path that files.

### Acceptance

- Running the hook sends nothing. A test runs it with a network stub that fails on any call.
- The message names the skill and says nothing was filed.
- A failed Graphban tool call produces the message. A failed command or test in the project being built produces none.
- A turn in which the user describes a defect and no Graphban tool failed produces none.
- A hook that raises or gets input it cannot read exits 0, and the turn goes on.

## Success Metrics

<!-- framing -->

- After the console accepts a component and the owner has made the three projects, a fresh deployment with no token files a bug and a feature request for each component, and each appears as a new request on that project. The owner checks this on a live box.

## Risks & Open Questions

<!-- framing -->

The order matters. If the default URL moved before the console accepted a component, every report would be refused. Maintainer intake keeps today's default until then.

The hook is best-effort, as the current stop hook already is. A harness that skips it still files when the agent follows the skill.

Settled by the owner (2026-12-26): this PRD keeps only the sending side, the skill and the hook. The receiving side is a graphban-control PRD, and creating the ascme-labs projects is a step for the owner.
"""

_MCP = "backend/app/mcp_server.py"
_UPSTREAM = "backend/app/services/upstream.py"
_DELEGATION = "backend/app/services/delegation.py"
_CONFIG = "backend/app/config.py"
_REPORTS = "backend/app/routers/reports.py"
_FLEET = "backend/app/services/fleet.py"
_TIERS = "backend/app/services/tool_tiers.py"
_PROXY = "backend/app/services/mcp_proxy.py"
_DIALOG = "web/src/features/reports/ReportIssueDialog.tsx"
_DELEGATION_TESTS = [
    "backend/tests/test_delegation_brief.py",
    "backend/tests/test_delegation_found_bug.py",
    "backend/tests/test_delegation_seats.py",
]

_NODES = [
    {"path": _MCP, "kind": "file", "summary": "The MCP server: tool schemas and handlers."},
    {"path": _UPSTREAM, "kind": "file", "name": "upstream service",
     "summary": "Backs the report_agentledger_issue tool — forwards bug reports and feature "
                "requests from a self-hosted instance to the upstream AgentLedger project "
                "when reporting is enabled."},
    {"path": _DELEGATION, "kind": "file", "summary": "Delegation and the item brief."},
    {"path": _CONFIG, "kind": "file", "summary": "Settings read from the environment."},
    {"path": _REPORTS, "kind": "file", "summary": "The in-app report route."},
    {"path": _FLEET, "kind": "file", "summary": "Agents and the fleet clock."},
    {"path": _TIERS, "kind": "file", "summary": "Which tools each key tier may call."},
    {"path": _PROXY, "kind": "file", "summary": "Proxies MCP calls to the upstream box."},
    {"path": "backend/app/services/items.py", "kind": "file", "summary": "Items."},
    {"path": "backend/tests/test_upstream.py", "kind": "file",
     "summary": "Upstream 'Report an issue with Graphban' — forwards a user/agent report to "
                "the maintainer's intake."},
    {"path": "backend/tests/test_mcp_server.py", "kind": "file", "summary": "MCP tools."},
    *({"path": t, "kind": "file",
       "summary": "The brief's found-bug text: a problem in Graphban goes upstream with "
                  "report_graphban_issue."} for t in _DELEGATION_TESTS),
    {"path": _DIALOG, "kind": "file", "summary": "The in-app report dialog."},
    {"path": "web/src/features/reports/api.ts", "kind": "file", "summary": "Reports client."},
]


def _owns(path, *names):
    return [{"src": path, "dst": f"{path}::{n}", "type": "owns"} for n in names]


def _imports(src, *dsts):
    return [{"src": src, "dst": d, "type": "imports"} for d in dsts]


_EDGES = [
    *_owns(_MCP, "tool_report_graphban_issue", "tool_claim_next", "TOOL_ALIASES"),
    *_owns(_UPSTREAM, "submit_upstream", "report_enabled", "unconfigured_reason"),
    *_owns(_DELEGATION, "brief", "delegate", "_FOUND_BUG_TEXT"),
    *_owns(_CONFIG, "Settings", "Settings.upstream_feedback_url", "Settings.database_url"),
    *_owns(_REPORTS, "report_issue"),
    *_imports(_MCP, _UPSTREAM, _DELEGATION, _CONFIG, _FLEET, _TIERS,
              "backend/app/services/items.py"),
    *_imports(_UPSTREAM, _CONFIG),
    *_imports(_REPORTS, _UPSTREAM, _CONFIG),
    *_imports(_DELEGATION, _CONFIG),
    *_imports(_FLEET, _CONFIG),
    *({"src": _DELEGATION, "dst": t, "type": "tested_by"} for t in _DELEGATION_TESTS),
    {"src": _UPSTREAM, "dst": "backend/tests/test_upstream.py", "type": "tested_by"},
    {"src": _MCP, "dst": "backend/tests/test_mcp_server.py", "type": "tested_by"},
]

_INTAKE = "Maintainer intake"
_SKILL = "Skill"
_HOOK = "Hook"


def _quiet_search(monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _describe(prd_id):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd_id).project_id
        code_graph.describe_code(db, project_id=pid, nodes=_NODES, edges=_EDGES)
    finally:
        db.close()


def _prd(client, auth):
    prd = client.post("/api/prds", json={"title": "File Graphban bugs", "body": _P87},
                      headers=auth).json()
    _describe(prd["id"])
    return prd


def _paths(proposal):
    paths = list(proposal["touchpoints"])
    for sub in proposal.get("sub_items") or []:
        paths.extend(sub.get("touchpoints") or [])
    return {p.split("::", 1)[0] for p in paths}


def _by(dry):
    return {p["section"]: p for p in dry["proposals"]}


def test_a_tool_name_places_its_handler_and_service_not_a_prose_mention(
        client, auth, monkeypatch):
    """Sabotage: drop the `_tool_handler_files` call in `_resolve_named_things` and the
    intake is back on `delegation.py` and its tests through the mention tier."""
    _quiet_search(monkeypatch)
    prd = _prd(client, auth)
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = _by(dry)

    intake = _paths(by[_INTAKE])
    evidence = by[_INTAKE]["touchpoint_evidence"]
    assert _MCP in intake, evidence
    assert _UPSTREAM in intake, evidence
    assert _DELEGATION not in intake, evidence
    assert not intake & set(_DELEGATION_TESTS), evidence


_SETTING_ONLY = """# Blank upstream URL

## Blank URL

<!-- buildable -->

A blank `UPSTREAM_FEEDBACK_URL` does not call the network. An operator who sets a
different URL keeps the current token behaviour for that URL.

### Acceptance

- A blank `UPSTREAM_FEEDBACK_URL` makes no network call.
"""


def test_a_setting_name_places_its_readers_as_well_as_the_settings_file(
        client, auth, monkeypatch):
    """`UPSTREAM_FEEDBACK_URL` is a field of `config.py`, read by `upstream.py`.

    Sabotage: drop the `_setting_reader_files` call in `_resolve_named_things` and only
    `config.py` is proposed for the setting.
    """
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": "Blank URL", "body": _SETTING_ONLY},
                      headers=auth).json()
    _describe(prd["id"])
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    proposal = _by(dry)["Blank URL"]
    paths = _paths(proposal)
    assert _CONFIG in paths, proposal["touchpoint_evidence"]
    assert _UPSTREAM in paths, proposal["touchpoint_evidence"]
    assert _DELEGATION not in paths and _FLEET not in paths, proposal["touchpoint_evidence"]


def test_setting_readers_unit():
    """The reader rule on its own: a file that depends on the settings file and shares a
    word of the setting's name reads it; a file that only imports config does not."""
    nodes = [SimpleNamespace(path=p, kind="file", name="", summary="")
             for p in (_CONFIG, _UPSTREAM, _DELEGATION, _FLEET)]
    edges = [SimpleNamespace(src=s["src"], dst=s["dst"], type=s["type"]) for s in _EDGES]
    out = prd_svc._setting_reader_files("UPSTREAM_FEEDBACK_URL", _CONFIG, nodes, edges)
    assert [p for p, _why in out] == [_UPSTREAM], out


def test_sections_that_only_call_the_tool_do_not_get_delegation(client, auth, monkeypatch):
    """Skill says "call `report_graphban_issue`"; Hook says it "does not call" it. Neither
    changes the tool, and neither is about `delegation.py`."""
    _quiet_search(monkeypatch)
    prd = _prd(client, auth)
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    by = _by(dry)
    for section in (_SKILL, _HOOK):
        paths = _paths(by[section])
        assert _DELEGATION not in paths, (section, by[section]["touchpoint_evidence"])
        assert not paths & set(_DELEGATION_TESTS), (section, paths)
        assert _MCP not in paths, (section, by[section]["touchpoint_evidence"])


def test_shared_file_links_follow_the_final_lists(client, auth, monkeypatch):
    """No section shares `delegation.py` any more, so the three are not chained on it; and
    a caller list that replaces a section's files says so on the proposal."""
    _quiet_search(monkeypatch)
    prd = _prd(client, auth)
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    for proposal in dry["proposals"]:
        for dep in proposal["depends_on"]:
            assert "delegation.py" not in (dep.get("why") or ""), (proposal["section"], dep)

    given = {_INTAKE: [_UPSTREAM, _REPORTS, _MCP, _DIALOG]}
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        dry = prd_svc.decompose(db, db.get(prd_svc.Prd, prd["id"]), touchpoints=given)
    finally:
        db.close()
    intake = _by(dry)[_INTAKE]
    assert intake["touchpoints_given"]["mode"] in ("replaced", "kept_both"), intake[
        "touchpoints_given"]
    if intake["touchpoints_given"]["mode"] == "replaced":
        assert _paths(intake) <= set(given[_INTAKE]) | {_DIALOG}, intake["touchpoints"]
    else:
        assert intake["touchpoints_given"]["kept_proposed"], intake["touchpoints_given"]

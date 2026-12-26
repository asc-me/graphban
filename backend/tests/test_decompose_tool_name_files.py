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

A service or a setting's reader is placed only on evidence that it is one: a `calls` or
`references` edge out of the handler or into the setting's field, or a graph entry that
names the exact tool or setting. Over a map that holds `imports` and `owns` edges only,
with `upstream.py`'s entry naming the tool by its old name, the handler and `config.py`
are placed alone and their evidence says the rest is not known. `_USES` holds the two
edges that settle it. `gban code map` sends both since GRPH-3141, and the last tests here
run decompose over the map that command builds from a small repository, with no edge
written by hand. A file is never placed because its name or its entry shares words
with the tool or the setting: that put `prds.py` on `link_items` (GRPH-P104) and
`github_app.py` on `GITHUB_TOKEN` (GRPH-P136).
"""
import os
import re
import subprocess
import sys
from pathlib import Path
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

#: What the code map does not hold today: the handler's call into the service, and the
#: service's read of the setting's field.
_USES = [
    {"src": f"{_MCP}::tool_report_graphban_issue", "dst": f"{_UPSTREAM}::submit_upstream",
     "type": "calls"},
    {"src": _UPSTREAM, "dst": f"{_CONFIG}::Settings.upstream_feedback_url",
     "type": "references"},
]

_INTAKE = "Maintainer intake"
_SKILL = "Skill"
_HOOK = "Hook"


def _quiet_search(monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])


def _describe(prd_id, nodes=None, edges=None):
    from app.db import SessionLocal
    from app.services import code_graph

    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd_id).project_id
        code_graph.describe_code(db, project_id=pid, nodes=nodes or _NODES,
                                 edges=_EDGES if edges is None else edges)
    finally:
        db.close()


def _dry(client, auth, body, nodes=None, edges=None):
    prd = client.post("/api/prds", json={"title": "File Graphban bugs", "body": body},
                      headers=auth).json()
    _describe(prd["id"], nodes, edges)
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    return prd, {p["section"]: p for p in dry["proposals"]}


def _paths(proposal):
    paths = list(proposal["touchpoints"])
    for sub in proposal.get("sub_items") or []:
        paths.extend(sub.get("touchpoints") or [])
    return {p.split("::", 1)[0] for p in paths}


def _why(proposal, path):
    return next(e["evidence"] for e in proposal["touchpoint_evidence"]
                if e["path"].split("::", 1)[0] == path)


def _ns(rows):
    return [SimpleNamespace(**row) for row in rows]


def _tool(token, nodes, edges):
    """`_tool_handler_files` over a graph given as the dicts `describe_code` takes."""
    edge_rows = _ns(edges)
    defined: dict[str, list[str]] = {}
    for file, name in prd_svc._edge_symbols(edge_rows):
        defined.setdefault(name.lower(), []).append(file)
    described = [(n["path"], f" {n.get('name', '')} {n.get('summary', '')} ".lower())
                 for n in nodes]
    return prd_svc._tool_handler_files(token, defined, described, edge_rows,
                                       prd_svc._dependency_map(edge_rows))


def test_a_tool_name_places_its_handler_and_the_service_it_calls(client, auth, monkeypatch):
    """Sabotage: drop the `_tool_handler_files` call in `_resolve_named_things` and the
    intake is back on `delegation.py` and its tests through the mention tier."""
    _quiet_search(monkeypatch)
    _prd, by = _dry(client, auth, _P87, edges=_EDGES + _USES)

    intake = _paths(by[_INTAKE])
    evidence = by[_INTAKE]["touchpoint_evidence"]
    assert _MCP in intake, evidence
    assert _UPSTREAM in intake, evidence
    assert "`calls` edge from its handler `tool_report_graphban_issue`" in _why(
        by[_INTAKE], _UPSTREAM), evidence
    assert _DELEGATION not in intake, evidence
    assert not intake & set(_DELEGATION_TESTS), evidence


def test_with_no_calls_edge_the_handler_is_placed_alone_and_says_so(
        client, auth, monkeypatch):
    """Today's code map: `imports` and `owns` only, and `upstream.py`'s entry names the old
    tool name. The handler's file imports six services; none is picked by its words."""
    _quiet_search(monkeypatch)
    _prd, by = _dry(client, auth, _P87)

    intake = _paths(by[_INTAKE])
    evidence = by[_INTAKE]["touchpoint_evidence"]
    assert _MCP in intake, evidence
    assert "the service it calls is not known" in _why(by[_INTAKE], _MCP), evidence
    assert not intake & {_UPSTREAM, _DELEGATION, _FLEET, _TIERS, _PROXY}, evidence
    assert not intake & set(_DELEGATION_TESTS), evidence


def test_an_entry_that_names_the_exact_tool_places_that_file():
    """No `calls` edge, and one file the handler's file depends on says in its own graph
    entry that it backs the tool. Two such files settle nothing."""
    renamed = [dict(n, summary=n["summary"].replace("report_agentledger_issue",
                                                    "report_graphban_issue"))
               if n["path"] == _UPSTREAM else n for n in _NODES]
    handlers, services = _tool("report_graphban_issue", renamed, _EDGES)
    assert [p for p, _w in handlers] == [_MCP]
    assert [p for p, _w in services] == [_UPSTREAM], services
    assert "entry names the tool" in services[0][1]

    both = [dict(n, summary="Tells an agent to call report_graphban_issue.")
            if n["path"] == _DELEGATION else n for n in renamed]
    handlers, services = _tool("report_graphban_issue", both, _EDGES)
    assert services == [], services
    assert "2 files it depends on name the tool" in handlers[0][1], handlers


_LINKS = "backend/app/services/links.py"
_PRDS = "backend/app/services/prds.py"
_SUGGESTIONS = "backend/app/services/suggestions.py"
_ITEMS = "backend/app/services/items.py"
_WAITS = "backend/app/services/waits.py"
_ASSISTANT = "backend/app/routers/assistant.py"
_DELIVERY = "backend/app/services/link_delivery.py"

# The slice GRPH-P104 reaches. `prds.py` and `suggestions.py` share `link` and `item`
# with `link_items` in their names' words and their entries; `tool_link_items` calls
# `links.py`.
_P104_NODES = [
    {"path": _MCP, "kind": "file", "summary": "The MCP server: tool schemas and handlers."},
    {"path": _LINKS, "kind": "file", "summary": "Typed relationships between two records."},
    {"path": _PRDS, "kind": "file",
     "summary": "PRDs: decompose a spec into items and link the items it files."},
    {"path": _SUGGESTIONS, "kind": "file",
     "summary": "Suggested items and suggested links between items."},
    {"path": _ITEMS, "kind": "file", "summary": "Items."},
    {"path": _WAITS, "kind": "file", "summary": "Typed waits and the directive on answer."},
    {"path": _ASSISTANT, "kind": "file", "summary": "The in-app assistant's routes."},
    {"path": _DELIVERY, "kind": "file", "summary": "Pending link requests per PRD."},
    {"path": "backend/tests/test_links.py", "kind": "file",
     "summary": "link_items makes a typed relationship between two items."},
    {"path": "backend/tests/test_prds.py", "kind": "file", "summary": "PRDs."},
]
_P104_EDGES = [
    *_owns(_MCP, "tool_link_items", "tool_get_context", "tool_decide_prd_link",
           "tool_post_comment", "tool_file_suggested_item"),
    *_owns(_LINKS, "link_endpoints", "request_prd_link"),
    *_owns(_PRDS, "decompose", "prd_coverage"),
    *_owns(_SUGGESTIONS, "file_suggestion"),
    *_owns(_WAITS, "answer_directive"),
    *_owns(_ASSISTANT, "list_threads"),
    *_owns(_DELIVERY, "pending_for"),
    *_imports(_MCP, _LINKS, _PRDS, _SUGGESTIONS, _ITEMS, _WAITS, _DELIVERY),
    {"src": _LINKS, "dst": "backend/tests/test_links.py", "type": "tested_by"},
    {"src": _PRDS, "dst": "backend/tests/test_prds.py", "type": "tested_by"},
]


def test_link_items_does_not_place_a_file_for_the_words_it_shares():
    """`tool_link_items` calls `links.py`. With no edge saying so, neither `prds.py` nor
    `suggestions.py` is the service; with the edge, `links.py` is."""
    handlers, services = _tool("link_items", _P104_NODES, _P104_EDGES)
    assert [p for p, _w in handlers] == [_MCP]
    assert services == [], services
    assert "the service it calls is not known" in handlers[0][1]

    calls = [{"src": f"{_MCP}::tool_link_items", "dst": f"{_LINKS}::link_endpoints",
              "type": "calls"}]
    handlers, services = _tool("link_items", _P104_NODES, _P104_EDGES + calls)
    assert [p for p, _w in services] == [_LINKS], services
    assert "not known" not in handlers[0][1]


def test_a_handler_that_calls_many_files_places_none_of_them():
    """Four called files do not say which one the section changes."""
    calls = [{"src": f"{_MCP}::tool_link_items", "dst": f"{dst}::x", "type": "calls"}
             for dst in (_LINKS, _ITEMS, _PRDS, _SUGGESTIONS)]
    handlers, services = _tool("link_items", _P104_NODES, _P104_EDGES + calls)
    assert services == [], services
    assert "using 4 files" in handlers[0][1], handlers


def test_p104_sections_get_the_handler_and_not_prds_or_suggestions(client, auth, monkeypatch):
    """GRPH-P104's S2 and S4 name `link_items`. On 1b41f87b both gained `prds.py` and its
    test, a file neither is about, and so shared it."""
    _quiet_search(monkeypatch)
    _prd, by = _dry(client, auth, _p104(), _P104_NODES, _P104_EDGES)
    for heading in ("S2. Proposals the other side decides", "S4. Cross-project dependencies"):
        paths = _paths(by[heading])
        assert _MCP in paths, (heading, by[heading]["touchpoint_evidence"])
        assert not paths & {_PRDS, "backend/tests/test_prds.py"}, (
            heading, by[heading]["touchpoint_evidence"])
        # S2 is about suggested items, so the record's own home may be there; what must
        # not be is any file placed FOR the tool other than its handler's.
        for_tool = {e["path"] for e in by[heading]["touchpoint_evidence"]
                    if "MCP tool `link_items`" in e["evidence"]}
        assert for_tool == {_MCP}, (heading, by[heading]["touchpoint_evidence"])


def _p104() -> str:
    text = (Path(__file__).parent / "fixtures" / "prds" / "GRPH-P104.md").read_text(
        encoding="utf-8")
    return re.sub(r"\A<!--.*?-->\s*", "", text, count=1, flags=re.S)


def test_a_service_never_pushes_out_a_file_the_section_placed_itself(
        client, auth, monkeypatch):
    """GRPH-P104's S3 names `waits.answer_directive`, and five tools. Here three of the
    handlers have a `calls` edge to a service, so three files the section does not name
    are placed on evidence. They take the room `_TP_MAX` leaves and no more: `waits.py`
    stays, and so does the file the search matched, which arrives after them.

    On 1b41f87b two services placed for shared words pushed `waits.py` out.

    Sabotage: drop the reorder of `derived_paths` in `propose_touchpoints` and
    `link_delivery.py` takes the last place from `items.py`; also give the services
    order 0 in `_resolve_named_things` and `waits.py` falls out as well.
    """
    hit = SimpleNamespace(path=_ITEMS, kind="file", name="", summary="Items.")
    monkeypatch.setattr("app.services.code_graph.search_code",
                        lambda *a, **k: [(hit, 0.99)])
    calls = [
        {"src": f"{_MCP}::tool_get_context", "dst": f"{_DELIVERY}::pending_for",
         "type": "calls"},
        {"src": f"{_MCP}::tool_decide_prd_link", "dst": f"{_PRDS}::prd_coverage",
         "type": "calls"},
        {"src": f"{_MCP}::tool_file_suggested_item", "dst": f"{_SUGGESTIONS}::file_suggestion",
         "type": "calls"},
    ]
    _prd, by = _dry(client, auth, _p104(), _P104_NODES, _P104_EDGES + calls)
    section = by["S3. Delivery on the agent's normal loop"]
    own = {p.split("::", 1)[0] for p in section["touchpoints"]}
    assert {_MCP, _LINKS, _ASSISTANT, _WAITS, _ITEMS} <= own, section["touchpoint_evidence"]
    assert not own & {_DELIVERY, _PRDS, _SUGGESTIONS}, section["touchpoint_evidence"]


def test_a_service_is_placed_while_there_is_room(client, auth, monkeypatch):
    """The same section and edges with nothing else arriving: one place is left, and the
    first service takes it."""
    _quiet_search(monkeypatch)
    calls = [{"src": f"{_MCP}::tool_get_context", "dst": f"{_DELIVERY}::pending_for",
              "type": "calls"}]
    _prd, by = _dry(client, auth, _p104(), _P104_NODES, _P104_EDGES + calls)
    section = by["S3. Delivery on the agent's normal loop"]
    own = {p.split("::", 1)[0] for p in section["touchpoints"]}
    assert {_WAITS, _DELIVERY} <= own, section["touchpoint_evidence"]


_SETTING_ONLY = """# Blank upstream URL

## Blank URL

<!-- buildable -->

A blank `UPSTREAM_FEEDBACK_URL` does not call the network. An operator who sets a
different URL keeps the current token behaviour for that URL.

### Acceptance

- A blank `UPSTREAM_FEEDBACK_URL` makes no network call.
"""


def test_a_setting_name_places_the_file_that_reads_it(client, auth, monkeypatch):
    """`UPSTREAM_FEEDBACK_URL` is a field of `config.py`, read by `upstream.py`: the graph
    holds a `references` edge from one to the other's field.

    Sabotage: drop the `_setting_reader_files` call in `_resolve_named_things` and only
    `config.py` is proposed for the setting.
    """
    _quiet_search(monkeypatch)
    _prd, by = _dry(client, auth, _SETTING_ONLY, edges=_EDGES + _USES)
    proposal = by["Blank URL"]
    paths = _paths(proposal)
    assert _CONFIG in paths, proposal["touchpoint_evidence"]
    assert _UPSTREAM in paths, proposal["touchpoint_evidence"]
    assert "`references` edge from this file" in _why(proposal, _UPSTREAM)
    assert not paths & {_DELEGATION, _FLEET, _REPORTS}, proposal["touchpoint_evidence"]


def test_a_setting_with_no_known_reader_places_the_settings_file_and_says_so(
        client, auth, monkeypatch):
    """Every file here imports `config.py`. `upstream.py` shares a word with the setting,
    which is not evidence that it reads it."""
    _quiet_search(monkeypatch)
    _prd, by = _dry(client, auth, _SETTING_ONLY)
    proposal = by["Blank URL"]
    paths = _paths(proposal)
    assert _CONFIG in paths, proposal["touchpoint_evidence"]
    assert "the files that read it are not known" in _why(proposal, _CONFIG)
    assert not paths & {_UPSTREAM, _DELEGATION, _FLEET, _REPORTS}, proposal[
        "touchpoint_evidence"]


_GITHUB_APP = "backend/app/services/github_app.py"
_CI_PULL = "backend/app/services/ci_pull.py"
_READERS = [_CI_PULL, "backend/app/services/rule_proposals.py",
            "backend/app/services/import_sources.py",
            "backend/app/services/instance_update.py"]
_P136_NODES = [
    {"path": _CONFIG, "kind": "file", "summary": "Settings read from the environment."},
    {"path": _GITHUB_APP, "kind": "file", "summary": "The GitHub App: installation tokens."},
    {"path": "backend/tests/test_github_app.py", "kind": "file", "summary": "GitHub App."},
    *({"path": r, "kind": "file", "summary": "Calls the forge."} for r in _READERS),
]
_P136_EDGES = [
    *_owns(_CONFIG, "Settings", "Settings.github_token", "Settings.database_url"),
    *_owns(_GITHUB_APP, "installation_token"),
    *_imports(_GITHUB_APP, _CONFIG),
    *(e for r in _READERS for e in _imports(r, _CONFIG)),
    {"src": _GITHUB_APP, "dst": "backend/tests/test_github_app.py", "type": "tested_by"},
]

# GRPH-P136, "Drains and CI": the setting is named to say what the call does not do.
_FALL_THROUGH = """# Forge credentials

## Drains and CI

<!-- buildable -->

A failed token call names `holder_elsewhere` or `repo_not_granted` or the transport
failure. It does not fall through to `GITHUB_TOKEN` or `gh`.

### Acceptance

- A failed token call names its reason and makes no call with `GITHUB_TOKEN`.
"""


def test_github_token_does_not_place_github_app(client, auth, monkeypatch):
    """`github_app.py` imports `config.py` and shares `github` with `GITHUB_TOKEN`. It
    holds no `github_token`. On 1b41f87b it and its test were placed as a reader."""
    _quiet_search(monkeypatch)
    _prd, by = _dry(client, auth, _FALL_THROUGH, _P136_NODES, _P136_EDGES)
    proposal = by["Drains and CI"]
    paths = _paths(proposal)
    assert not paths & {_GITHUB_APP, "backend/tests/test_github_app.py"}, proposal[
        "touchpoint_evidence"]
    if _CONFIG in paths:
        assert "the files that read it are not known" in _why(proposal, _CONFIG)


def test_setting_readers_unit():
    """The reader rule on its own. An import of the settings file and a shared word place
    nothing; an edge to the field places its source; more readers than a section can be
    about place none and say how many."""
    nodes = _ns([{"name": "", **n} for n in _P136_NODES])
    readers, note = prd_svc._setting_reader_files(
        "GITHUB_TOKEN", _CONFIG, nodes, _ns(_P136_EDGES))
    assert readers == [] and "not known" in note, (readers, note)

    def reads(paths):
        return [{"src": p, "dst": f"{_CONFIG}::Settings.github_token", "type": "references"}
                for p in paths]

    readers, note = prd_svc._setting_reader_files(
        "GITHUB_TOKEN", _CONFIG, nodes, _ns(_P136_EDGES + reads(_READERS[:2])))
    assert [p for p, _w in readers] == sorted(_READERS[:2]) and note == "", (readers, note)

    readers, note = prd_svc._setting_reader_files(
        "GITHUB_TOKEN", _CONFIG, nodes, _ns(_P136_EDGES + reads(_READERS)))
    assert readers == [] and "4 files reading it" in note, (readers, note)

    # A graph entry that names the exact setting, on a file that depends on config.py.
    named = _ns([{"name": "", **n, "summary": "Pulls CI runs with GITHUB_TOKEN."}
                 if n["path"] == _CI_PULL else {"name": "", **n} for n in _P136_NODES])
    readers, note = prd_svc._setting_reader_files(
        "GITHUB_TOKEN", _CONFIG, named, _ns(_P136_EDGES))
    assert [p for p, _w in readers] == [_CI_PULL], readers
    assert "entry names the setting" in readers[0][1]

    # A constant written in capitals that is no class field is not a setting.
    assert prd_svc._setting_reader_files(
        "TOOL_ALIASES", _MCP, _ns([{"name": "", **n} for n in _NODES]),
        _ns(_EDGES)) == ([], "")


def test_sections_that_only_call_the_tool_do_not_get_delegation(client, auth, monkeypatch):
    """Skill says "call `report_graphban_issue`"; Hook says it "does not call" it. Neither
    changes the tool, and neither is about `delegation.py`."""
    _quiet_search(monkeypatch)
    _prd, by = _dry(client, auth, _P87, edges=_EDGES + _USES)
    for section in (_SKILL, _HOOK):
        paths = _paths(by[section])
        assert _DELEGATION not in paths, (section, by[section]["touchpoint_evidence"])
        assert not paths & set(_DELEGATION_TESTS), (section, paths)
        assert _MCP not in paths, (section, by[section]["touchpoint_evidence"])
        assert _UPSTREAM not in paths, (section, by[section]["touchpoint_evidence"])


def test_shared_file_links_follow_the_final_lists(client, auth, monkeypatch):
    """No section shares `delegation.py` any more, so the three are not chained on it; and
    a caller list that replaces a section's files says so on the proposal."""
    _quiet_search(monkeypatch)
    prd, by = _dry(client, auth, _P87, edges=_EDGES + _USES)
    for proposal in by.values():
        for dep in proposal["depends_on"]:
            assert "delegation.py" not in (dep.get("why") or ""), (proposal["section"], dep)

    given = {_INTAKE: [_UPSTREAM, _REPORTS, _MCP, _DIALOG]}
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        dry = prd_svc.decompose(db, db.get(prd_svc.Prd, prd["id"]), touchpoints=given)
    finally:
        db.close()
    intake = {p["section"]: p for p in dry["proposals"]}[_INTAKE]
    assert intake["touchpoints_given"]["mode"] in ("replaced", "kept_both"), intake[
        "touchpoints_given"]
    if intake["touchpoints_given"]["mode"] == "replaced":
        assert _paths(intake) <= set(given[_INTAKE]) | {_DIALOG}, intake["touchpoints"]
    else:
        assert intake["touchpoints_given"]["kept_proposed"], intake["touchpoints_given"]


# ---- over the map `gban code map` builds (GRPH-3141) ----------------------------------------

_ERRORS = "backend/app/errors.py"
_DELEGATION_TEST = "backend/tests/test_delegation_brief.py"

#: A repository shaped like this one where P87 reaches it. The handler reaches its service
#: through an import alias and raises an error from `errors.py`, as the real one does. The
#: service's own text never names the tool. `delegation.py` and its test quote the tool in
#: guidance text; the handler's file imports them and never calls them from this handler.
_REPO = {
    "backend/app/__init__.py": "",
    _ERRORS: (
        '"""Errors a service raises."""\n'
        "class Conflict(Exception):\n"
        "    pass\n"),
    _CONFIG: (
        '"""Settings read from the environment."""\n'
        "class Settings:\n"
        "    upstream_feedback_url: str = ''\n"
        "    database_url: str = ''\n"
        "settings = Settings()\n"),
    "backend/app/services/__init__.py": "",
    _UPSTREAM: (
        '"""Forwards a report to the maintainer intake."""\n'
        "from app.config import settings\n"
        "def target_host():\n"
        "    return settings.upstream_feedback_url\n"
        "def submit_upstream(title):\n"
        "    if not settings.upstream_feedback_url:\n"
        "        return {}\n"
        "    return {'request': {'id': title}}\n"),
    _DELEGATION: (
        '"""Delegation and the item brief."""\n'
        "from app.config import settings\n"
        "_FOUND_BUG_TEXT = 'a problem in Graphban goes upstream with report_graphban_issue'\n"
        "def brief():\n"
        "    return _FOUND_BUG_TEXT + settings.database_url\n"),
    _FLEET: (
        '"""Agents and the fleet clock."""\n'
        "from app.config import settings\n"
        "def claim():\n"
        "    return settings.database_url\n"),
    "backend/app/routers/__init__.py": "",
    _REPORTS: (
        '"""The in-app report route."""\n'
        "from app.services import upstream\n"
        "def report_issue(body):\n"
        "    return upstream.submit_upstream(body)\n"),
    _MCP: (
        '"""The MCP server: tool schemas and handlers."""\n'
        "from app import errors\n"
        "from app.services import delegation as delegation_svc\n"
        "from app.services import fleet as fleet_svc\n"
        "from app.services import upstream as up_svc\n"
        "def tool_claim_next(call):\n"
        "    return fleet_svc.claim()\n"
        "def tool_delegate(call):\n"
        "    return delegation_svc.brief()\n"
        "def tool_report_graphban_issue(call):\n"
        "    result = up_svc.submit_upstream(call['title'])\n"
        "    if not result:\n"
        "        raise errors.Conflict('upstream is not configured')\n"
        "    return {'ok': True, 'target': up_svc.target_host()}\n"),
    _DELEGATION_TEST: (
        '"""The brief says a problem in Graphban goes upstream with report_graphban_issue."""\n'
        "from app.services import delegation\n"
        "def test_the_brief_names_the_tool():\n"
        "    assert 'report_graphban_issue' in delegation.brief()\n"),
    "backend/tests/test_upstream.py": (
        '"""A report reaches the maintainer intake."""\n'
        "from app.services import upstream\n"
        "def test_a_blank_url_sends_nothing():\n"
        "    assert upstream.submit_upstream('t') == {}\n"),
}

_GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def _codemap():
    """`gban.codemap` from this checkout's `cli/`: the module the command runs."""
    cli_src = Path(__file__).resolve().parents[2] / "cli" / "src"
    if str(cli_src) not in sys.path:
        sys.path.insert(0, str(cli_src))
    from gban import codemap
    return codemap


def _built(tmp_path, files=None):
    """What `gban code map` reads from a repository holding `files` at HEAD."""
    for name, text in (files or _REPO).items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    for args in (("init", "-b", "main"), ("config", "core.autocrlf", "false"),
                 ("add", "-A"), ("commit", "-m", "init")):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "commit.gpgsign=false", *args],
                       check=True, capture_output=True, env={**os.environ, **_GIT_ENV})
    return _codemap().build(tmp_path)


class _Server:
    """The `client.call` that `gban` posts through, pointed at the test app."""

    def __init__(self, client, key):
        self.client, self.headers = client, {"X-API-Key": key}

    def call(self, method, path, body, timeout=None):
        reply = self.client.request(method, path, json=body, headers=self.headers)
        assert reply.status_code == 200, reply.text
        return reply.json()


def _dry_over(client, auth, body, built):
    """A dry run of decompose over the map the command sends: `plan` then `apply`, through
    the real `describe_code` tool. No node and no edge is written here by hand."""
    codemap = _codemap()
    prd = client.post("/api/prds", json={"title": "File Graphban bugs", "body": body},
                      headers=auth).json()
    key = client.post("/api/api-keys", headers=auth, json={
        "name": "gban-code-map", "project_id": prd["project_id"],
        "tool_tiers": ["codegraph"]}).json()["plaintext"]
    call = codemap.mcp_caller(_Server(client, key), prd["project_id"])
    sent = codemap.apply(call, built, codemap.plan(built, {}))
    assert sent["edges"] == len(built["edges"]), sent
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    return {p["section"]: p for p in dry["proposals"]}


def test_p87_over_the_map_gban_builds_places_the_service_for_the_tool_and_the_setting(
        client, auth, monkeypatch, tmp_path):
    """GRPH-3141 acceptance 3. `gban code map` sends the handler's `calls` edge and the
    service's `references` edge itself, so "Maintainer intake" gets `upstream.py` for
    `report_graphban_issue` and for `UPSTREAM_FEEDBACK_URL` with nothing written by hand.

    A file placed for two reasons shows the first, so `upstream.py` carries the tool's. The
    setting's is read from `config.py`, which no longer says its readers are not known, and
    from the next test, where the setting is the only thing named.

    Sabotage: drop the `py_refs.edges` call in `codemap.build` and `upstream.py` is gone
    from the intake.
    """
    _quiet_search(monkeypatch)
    built = _built(tmp_path)
    typed = {(e["src"], e["dst"], e["type"]) for e in built["edges"]}
    assert (f"{_MCP}::tool_report_graphban_issue", f"{_UPSTREAM}::submit_upstream",
            "calls") in typed
    field = f"{_CONFIG}::Settings.upstream_feedback_url"
    assert {src for src, dst, kind in typed if dst == field and kind != "owns"} == {_UPSTREAM}

    by = _dry_over(client, auth, _P87, built)

    intake = _paths(by[_INTAKE])
    evidence = by[_INTAKE]["touchpoint_evidence"]
    assert {_MCP, _UPSTREAM, _CONFIG} <= intake, evidence
    assert "`calls` edge from its handler `tool_report_graphban_issue`" in _why(
        by[_INTAKE], _UPSTREAM), evidence
    assert "`UPSTREAM_FEEDBACK_URL`" in _why(by[_INTAKE], _CONFIG), evidence
    assert "not known" not in _why(by[_INTAKE], _CONFIG), evidence
    assert "not known" not in _why(by[_INTAKE], _MCP), evidence
    assert not intake & {_DELEGATION, _DELEGATION_TEST, _FLEET}, evidence
    for section in (_SKILL, _HOOK):
        assert not _paths(by[section]) & {_MCP, _UPSTREAM, _DELEGATION, _DELEGATION_TEST}, (
            section, by[section]["touchpoint_evidence"])


def test_the_setting_alone_over_the_map_gban_builds_places_the_file_that_reads_it(
        client, auth, monkeypatch, tmp_path):
    """P87's blank-URL clause on its own, so the setting is the only reason a file is
    placed: `upstream.py` is there on the `references` edge the command sent."""
    _quiet_search(monkeypatch)
    by = _dry_over(client, auth, _SETTING_ONLY, _built(tmp_path))

    proposal = by["Blank URL"]
    paths = _paths(proposal)
    assert {_CONFIG, _UPSTREAM} <= paths, proposal["touchpoint_evidence"]
    assert ("the setting `UPSTREAM_FEEDBACK_URL`; the code graph holds a `references` edge "
            "from this file") in _why(proposal, _UPSTREAM), proposal["touchpoint_evidence"]
    assert not paths & {_DELEGATION, _FLEET, _MCP}, proposal["touchpoint_evidence"]


def test_p87_over_a_map_with_imports_and_owns_only_does_not_place_the_service(
        client, auth, monkeypatch, tmp_path):
    """The same repository as `gban code map` sent it before GRPH-3141: the handler and
    `config.py` are placed alone, and each says what is not known."""
    _quiet_search(monkeypatch)
    built = _built(tmp_path)
    built["edges"] = [e for e in built["edges"] if e["type"] in ("imports", "owns")]

    by = _dry_over(client, auth, _P87, built)

    intake = _paths(by[_INTAKE])
    evidence = by[_INTAKE]["touchpoint_evidence"]
    assert {_MCP, _CONFIG} <= intake, evidence
    assert _UPSTREAM not in intake, evidence
    assert "the service it calls is not known" in _why(by[_INTAKE], _MCP), evidence
    assert "the files that read it are not known" in _why(by[_INTAKE], _CONFIG), evidence

"""GRPH-3011 — `diagram_problems`: which diagram blocks in a body will not draw."""
from __future__ import annotations

from app.services.diagrams import diagram_problems

SKETCH_OK = ('{"shapes": [{"id": "a", "kind": "rectangle", "x": 0, "y": 0, "w": 10, "h": 10,'
             ' "label": "A", "style": {}}], "arrows": []}')


def test_a_body_with_no_diagram_has_no_problems():
    assert diagram_problems("## Heading\n\nprose\n\n```python\nprint(1)\n```\n") == []
    assert diagram_problems("") == [] and diagram_problems(None) == []


def test_a_sketch_missing_shapes_is_named_by_its_position_among_diagrams():
    body = ("```python\nx\n```\n\n```mermaid\nflowchart LR\n  A-->B\n```\n\n"
            "```sketch\n{\"arrows\": []}\n```\n")
    assert diagram_problems(body) == [
        {"block": 2, "lang": "sketch", "reason": "did not render: missing shapes"}]


def test_a_sketch_that_draws_is_clean():
    assert diagram_problems(f"```sketch\n{SKETCH_OK}\n```\n") == []


def test_mermaid_unknown_type_empty_and_unclosed():
    body = ("```mermaid\nflowchat LR\n  A-->B\n```\n"
            "```mermaid\n%% only a comment\n```\n"
            "```mermaid\n---\ntitle: t\n---\nsequenceDiagram\n  A->>B: hi\n```\n"
            "```mermaid\ngraph TD\n  A-->B\n")
    assert diagram_problems(body) == [
        {"block": 1, "lang": "mermaid", "reason": 'unknown diagram type "flowchat" on the first line'},
        {"block": 2, "lang": "mermaid", "reason": "the diagram is empty"},
        {"block": 4, "lang": "mermaid", "reason": "the fence is not closed"},
    ]


# ---- GRPH-3237 (PRD-157 "Diagram text"): the `%%` lines the canvas reads ----
from app.services.diagram_edit import DiagramError, rename_box  # noqa: E402
from app.services.diagrams import read_diagram  # noqa: E402

import pytest  # noqa: E402

MAP = "\n".join([
    "flowchart LR",
    '  subgraph server["Graphban server"]',
    '    subgraph front["Front end"]',
    '      web["Web app"]',
    "    end",
    '    api["API"]',
    "  end",
    '  browser["Browser"] -->|HTTPS| web',
    "  web --> api",
    "  style web fill:#eef",
    '  %% flow "A person signs in"',
    "  %%   1. browser > web: Opens the sign-in page on the web",
    "  %%   2. (screen) web > api: Sends the email and password",
    "  %%   3. api > web: Answers",
    "  %% base: @spec:stack@3.0",
])


def _shape(d):
    return (
        {k: (b.label, b.group) for k, b in d.boxes.items()},
        [(c.source, c.target, c.label) for c in d.connections],
        {k: (g.label, g.parent, g.members) for k, g in d.groups.items()},
        [(f.name, [(s.number, s.kind, s.source, s.target, s.text) for s in f.steps]) for f in d.flows],
        d.base,
    )


def test_a_flowchart_with_nested_groups_a_flow_and_a_base_reads_into_its_parts():
    d = read_diagram(MAP)
    assert d.problems == []
    boxes, conns, groups, flows, base = _shape(d)
    assert boxes == {"web": ("Web app", "front"), "api": ("API", "server"), "browser": ("Browser", None)}
    assert conns == [("browser", "web", "HTTPS"), ("web", "api", None)]
    assert groups == {"server": ("Graphban server", None, ["front", "api"]),
                      "front": ("Front end", "server", ["web"])}
    assert flows == [("A person signs in", [
        (1, None, "browser", "web", "Opens the sign-in page on the web"),
        (2, "screen", "web", "api", "Sends the email and password"),
        (3, None, "api", "web", "Answers")])]
    assert base == "@spec:stack@3.0"


def test_renaming_one_box_reads_back_the_same_and_changes_only_the_lines_naming_it():
    after = rename_box(MAP, "web", "frontend")
    before_d, after_d = _shape(read_diagram(MAP)), _shape(read_diagram(after))
    swap = lambda x: "frontend" if x == "web" else x  # noqa: E731
    boxes, conns, groups, flows, base = before_d
    assert after_d == (
        {swap(k): v for k, v in boxes.items()},
        [(swap(a), swap(b), lab) for a, b, lab in conns],
        {k: (lab, p, [swap(m) for m in ms]) for k, (lab, p, ms) in groups.items()},
        [(name, [(n, kind, swap(a), swap(b), t) for n, kind, a, b, t in steps]) for name, steps in flows],
        base,
    )
    old_lines, new_lines = MAP.split("\n"), after.split("\n")
    changed = [i + 1 for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b]
    assert len(old_lines) == len(new_lines)
    # The box's definition, its two connections, its style line and the three steps.
    assert changed == [4, 8, 9, 10, 12, 13, 14]
    # Step text and labels that say "web" are left as written.
    assert new_lines[11] == "  %%   1. browser > frontend: Opens the sign-in page on the web"


def test_rename_refuses_an_unknown_box_and_a_taken_name():
    with pytest.raises(DiagramError):
        rename_box(MAP, "nope", "x")
    with pytest.raises(DiagramError):
        rename_box(MAP, "web", "api")


def test_comment_line_problems_are_named_by_body_line():
    body = "\n".join([
        "Intro",
        "```mermaid",
        "flowchart LR",
        "  a --> b",
        "  c",
        '  %% flow "f"',
        "  %%   1. a > c: not connected",
        "  %%   2. a > zz: no such box",
        "  %%   4. (fax) a > b: wrong number and kind",
        "  %% just a note, ignored",
        "  %% group x",
        "```",
        "```mermaid",
        "stateDiagram-v2",
        "  A --> B",
        "  %% group g1: A, g2",
        "  %% group g2: B, g1",
        "  %% group g3: A, Q",
        "```",
    ])
    probs = [(p["block"], p["line"], p["reason"]) for p in diagram_problems(body)]
    assert probs == [
        (1, 7, 'step 1 goes from "a" to "c", which are not connected'),
        (1, 8, 'step 2 names "zz", which does not exist'),
        (1, 9, 'unknown step kind "fax" (use auto, device, email, screen)'),
        (1, 9, 'step 4 of flow "f" should be step 3'),
        (1, 11, "could not read the line: %% group x"),
        (2, 16, 'group "g1" contains itself'),
        (2, 17, 'group "g2" contains itself'),
        (2, 18, 'group "g3" names "Q", which does not exist'),
    ]


def test_a_step_outside_a_flow_and_a_second_base_are_problems():
    d = read_diagram("graph TD\n  a --> b\n  %% 1. a > b: x\n  %% base: one\n  %% base: two\n")
    assert d.problems == [{"line": 3, "reason": "step 1 is not under a %% flow line"},
                          {"line": 5, "reason": "the diagram names a second base"}]


def test_a_flow_step_between_unconnected_boxes_is_reported_by_line_and_the_write_is_stored(client, auth):
    key = client.post("/api/api-keys", json={"name": "diagram-text"}, headers=auth).json()["plaintext"]
    block = "\n".join(["```mermaid", "flowchart LR", "  a --> b", "  c",
                       '  %% flow "f"', "  %%   1. a > c: jumps", "```"])
    body = "## Goals\n\nShip it.\n\n" + block + "\n"

    def call(name, **args):
        res = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": name, "arguments": args}},
                          headers={"X-API-Key": key}).json()["result"]
        assert not res.get("isError"), res
        return res["structuredContent"]

    prd = call("create_prd", title="P", body=body, project_id="core")
    stored = call("get_prd", prd_id=prd["id"])["body"]
    line = stored.split("\n").index("  %%   1. a > c: jumps") + 1
    assert prd["diagram_problems"] == [{
        "block": 1, "lang": "mermaid", "line": line,
        "reason": 'step 1 goes from "a" to "c", which are not connected'}]
    assert block in stored

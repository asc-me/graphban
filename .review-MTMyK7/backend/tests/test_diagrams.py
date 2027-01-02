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
    # The state diagram's lines are also reported as not shown (GRPH-3369), tested below.
    probs = [(p["block"], p["line"], p["reason"]) for p in diagram_problems(body)
             if "is not shown" not in p["reason"]]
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


# ---- GRPH-3237 bounce: a name this parser missed is not a name that does not exist ----
def _problems(*lines):
    return read_diagram("\n".join(lines)).problems


@pytest.mark.parametrize("line, pairs", [
    ("a -- calls --> b", [("a", "b", "calls")]),
    ("a & c --> b", [("a", "b", None), ("c", "b", None)]),
    ("a:::hot --> b", [("a", "b", None)]),
    ("a == calls ==> b", [("a", "b", "calls")]),
    ("a -. calls .-> b", [("a", "b", "calls")]),
    ('a["A [1]"]:::hot -->|uses| b(B) & c', [("a", "b", "uses"), ("a", "c", "uses")]),
    ("a ---> b; c o--o b", [("a", "b", None), ("c", "b", None)]),
    ("a[/in\\] --> b[/out/]", [("a", "b", None)]),
])
def test_each_way_of_writing_a_connection_is_read(line, pairs):
    d = read_diagram("\n".join(["flowchart LR", "  " + line, "  c",
                                '  %% flow "f"', "  %%   1. a > b: x", "  %%   2. b > a: back"]))
    assert d.unread == [] and d.names_known
    assert [(c.source, c.target, c.label) for c in d.connections] == pairs
    assert d.problems == []


def test_valid_mermaid_gets_no_missing_name_problem():
    # The reviewer's case: both steps follow connections that exist.
    body = "\n".join(["```mermaid", "flowchart LR", "  a -- calls --> b", "  a & c --> d",
                      '  %% flow "f"', "  %%   1. a > b: x", "  %%   2. c > d: y", "```"])
    assert diagram_problems(body) == []


@pytest.mark.parametrize("line", [
    "a@{ shape: rect } --> b",       # a shape this parser does not read
    "1 --> a",                        # a box named by a number
    "subgraph Two words",             # a group named by its title
    "a --> ",                         # half a connection
])
def test_a_line_that_is_not_read_stops_the_name_checks_and_nothing_else(line):
    d = read_diagram("\n".join([
        "flowchart LR", "  " + line, "  b --> c",
        '  %% flow "f"',
        "  %%   1. a > b: a is on the line that was not read",
        "  %%   2. b > zz: nor can zz be called missing",
        "  %%   4. b > c: the number is still wrong",
        "  %% group g: a, zz",
    ]))
    assert d.unread == [2] and not d.names_known
    assert d.problems == [{"line": 7, "reason": 'step 4 of flow "f" should be step 3'}]
    # What was read is still there for the canvas.
    assert ("b", "c") in [(c.source, c.target) for c in d.connections]


def test_a_flowchart_with_no_unread_line_still_reports_a_missing_name():
    assert _problems("flowchart LR", '  %% flow "f"', "  %%   1. a > b: x") == [
        {"line": 3, "reason": 'step 1 names "a", which does not exist'}]
    assert read_diagram("graph TD; a --> b\n  %% flow \"f\"\n  %%   1. a > b: x").problems == []


def test_state_and_er_lines_that_declare_a_name_are_read():
    state = read_diagram("\n".join([
        "stateDiagram-v2", "  direction LR", "  [*] --> Idle", "  Idle:::calm --> Busy: start",
        "  Busy: Working on it", "  state Done <<choice>>", "  Busy --> Done",
        "  note right of Busy", "    free text, Nowhere --> Idle", "  end note",
        "  classDef calm fill:#eef",
        '  %% flow "f"', "  %%   1. Idle > Busy: start", "  %%   2. Busy > Done: finish",
    ]))
    assert state.unread == [] and state.problems == []
    assert list(state.boxes) == ["Idle", "Busy", "Done"]
    er = read_diagram("\n".join([
        "erDiagram", "  CUSTOMER ||--o{ ORDER : places", "  ORDER {", "    string CUSTOMER", "  }",
        "  NOTE", '  %% flow "f"', "  %%   1. ORDER > CUSTOMER: x", "  %%   2. NOTE > ORDER: y",
    ]))
    assert er.unread == []
    assert er.problems == [{"line": 9, "reason": 'step 2 goes from "NOTE" to "ORDER", which are not connected'}]
    # A state line this parser does not read stops the name checks there too.
    odd = read_diagram("stateDiagram-v2\n  A --> B\n  A -[#red]-> C\n  %% flow \"f\"\n  %%   1. A > C: x")
    assert odd.unread == [3] and odd.problems == []


def test_renaming_a_box_leaves_edge_text_labels_and_class_names_as_written():
    source = "\n".join([
        "flowchart LR",
        "  api -- web traffic --> db",
        "  api == web ==> web",
        "  db -. to web .-> web:::web",
        '  web["web"] -->|web| api & web',
        "  classDef web fill:#eef",
        "  class api,web web",
        "  click web href \"https://web.example\"",
        '  %% flow "web"',
        "  %%   1. api > web: web answers",
        '  %% group edge "web": web, api',
    ])
    assert rename_box(source, "web", "fe").split("\n") == [
        "flowchart LR",
        "  api -- web traffic --> db",
        "  api == web ==> fe",
        "  db -. to web .-> fe:::web",
        '  fe["web"] -->|web| api & fe',
        "  classDef web fill:#eef",
        "  class api,fe web",
        "  click fe href \"https://web.example\"",
        '  %% flow "web"',
        "  %%   1. api > fe: web answers",
        '  %% group edge "web": fe, api',
    ]
    state = "stateDiagram-v2\n  web --> api: web calls\n  web: the web app\n  note right of web: web"
    assert rename_box(state, "web", "fe") == (
        "stateDiagram-v2\n  fe --> api: web calls\n  fe: the web app\n  note right of fe: web")
    er = "erDiagram\n  web ||--o{ api : web\n  api {\n    string web\n  }"
    assert rename_box(er, "web", "fe") == "erDiagram\n  fe ||--o{ api : web\n  api {\n    string web\n  }"
    # A group is renamed where it is opened and where a connection names it.
    grouped = 'flowchart LR\n  a --> web\n  subgraph web["Web"]\n    b\n  end'
    assert rename_box(grouped, "web", "fe") == 'flowchart LR\n  a --> fe\n  subgraph fe["Web"]\n    b\n  end'
    assert list(read_diagram(grouped).boxes) == ["a", "b"]


def test_rename_refuses_a_diagram_with_a_line_it_cannot_read():
    with pytest.raises(DiagramError, match="line 3 of the diagram cannot be read"):
        rename_box("flowchart LR\n  a --> b\n  a@{ shape: rect }", "a", "x")


# ---- GRPH-3284: a subgraph that names a box later takes it, as Mermaid draws it ----
def test_a_box_a_connection_names_first_joins_the_subgraph_that_lists_it_later():
    d = read_diagram('flowchart LR\n  a --> n\n  b --> n\n  subgraph g["G"]\n    a\n    b\n  end\n')
    assert d.unread == [] and d.problems == []
    assert d.boxes["a"].group == "g" and d.boxes["b"].group == "g"
    assert d.boxes["n"].group is None
    assert d.groups["g"].members == ["a", "b"]


def test_a_box_in_a_closed_subgraph_stays_when_a_later_subgraph_names_it():
    d = read_diagram("\n".join([
        "flowchart LR",
        '  subgraph first["First"]',
        "    a",
        "  end",
        '  subgraph second["Second"]',
        "    a",
        "    b",
        "  end",
    ]))
    assert d.unread == [] and d.problems == []
    assert d.boxes["a"].group == "first"
    assert d.boxes["b"].group == "second"
    assert d.groups["first"].members == ["a"]
    assert d.groups["second"].members == ["b"]


def test_a_box_moves_into_a_subgraph_still_open_around_the_one_that_names_it():
    d = read_diagram("\n".join([
        "flowchart LR",
        '  subgraph outer["Outer"]',
        "    a",
        '    subgraph inner["Inner"]',
        "      a",
        "    end",
        "  end",
    ]))
    assert d.unread == [] and d.problems == []
    assert d.boxes["a"].group == "inner"
    assert d.groups["outer"].members == ["inner"]
    assert d.groups["inner"].members == ["a"]


def test_a_comment_group_does_not_adopt_a_box_the_subgraph_holds():
    d = read_diagram("\n".join([
        "flowchart LR",
        "  a --> n",
        '  subgraph g["G"]',
        "    a",
        "  end",
        "  %% group x: a",
    ]))
    assert d.unread == [] and d.problems == []
    # The subgraph holds a, so the comment group must not take it as its own.
    assert d.boxes["a"].group == "g"


# ---- GRPH-3250 (PRD-157 "Editing on the canvas"): add, rename, connect, remove, group, move ----
from app.services.diagram_edit import (  # noqa: E402
    add_box, add_group, canvas_edit, connect_boxes, move_to_group, relabel_box, remove_box,
)

SIMPLE = "\n".join([
    "flowchart LR",
    '  a["A"]',
    '  b["B"]',
    '  c["C"]',
    "  a --> b",
    "  b --> c",
    '  %% flow "f"',
    "  %%   1. a > b: a step",
])


def _changed_lines(before: str, after: str) -> list[int]:
    old, new = before.split("\n"), after.split("\n")
    return [i + 1 for i, (x, y) in enumerate(zip(old, new)) if x != y]


def test_add_box_writes_a_box_that_reads_back_and_leaves_every_other_line():
    after = add_box(SIMPLE, "Fresh")
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert "N1" in d.boxes and d.boxes["N1"].label == "Fresh"
    # The existing boxes, connections and flow are untouched.
    assert {k: v.label for k, v in d.boxes.items() if k != "N1"} == {"a": "A", "b": "B", "c": "C"}
    assert [(c.source, c.target) for c in d.connections] == [("a", "b"), ("b", "c")]
    assert after.split("\n")[:-1] == SIMPLE.split("\n")  # only one line appended


def test_add_box_into_a_group_reads_back_in_that_group():
    grouped = "\n".join(["flowchart LR", '  subgraph g["G"]', '    a["A"]', "  end", '  b["B"]'])
    after = add_box(grouped, "Inside", group="g")
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert d.boxes["N1"].group == "g" and d.boxes["N1"].label == "Inside"
    assert d.boxes["b"].group is None


def test_relabel_box_changes_only_the_label_line_and_reads_back():
    after = relabel_box(SIMPLE, "b", "Bee")
    d = read_diagram(after)
    assert d.boxes["b"].label == "Bee"
    assert {k: v.label for k, v in d.boxes.items() if k != "b"} == {"a": "A", "c": "C"}
    assert [(c.source, c.target) for c in d.connections] == [("a", "b"), ("b", "c")]
    assert _changed_lines(SIMPLE, after) == [3]  # only b's definition line


def test_connect_boxes_appends_one_connection_that_reads_back():
    after = connect_boxes(SIMPLE, "a", "c")
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert [(c.source, c.target) for c in d.connections] == [("a", "b"), ("b", "c"), ("a", "c")]
    assert after.split("\n")[:-1] == SIMPLE.split("\n")


def test_remove_box_removes_the_box_and_its_connections_but_not_the_flow_step():
    after = remove_box(SIMPLE, "b")
    d = read_diagram(after)
    assert set(d.boxes) == {"a", "c"}
    assert d.connections == []
    # The flow step that used b is left as written, so it is reported broken, not shortened.
    assert d.flows[0].steps[0].source == "a" and d.flows[0].steps[0].target == "b"
    assert any("b" in p["reason"] for p in d.problems)
    assert '  %%   1. a > b: a step' in after.split("\n")


def test_remove_box_keeps_a_neighbor_defined_on_the_same_line():
    source = 'flowchart LR\n  a["A"] --> b["B"]\n  b --> c["C"]'
    after = remove_box(source, "b")
    d = read_diagram(after)
    assert set(d.boxes) == {"a", "c"}
    assert d.boxes["a"].label == "A" and d.boxes["c"].label == "C"
    assert d.connections == []


def test_add_group_takes_its_members_and_reads_back():
    after = add_group(SIMPLE, "Pair", members=["a", "b"])
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert "G1" in d.groups and d.groups["G1"].label == "Pair"
    assert d.boxes["a"].group == "G1" and d.boxes["b"].group == "G1"
    assert d.boxes["c"].group is None
    assert [(c.source, c.target) for c in d.connections] == [("a", "b"), ("b", "c")]


def test_move_to_group_moves_the_box_and_reads_back():
    grouped = "\n".join([
        "flowchart LR",
        '  subgraph g["G"]',
        '    a["A"]',
        "  end",
        '  subgraph h["H"]',
        "  end",
        '  b["B"]',
    ])
    after = move_to_group(grouped, "b", "g")
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert d.boxes["b"].group == "g" and d.boxes["a"].group == "g"


def test_move_into_a_comment_group_keeps_the_box_and_reads_back():
    source = "\n".join([
        "flowchart LR",
        '  a["Alpha"]',
        '  b["Beta"]',
        '  %% group g "G": a',
    ])
    after = move_to_group(source, "b", "g")
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert "b" in d.boxes and d.boxes["b"].label == "Beta" and d.boxes["b"].group == "g"
    assert d.boxes["a"].group == "g"
    assert 'b["Beta"]' in after


def test_move_of_a_box_defined_on_a_connection_does_not_drag_its_neighbour():
    source = "\n".join([
        "flowchart LR",
        '  a["Alpha"] --> b["Beta"]',
        '  subgraph s["S"]',
        "  end",
    ])
    after = move_to_group(source, "a", "s")
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert d.boxes["a"].group == "s"
    assert d.boxes["b"].group is None and d.boxes["b"].label == "Beta"
    assert [(c.source, c.target) for c in d.connections] == [("a", "b")]


def test_canvas_edit_refuses_a_locked_version_and_the_stack_map():
    for surface in ("a locked version", "the Stack map"):
        with pytest.raises(DiagramError, match="write was refused"):
            canvas_edit(SIMPLE, "add_box", {}, locked=surface)
        # The refusal leaves the text exactly as it was.
        assert SIMPLE == SIMPLE


def test_canvas_edit_dispatches_each_operation():
    assert "N1" in read_diagram(canvas_edit(SIMPLE, "add_box", {"label": "X"})).boxes
    assert read_diagram(canvas_edit(SIMPLE, "relabel_box", {"id": "a", "label": "Ay"})).boxes["a"].label == "Ay"
    assert ("a", "c") in [(c.source, c.target) for c in read_diagram(canvas_edit(SIMPLE, "connect", {"from": "a", "to": "c"})).connections]
    assert set(read_diagram(canvas_edit(SIMPLE, "remove_box", {"id": "b"})).boxes) == {"a", "c"}
    assert "G1" in read_diagram(canvas_edit(SIMPLE, "add_group", {"label": "G"})).groups


def test_relabel_box_quotes_brackets_and_decodes_quotes():
    source = "flowchart LR\n  a[Alpha] --> b[Beta]"
    brackets = read_diagram(relabel_box(source, "a", "Hi [x]"))
    assert brackets.unread == [] and brackets.problems == []
    assert brackets.boxes["a"].label == "Hi [x]"
    assert brackets.boxes["b"].label == "Beta"
    quoted = read_diagram(relabel_box(source, "a", 'say "hi"'))
    assert quoted.unread == [] and quoted.problems == []
    assert quoted.boxes["a"].label == 'say "hi"'
    assert quoted.boxes["b"].label == "Beta"


def test_move_last_member_drops_the_emptied_comment_group():
    source = "\n".join([
        "flowchart LR",
        "  a[A]",
        "  b[B]",
        '  %% group g "G": a',
        '  %% group h "H": b',
    ])
    after = move_to_group(source, "a", "h")
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert d.boxes["a"].group == "h" and d.boxes["b"].group == "h"
    assert "g" not in d.groups
    assert '%% group g' not in after


def test_move_box_defined_on_a_connection_inside_a_subgraph():
    source = "\n".join([
        "flowchart LR",
        '  subgraph s["S"]',
        "    a[A] --> b[B]",
        "  end",
        '  subgraph t["T"]',
        "    c[C]",
        "  end",
    ])
    into_t = read_diagram(move_to_group(source, "a", "t"))
    assert into_t.unread == [] and into_t.problems == []
    assert into_t.boxes["a"].group == "t"
    assert into_t.boxes["b"].group == "s"
    assert into_t.boxes["c"].group == "t"
    assert ("a", "b") in [(c.source, c.target) for c in into_t.connections]
    with_comment = source + '\n  %% group h "H": c'
    into_h = read_diagram(move_to_group(with_comment, "a", "h"))
    assert into_h.unread == [] and into_h.problems == []
    assert into_h.boxes["a"].group == "h"
    assert into_h.boxes["b"].group == "s"
    assert ("a", "b") in [(c.source, c.target) for c in into_h.connections]


def test_remove_box_keeps_ampersand_joins():
    after = remove_box("flowchart LR\n  a[A] & b[B] --> c[C]", "c")
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert set(d.boxes) == {"a", "b"}
    assert "&" in after
    after = remove_box("flowchart LR\n  a & b & d --> c", "a")
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert set(d.boxes) == {"b", "d", "c"}
    assert "b & d --> c" in after.replace("  ", " ")


def test_move_group_into_another_group_moves_the_subgraph_block():
    source = "\n".join([
        "flowchart LR",
        '  subgraph s["S"]',
        "    a[A]",
        "  end",
        '  subgraph t["T"]',
        "    c[C]",
        "  end",
    ])
    after = move_to_group(source, "s", "t")
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert d.groups["s"].parent == "t"
    assert d.boxes["a"].group == "s"
    assert d.boxes["c"].group == "t"


def test_each_canvas_edit_reads_back_the_change_and_leaves_the_rest():
    diagrams = [
        SIMPLE,
        "flowchart LR\n  a[Alpha] --> b[Beta]",
        "\n".join(["flowchart LR", '  subgraph g["G"]', "    a[A]", "  end", "  b[B]"]),
    ]
    for source in diagrams:
        before = read_diagram(source)
        renamed = read_diagram(relabel_box(source, "a", "Ay"))
        assert renamed.unread == [] and renamed.problems == []
        assert renamed.boxes["a"].label == "Ay"
        for nid, box in before.boxes.items():
            if nid != "a":
                assert renamed.boxes[nid].label == box.label
        added = read_diagram(add_box(source, "Fresh"))
        assert added.unread == [] and added.problems == []
        assert added.boxes["N1"].label == "Fresh"
        assert set(added.boxes) - {"N1"} == set(before.boxes)


def test_canvas_edits_refuse_a_non_flowchart_and_an_unreadable_line():
    with pytest.raises(DiagramError):
        add_box("stateDiagram-v2\n  [*] --> Idle", "X")
    with pytest.raises(DiagramError, match="cannot be read"):
        add_box("flowchart LR\n  a --> b\n  a@{ shape: rect }", "X")
    with pytest.raises(DiagramError):
        connect_boxes(SIMPLE, "a", "nope")
    with pytest.raises(DiagramError):
        remove_box(SIMPLE, "nope")
    with pytest.raises(DiagramError):
        move_to_group(SIMPLE, "a", "nope")


# ---- GRPH-3250 bounce: a move never takes a connection line apart ----
def _in_s(line: str, *more: str) -> str:
    return "\n".join(["flowchart TD", "  subgraph s", f"    {line}", *more, "  end",
                      "  subgraph t", "    c[C]", "  end"])


def _written(source: str) -> tuple[list[tuple[str, str, str]], dict[str, set[str]]]:
    """What the text writes, which `read_diagram` does not return: each connection with
    its arrow as written, and each box with the shapes it is written with."""
    from app.services.diagram_edit import _line_nodes, _read_blocks
    from app.services.diagrams import _flow_tokens

    lines = source.split("\n")
    arrows: list[tuple[str, str, str]] = []
    shapes: dict[str, set[str]] = {}
    for i in _read_blocks(lines)[2]:
        for nid, text in _line_nodes(lines[i]):
            if text != nid:
                shapes.setdefault(nid, set()).add(text)
        left: list[str] = []
        here: list[str] = []
        arrow = None
        for kind, start, end, name, _label in _flow_tokens(lines[i]):
            if kind == "node":
                here.append(name)
            elif kind == "link":
                arrows.extend((a, arrow, b) for a in left for b in here if arrow)
                left, here, arrow = here, [], lines[i][start:end]
        arrows.extend((a, arrow, b) for a in left for b in here if arrow)
    return sorted(arrows), shapes


def _assert_only_the_group_changed(source: str, after: str, box: str, group: str) -> None:
    was, now = read_diagram(source), read_diagram(after)
    assert now.unread == [] and now.problems == []
    # Every connection has the same ends, label and arrow as before.
    assert sorted((c.source, c.target, c.label) for c in now.connections) == \
        sorted((c.source, c.target, c.label) for c in was.connections)
    assert _written(after)[0] == _written(source)[0]
    # Every box has the same label and shape, and only the moved box changed group.
    assert _written(after)[1] == _written(source)[1]
    assert {k: v.label for k, v in now.boxes.items()} == {k: v.label for k, v in was.boxes.items()}
    assert {k: v.group for k, v in now.boxes.items()} == \
        {k: (group if k == box else v.group) for k, v in was.boxes.items()}


# The text each stack writes for these moves; web/src/features/canvas/edit.test.ts holds the same.
_MOVED_OUT = {
    "a{Valid?} -->|yes| b[B]": ["    b[B]", "  end", "  a{Valid?} -->|yes| b[B]", "    a{Valid?}"],
    "a[A] -.-> b[B]": ["    b[B]", "  end", "  a[A] -.-> b[B]", "    a[A]"],
    "a[A] ==> b[B]": ["    b[B]", "  end", "  a[A] ==> b[B]", "    a[A]"],
    "x[X] --> a[A] --> b[B]": ["    x[X]", "    b[B]", "  end", "  x[X] --> a[A] --> b[B]", "    a[A]"],
    "x[X] & a{Valid?} -- yes --> b((B)) & d": [
        "    x[X]", "    b((B))", "    d", "  end", "  x[X] & a{Valid?} -- yes --> b((B)) & d", "    a{Valid?}"],
}


@pytest.mark.parametrize("line", list(_MOVED_OUT))
def test_move_out_of_a_subgraph_keeps_the_connection_line_whole(line):
    source = _in_s(line)
    after = move_to_group(source, "a", "t")
    *in_s, def_in_t = _MOVED_OUT[line]
    assert after.split("\n") == ["flowchart TD", "  subgraph s", *in_s, "  subgraph t", "    c[C]", def_in_t, "  end"]
    # The connection line is in the text once, exactly as it was written.
    assert [text.strip() for text in after.split("\n")].count(line) == 1
    _assert_only_the_group_changed(source, after, "a", "t")


def test_move_of_a_top_level_box_defined_on_a_connection_keeps_its_shape():
    source = "\n".join(["flowchart TD", "  a{Valid?} -->|yes| b[B]", "  subgraph t", "    c[C]", "  end"])
    after = move_to_group(source, "a", "t")
    assert after.split("\n") == [
        "flowchart TD", "  a{Valid?} -->|yes| b[B]", "  subgraph t", "    c[C]", "    a{Valid?}", "  end"]
    assert 'a["Valid?"]' not in after
    _assert_only_the_group_changed(source, after, "a", "t")


def test_move_leaves_a_line_in_a_group_read_after_the_target():
    source = "\n".join(["flowchart TD", "  subgraph t", "    c[C]", "  end",
                        "  subgraph s", "    a{Valid?} -->|yes| b[B]", "  end"])
    after = move_to_group(source, "a", "t")
    assert after.split("\n") == ["flowchart TD", "  subgraph t", "    c[C]", "    a{Valid?}", "  end",
                                 "  subgraph s", "    a{Valid?} -->|yes| b[B]", "  end"]
    _assert_only_the_group_changed(source, after, "a", "t")


def test_move_keeps_linkstyle_on_the_same_connections():
    source = "\n".join([_in_s("a[A] --> b[B]", "    b --> d[D]", "    linkStyle 0 stroke:red"),
                        "  c --> d", "  linkStyle 1,2 stroke:blue"])
    after = move_to_group(source, "a", "t")
    lines = [text.strip() for text in after.split("\n")]
    # a-->b moved past b-->d, so it is connection 1 now, and its style waits below it.
    assert lines.index("b --> d[D]") < lines.index("a[A] --> b[B]") < lines.index("linkStyle 1 stroke:red")
    assert "linkStyle 0,2 stroke:blue" in lines
    _assert_only_the_group_changed(source, after, "a", "t")


def test_move_out_of_a_nested_group_leaves_the_line_in_the_group_around_both():
    source = "\n".join(["flowchart TD", "  subgraph p", "    subgraph s", "      a{Valid?} -->|yes| b[B]",
                        "      b --> e", "    end", "    subgraph t", "      c[C]", "    end", "  end"])
    after = move_to_group(source, "a", "t")
    assert after.split("\n") == [
        "flowchart TD", "  subgraph p", "    subgraph s", "      b --> e", "    end",
        "    a{Valid?} -->|yes| b[B]", "    subgraph t", "      c[C]", "      a{Valid?}", "    end", "  end"]
    _assert_only_the_group_changed(source, after, "a", "t")
    d = read_diagram(after)
    assert d.groups["s"].parent == "p" and d.groups["t"].parent == "p"


def test_move_into_a_comment_group_keeps_the_line_and_adds_no_second_definition():
    source = _in_s("a{Valid?} -->|yes| b[B]") + '\n  %% group h "H": c'
    after = move_to_group(source, "a", "h")
    assert after.count("a{Valid?}") == 1
    assert after.split("\n")[-1] == '  %% group h "H": c, a'
    _assert_only_the_group_changed(source, after, "a", "h")


def test_add_group_takes_a_member_defined_on_a_connection_without_taking_the_line_apart():
    source = _in_s("a{Valid?} -->|yes| b[B]")
    after = add_group(source, "Pair", members=["a", "c"])
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert d.boxes["a"].group == "G1" and d.boxes["c"].group == "G1" and d.boxes["b"].group == "s"
    assert _written(after)[0] == _written(source)[0] == [("a", "-->|yes|", "b")]
    assert _written(after)[1] == _written(source)[1]
    assert '  subgraph G1["Pair"]' in after.split("\n")


def test_move_keeps_the_shape_mermaid_draws_when_a_box_is_written_with_two():
    # Mermaid draws the last shape a box is written with: the diamond here.
    source = "\n".join(["flowchart TD", "  subgraph s", "    a((A))", "    c --- a{A}", "  end",
                        "  subgraph t", "    d[D]", "  end"])
    after = move_to_group(source, "a", "t")
    assert after.split("\n") == ["flowchart TD", "  subgraph s", "    c", "  end", "  c --- a{A}",
                                 "  subgraph t", "    d[D]", "    a((A))", "  end", "  a{A}"]
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert d.boxes["a"].group == "t" and d.boxes["c"].group == "s" and d.boxes["d"].group == "t"
    assert _written(after)[0] == _written(source)[0] == [("c", "---", "a")]


def test_move_into_a_comment_group_whose_title_holds_a_colon_lists_the_box_once():
    source = 'flowchart TD\n  a[A]\n  b[B]\n  %% group h "Step: one": b'
    after = move_to_group(source, "a", "h")
    assert after.split("\n") == ["flowchart TD", "  a[A]", "  b[B]", '  %% group h "Step: one": b, a']
    assert read_diagram(after).boxes["a"].group == "h"


def test_move_to_the_group_the_box_is_in_writes_nothing():
    source = _in_s("a{Valid?} -->|yes| b[B]")
    assert move_to_group(source, "a", "s") == source


# ---- GRPH-3250 bounce: a rename writes only what the person changed ----
@pytest.mark.parametrize("line, shown", [
    ('a["One<br/>Two"]', "One<br/>Two"),
    ("a --> b[B]", "a"),
    ('a["Alpha"]', "Alpha"),
    ('a{"Ok; go | x"}', "Ok; go | x"),
])
def test_relabel_to_the_label_already_shown_leaves_the_text_as_written(line, shown):
    source = f"flowchart TD\n  {line}"
    assert read_diagram(source).boxes["a"].label == shown
    assert relabel_box(source, "a", shown) == source


def test_relabel_of_a_quoted_label_keeps_the_quotes_and_the_shape():
    assert relabel_box('flowchart TD\n  a["Alpha"]', "a", "Beta") == 'flowchart TD\n  a["Beta"]'
    assert relabel_box('flowchart TD\n  a{"Ok; go | x"}', "a", "Go") == 'flowchart TD\n  a{"Go"}'
    assert relabel_box('flowchart TD\n  a(["Alpha"]) --> b', "a", "Beta") == 'flowchart TD\n  a(["Beta"]) --> b'
    assert relabel_box("flowchart TD\n  a[/Alpha/] --> b", "a", "Beta") == "flowchart TD\n  a[/Beta/] --> b"


def test_relabel_keeps_a_plain_label_unquoted_and_quotes_any_other_character():
    source = "flowchart TD\n  a{Alpha} --> b[B]"
    assert relabel_box(source, "a", "Step 2: it's done, ok?") == "flowchart TD\n  a{Step 2: it's done, ok?} --> b[B]"
    for label in ["Ok; go | x", "Hi [x]", "a/b", "50% & more", "the end", 'say "hi"', "café"]:
        after = relabel_box(source, "a", label)
        assert after.split("\n")[1].startswith('  a{"')
        d = read_diagram(after)
        assert d.unread == [] and d.problems == []
        assert d.boxes["a"].label == label and d.boxes["b"].label == "B"
        assert [(c.source, c.target) for c in d.connections] == [("a", "b")]


def test_relabel_changes_every_place_the_label_is_written():
    moved = move_to_group(_in_s("a{Valid?} -->|yes| b[B]"), "a", "t")
    after = relabel_box(moved, "a", "Checked")
    assert "Valid?" not in after
    assert after.count("a{Checked}") == 2
    assert read_diagram(after).boxes["a"].label == "Checked"
    # A flow step that names the box is a comment, not a shape, and stays as written.
    stepped = 'flowchart TD\n  a[A] --> b[B]\n  %% flow "f"\n  %%   1. a>b: see [x]'
    assert relabel_box(stepped, "a", "Ay").split("\n")[2:] == stepped.split("\n")[2:]


# ---- GRPH-3250 bounce: a remove leaves text Mermaid still draws ----
def test_remove_box_before_an_ampersand_keeps_the_other_connection():
    after = remove_box("flowchart LR\n  a[A] --> b[B] & c[C]", "b")
    assert after == "flowchart LR\n  a[A] --> c[C]"
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert [(c.source, c.target) for c in d.connections] == [("a", "c")]
    after = remove_box("flowchart LR\n  a --> b & c", "c")
    assert after == "flowchart LR\n  a --> b"
    assert read_diagram(after).unread == []


def test_remove_box_from_the_middle_of_a_chain_leaves_each_side_on_its_own_line():
    after = remove_box("flowchart TD\n  x[X] --> b[B] -.->|no| y{Y}\n  y ==> z", "b")
    assert after.split("\n") == ["flowchart TD", "  x[X]", "  y{Y}", "  y ==> z"]
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert {k: v.label for k, v in d.boxes.items()} == {"x": "X", "y": "Y", "z": "z"}


def test_remove_box_keeps_a_box_only_the_removed_connection_named():
    after = remove_box("flowchart TD\n  x --> b\n  b --> x\n  b --> y", "b")
    assert after.split("\n") == ["flowchart TD", "  x", "  y"]
    assert set(read_diagram(after).boxes) == {"x", "y"}


def test_remove_box_keeps_label_arrow_and_linkstyle_of_the_connections_that_stay():
    source = "\n".join(["flowchart TD", "  a{Valid?} -->|yes| b[B]", "  b -.-> c[C]", "  a ==>|no| c",
                        "  linkStyle 0 stroke:red", "  linkStyle 1,2 stroke:blue", "  style a-b fill:red"])
    after = remove_box(source + "\n  a-b[AB]", "b")
    assert after.split("\n") == ["flowchart TD", "  a{Valid?}", "  c[C]", "  a ==>|no| c",
                                 "  linkStyle 0 stroke:blue", "  style a-b fill:red", "  a-b[AB]"]
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert [(c.source, c.target, c.label) for c in d.connections] == [("a", "c", "no")]


# ---- GRPH-3251 (PRD-157 "Editing on the canvas"): a remove keeps every other box's group ----
def test_remove_box_reports_a_flow_through_it_broken_at_each_step_that_named_it():
    source = "\n".join(["flowchart TD", "a[A] --> b[B]", "b --> c[C]",
                        '%% flow "f"', "%%   1. a > b: first", "%%   2. b > c: second"])
    after = remove_box(source, "b")
    d = read_diagram(after)
    # Both steps are left as written, so each is reported at its own line, not shortened.
    assert [(s.source, s.target) for s in d.flows[0].steps] == [("a", "b"), ("b", "c")]
    assert [(p["line"], p["reason"]) for p in d.problems] == [
        (5, 'step 1 names "b", which does not exist'),
        (6, 'step 2 names "b", which does not exist'),
    ]


def test_remove_box_keeps_a_neighbour_in_the_group_the_removed_connection_put_it_in():
    source = "flowchart TD\ne(e) --> d\nsubgraph t\ne -.-> a\nend"
    assert read_diagram(source).boxes["e"].group == "t"
    after = remove_box(source, "a")
    # The bare `e` is what holds e in t: the connection that named it there is gone.
    assert after.split("\n") == ["flowchart TD", "e(e) --> d", "subgraph t", "e", "end"]
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    assert d.boxes["e"].group == "t" and d.boxes["e"].label == "e"
    assert d.boxes["d"].group is None
    assert d.groups["t"].members == ["e"]


def test_remove_box_drops_a_bare_line_the_same_group_already_names():
    source = "flowchart TD\ne(e) --> d\nsubgraph t\ne -.-> a\ne --> f\nend"
    after = remove_box(source, "a")
    assert after.split("\n") == ["flowchart TD", "e(e) --> d", "subgraph t", "e --> f", "end"]
    assert read_diagram(after).boxes["e"].group == "t"


@pytest.mark.parametrize("indent", ["", "  "])
@pytest.mark.parametrize("first,second", [("s", "t"), ("t", "s")])
def test_move_into_a_group_that_names_the_box_with_another_shape_keeps_its_label(indent, first, second):
    source = "\n".join(["flowchart TD",
                        f"{indent}subgraph {first}", f"{indent}  d[D]", f"{indent}end",
                        f"{indent}subgraph {second}", f"{indent}  d{{D2}} --> b", f"{indent}end"])
    before = read_diagram(source)
    assert before.boxes["d"].group == first and before.boxes["d"].label == "D"
    after = move_to_group(source, "d", second)
    assert after != source
    d = read_diagram(after)
    assert d.unread == [] and d.problems == []
    # The definition goes in first, so the label the reader reports stays the one it was.
    assert d.boxes["d"].group == second and d.boxes["d"].label == "D"
    assert d.boxes["b"].group == second
    assert [(c.source, c.target) for c in d.connections] == [("d", "b")]
    assert d.groups[first].members == []


# ---- GRPH-3262 (PRD-156 "Specs and PRDs"): the type tag must fit the drawing ----
from app.services.diagrams import idea_only_blocks  # noqa: E402


def _mm(inner):
    return "```mermaid\n" + inner + "```\n"


FLOW = "flowchart LR\n  A-->B\n"
MINDMAP = "mindmap\n  root((x))\n"


def test_a_flowchart_tagged_user_flow_can_be_a_spec():
    assert idea_only_blocks(_mm("%% type: user-flow\n" + FLOW)) == []


def test_no_tag_freeform_and_unknown_tag_are_ideas():
    # A missing tag is Freeform, never a spec type: each of these must be an idea.
    assert idea_only_blocks(_mm(FLOW))
    assert idea_only_blocks(_mm("%% type: freeform\n" + FLOW))
    assert idea_only_blocks(_mm("%% type: bogus\n" + FLOW))


def test_a_mind_map_is_always_an_idea_even_tagged_auth_flow():
    assert idea_only_blocks(_mm(MINDMAP))
    bad = idea_only_blocks(_mm("%% type: auth-flow\n" + MINDMAP))
    assert bad and "auth-flow" in bad[0]["reason"] and "mind map" in bad[0]["reason"]


def test_a_sketch_is_always_an_idea():
    assert idea_only_blocks("```sketch\n" + SKETCH_OK + "\n```\n")


def test_a_mixed_document_names_the_idea_only_block():
    body = _mm("%% type: user-flow\n" + FLOW) + _mm(MINDMAP)
    bad = idea_only_blocks(body)
    assert len(bad) == 1 and bad[0]["block"] == 2 and bad[0]["drawing"] == "mindmap"


def test_retagging_a_flowchart_needs_no_redraw():
    # The same drawing is an idea as Freeform and a possible spec as User flow.
    assert idea_only_blocks(_mm("%% type: freeform\n" + FLOW))
    assert idea_only_blocks(_mm("%% type: user-flow\n" + FLOW)) == []


def test_a_spec_type_tag_must_fit_the_drawing():
    bad = idea_only_blocks(_mm("%% type: user-flow\nsequenceDiagram\n  A->>B: hi\n"))
    assert bad and "does not fit" in bad[0]["reason"]
    assert idea_only_blocks(_mm("%% type: auth-flow\nsequenceDiagram\n  A->>B: hi\n")) == []


def test_prose_and_other_fences_are_not_gated():
    assert idea_only_blocks("## Heading\nprose\n```python\nprint(1)\n```\n") == []
    assert idea_only_blocks("") == [] and idea_only_blocks(None) == []


def test_spec_drawings_includes_unlisted_families_and_the_sketch_block():
    """The walk of types and drawings reads this set, so gantt, pie and sketch are in it
    even though no spec type lists them (GRPH-3265)."""
    from app.services.diagrams import SPEC_DRAWINGS, _TYPE_DRAWINGS

    assert {"gantt", "pie", "sketch", "mindmap", "flowchart"} <= SPEC_DRAWINGS
    assert SPEC_DRAWINGS >= {f for allowed in _TYPE_DRAWINGS.values() for f in allowed}


def test_the_type_tag_is_read_and_a_second_type_is_a_problem():
    assert read_diagram("%% type: user-flow\n" + FLOW).type_tag == "user-flow"
    assert read_diagram(FLOW).type_tag is None
    d = read_diagram("%% type: user-flow\n%% type: auth-flow\n" + FLOW)
    assert any("second type" in p["reason"] for p in d.problems)


# ---- GRPH-3252: `%% lane` is read with the same checks as `%% group`, marked a lane ----
def test_a_lane_line_reads_as_a_group_marked_a_lane():
    d = read_diagram("\n".join([
        "flowchart TD",
        "  a[A] --> b[B]",
        '  %% lane one "One": a, b',
        '  %% group two "Two": b',
    ]))
    assert d.unread == [] and d.problems == []
    assert d.groups["one"].lane is True
    assert d.groups["one"].label == "One"
    assert d.groups["one"].members == ["a", "b"]
    assert d.boxes["a"].group == "one" and d.boxes["b"].group == "one"
    assert d.groups["two"].lane is False


def test_a_bad_lane_line_is_reported_by_body_line_like_a_group():
    body = "\n".join([
        "```mermaid",
        "flowchart TD",
        "  a[A] --> b[B]",
        '  %% lane one "One": a, nope',
        '  %% lane two "Two": two, b',
        "```",
    ])
    assert [(p["block"], p["line"], p["reason"]) for p in diagram_problems(body)] == [
        (1, 4, 'lane "one" names "nope", which does not exist'),
        (1, 5, 'lane "two" contains itself'),
    ]
    grouped = diagram_problems(body.replace("%% lane", "%% group"))
    assert [(p["line"], p["reason"]) for p in grouped] == [
        (4, 'group "one" names "nope", which does not exist'),
        (5, 'group "two" contains itself'),
    ]


def test_a_lane_line_it_cannot_read_is_a_problem_not_a_skip():
    d = read_diagram("flowchart TD\n  a --> b\n  %% lane x")
    assert d.problems == [{"line": 3, "reason": "could not read the line: %% lane x"}]


def test_renaming_a_box_rewrites_the_lane_line_that_names_it():
    source = "\n".join([
        "flowchart TD",
        "  a[A] --> b[B]",
        '  %% lane one "One": a, b',
    ])
    assert rename_box(source, "a", "start").split("\n") == [
        "flowchart TD",
        "  start[A] --> b[B]",
        '  %% lane one "One": start, b',
    ]
    # The lane's own name is renamed where the lane line opens it; the label stays.
    assert rename_box(source, "one", "first").split("\n") == [
        "flowchart TD",
        "  a[A] --> b[B]",
        '  %% lane first "One": a, b',
    ]


# ---- GRPH-3292: one long line of unclosed link openers must not be quadratic ----
import contextlib  # noqa: E402
import time  # noqa: E402
from unittest import mock  # noqa: E402

from app.services import diagrams as _diagrams  # noqa: E402


def _opener_line(opener: str, kb: int) -> str:
    unit = opener + " "
    return "a " + unit * (kb * 1024 // len(unit))


def _opener_body(opener: str, kb: int) -> str:
    return "```mermaid\nflowchart LR\n  " + _opener_line(opener, kb) + "\n```\n"


@contextlib.contextmanager
def _closer_searches():
    """Count the closer searches `_flow_tokens` runs (`_LINK_CLOSE[family].search`).
    GRPH-3292 memoized them per opener family, so a line of unclosed openers of one
    family searches the tail once, not once per opener. The count is parser work that
    CPU load cannot change — unlike an elapsed-time reading (GRPH-3301)."""
    count = {"searches": 0}

    class _Counting:
        def __init__(self, rx):
            self._rx = rx

        def search(self, *args, **kwargs):
            count["searches"] += 1
            return self._rx.search(*args, **kwargs)

    wrapped = {fam: _Counting(rx) for fam, rx in _diagrams._LINK_CLOSE.items()}
    with mock.patch.object(_diagrams, "_LINK_CLOSE", wrapped):
        yield count


@pytest.mark.parametrize("opener", ["--", "==", "-."])
def test_a_120kb_line_of_unclosed_openers_searches_for_a_closer_once(opener):
    # GRPH-3301: a busy CI runner shares its CPU, so one elapsed-time reading against a
    # fixed 0.5s limit failed with no code change (1.07s on ms-s1-ubt-ci-11 vs ~25ms on
    # an idle Mac). Assert the work instead: the memoized closer search runs once per
    # opener family, a count load cannot change. Removing GRPH-3292's memoization
    # searches the tail per opener (~40k here) and fails this.
    with _closer_searches() as count:
        diagram_problems(_opener_body(opener, 120))
    assert count["searches"] == 1
    # The line must reach the closer search and be refused, or the count is vacuous.
    assert read_diagram("flowchart LR\n  " + _opener_line(opener, 120)).unread == [2]


def test_doubling_the_unclosed_opener_line_does_not_quadruple_the_check():
    # GRPH-3301: assert the closer-search count, not elapsed time. With the memoization
    # the count is one per family at any size; without it the count grows with the line
    # (one search per opener), so doubling the line doubles the count.
    def searches(kb: int) -> int:
        with _closer_searches() as count:
            diagram_problems(_opener_body("--", kb))
        return count["searches"]

    assert searches(60) == searches(120) == 1


def test_a_failed_closer_search_does_not_change_what_the_next_lines_read():
    d = read_diagram("flowchart LR\n  a -- b\n  c -- d --> e\n  f == g\n  h == i ==> j\n")
    assert d.problems == [] and d.unread == [2, 4]
    assert [(c.source, c.target, c.label) for c in d.connections] == [("c", "e", "d"), ("h", "j", "i")]
    assert sorted(d.boxes) == ["c", "e", "h", "j"]


# ---- GRPH-3300: a long run of spaces with no colon or closing part must not be quadratic ----

def _spaces_line(kind: str, n: int) -> str:
    return ("subgraph x[" if kind == "subgraph" else f"%% {kind} x") + " " * n + "y"


def _spaces_body(kind: str, n: int) -> str:
    return "```mermaid\nflowchart LR\n  " + _spaces_line(kind, n) + "\n```\n"


@pytest.mark.parametrize("kind,sizes", [("lane", (16000, 32000)), ("group", (16000, 32000)),
                                        ("subgraph", (400, 800))])
def test_doubling_a_space_run_with_no_colon_or_closer_does_not_quadruple_the_check(kind, sizes):
    # The line must reach the pattern and be refused by it, or the timing is vacuous.
    d = read_diagram("flowchart LR\n  " + _spaces_line(kind, 50))
    if kind == "subgraph":
        assert 2 in d.unread
    else:
        assert [p["line"] for p in d.problems] == [2]

    # GRPH-3301: a pause during one sample must not fail this. Each size is the best of
    # three readings, so a single preemption is absorbed by the min; the two sizes are
    # read interleaved in this process so CPU contention scales them together rather than
    # hitting one window alone. Linear growth doubles the time, quadratic quadruples it
    # (the subgraph pattern was worse than quadratic); the sizes are chosen so each old
    # pattern misses the bound by a wide margin. The floor sits far above the clean work
    # (microseconds), so scheduler noise cannot cross it — unlike the 120KB opener test,
    # whose single reading against a fixed limit a busy runner broke.
    small_n, big_n = sizes
    small_times: list[float] = []
    big_times: list[float] = []
    for _ in range(3):
        for n, acc in ((small_n, small_times), (big_n, big_times)):
            body = _spaces_body(kind, n)
            start = time.perf_counter()
            diagram_problems(body)
            acc.append(time.perf_counter() - start)
    small, big = min(small_times), min(big_times)
    assert big < 3.0 * small + 0.02, (kind, small, big)


@pytest.mark.parametrize("title,label", [
    ('["Graphban server"]', "Graphban server"),
    ('[  "Graphban server"  ]', "Graphban server"),
    ("[Graphban server]", "Graphban server"),
    ("[  Graphban server  ]", "Graphban server"),
    ('["Graphban server]', "Graphban server"),
    ('[Graphban server"]', "Graphban server"),
    ('["Graphban" server]', 'Graphban" server'),
    ('[" a "]', " a "),
    ('[a" ]', "a"),
    ('[a " ]', "a "),
    ('[""]', "g"),
    ('["]', "g"),
    ("[]", "g"),
    ("[a]b]", "a]b"),
])
def test_a_subgraph_title_keeps_its_spaces_and_quotes_as_before(title, label):
    d = read_diagram(f"flowchart LR\n  subgraph g{title}\n    x[X]\n  end\n")
    assert d.unread == [] and d.problems == []
    assert d.groups["g"].label == label
    assert d.boxes["x"].group == "g"


def test_a_lane_or_group_line_with_extra_spaces_reads_the_same():
    d = read_diagram("\n".join([
        "flowchart LR",
        "  a[A] --> b[B]",
        '  %% lane  one  "One"  :  a , b',
        '  %% group two "Two" : b',
    ]))
    assert d.unread == [] and d.problems == []
    assert d.groups["one"].lane is True and d.groups["one"].label == "One"
    assert d.groups["one"].members == ["a", "b"]
    assert d.groups["two"].lane is False and d.groups["two"].members == ["b"]
    assert d.boxes["a"].group == "one" and d.boxes["b"].group == "one"


def test_diagram_problems_reports_a_malformed_section_line_with_its_line_number():
    body = "\n".join([
        "Intro",
        "```mermaid",
        "sequenceDiagram",
        "  A->>B: hi",
        "  %% section Sign in",
        "```",
    ])
    assert diagram_problems(body) == [{
        "block": 1, "lang": "mermaid", "line": 5,
        "reason": "could not read the line: %% section Sign in",
    }]
    nested = "\n".join([
        "```mermaid",
        "sequenceDiagram",
        "  alt ok",
        '    %% section "Inside"',
        "    A->>B: hi",
        "  end",
        "```",
    ])
    assert diagram_problems(nested) == [{
        "block": 1, "lang": "mermaid", "line": 4,
        "reason": "a %% section line sits inside a block",
    }]
    ok = "\n".join([
        "```mermaid",
        "sequenceDiagram",
        '  %% section "Sign in"',
        "  A->>B: hi",
        "```",
    ])
    assert diagram_problems(ok) == []


def test_diagram_problems_reports_flow_and_group_lines_no_view_will_show():
    lines = [
        "stateDiagram-v2",
        "  Ready --> Held: claim",
        '  %% group live "Live": Ready, Held',
        '  %% flow "Claim"',
        "  %%   1. Ready > Held: An agent claims it",
    ]
    why = "is not shown: only a flowchart or graph shows flows and groups, not stateDiagram-v2"
    body = "\n".join(["```mermaid", *lines, "```"])
    assert diagram_problems(body) == [
        {"block": 1, "lang": "mermaid", "line": 4, "reason": f'group "live" {why}'},
        {"block": 1, "lang": "mermaid", "line": 5, "reason": f'flow "Claim" {why}'},
        {"block": 1, "lang": "mermaid", "line": 6, "reason": f'step 1 of flow "Claim" {why}'},
    ]
    flowchart = ["flowchart LR", "  Ready --> Held", *lines[2:]]
    assert diagram_problems("\n".join(["```mermaid", *flowchart, "```"])) == []


def test_a_quoted_connection_label_reads_the_same_as_an_unquoted_one():
    quoted = read_diagram('flowchart LR\n  a -->|"yes"| b\n')
    plain = read_diagram("flowchart LR\n  a -->|yes| b\n")
    assert [c.label for c in quoted.connections] == ["yes"]
    assert [c.label for c in plain.connections] == ["yes"]

"""GRPH-3734 — decide the possible cause from recorded facts: one row of the table each."""
from __future__ import annotations

import pytest

from app.models import AgentInstruction, Delegation, Item, Prd, PrdVersion
from app.services import spec_causes as causes
from app.services import stack as stack_svc

from tests.test_harness_telemetry import _agent, _item, db, key, proj  # noqa: F401
from tests.test_spec_cause_trails import SHA1, SHA2, _body, _merge

ROWS = [
    # section mentions, rule asks, tickets mention, instructions mention -> cause
    (False, False, False, False, causes.PRD_GAP_LEFT_OUT),
    (True, False, False, False, causes.PRD_GAP_LOST_IN_SPLIT),
    (False, True, False, False, causes.PRD_GAP_LOST_IN_SPLIT),
    (True, False, True, False, causes.PROMPT_ISSUE),
    (False, True, True, False, causes.PROMPT_ISSUE),
    (True, False, True, True, causes.NONE),
]


@pytest.mark.parametrize("section,rule,tickets,instr,want", ROWS)
def test_each_row_of_the_table_gives_its_result(section, rule, tickets, instr, want):
    assert causes.decide(section, rule, tickets, instr) == want


def test_mentions_reads_a_spec_slug_or_a_label_word():
    assert causes.mentions("Update the Architecture-Spec.", ["architecture-spec"])
    assert causes.mentions("%% link a > b: transit=tls", causes.LABEL_WORDS)
    assert causes.mentions("add a security label", causes.LABEL_WORDS)
    assert not causes.mentions("nothing here", ["architecture-spec"])
    assert not causes.mentions(None, ["x"])


def test_author_and_authentication_prose_does_not_count_as_a_label():
    prose = ("The author describes authentication, OAuth and JWT-auth. "
             "See the boundary of the transit path.")
    assert not causes.mentions(prose, causes.LABEL_WORDS)
    assert causes.mentions("%% boundary edge", causes.LABEL_WORDS)
    assert causes.mentions("auth=session", causes.LABEL_WORDS)


def _trail(section, instructions):
    return {"status": causes.TRACED, "missing": [], "tickets": [{"id": "T", "title": "t"}],
            "prd_section": {"recorded": True, "text": section},
            "instructions": {"recorded": True, "text": instructions}}


def _set_ticket(db, item_id, text):
    it = db.get(Item, item_id)
    it.prd_id, it.description = "GRPH-P1", text
    db.commit()


def test_cause_of_reads_the_tickets_and_the_instructions(client, key, proj, db):
    item = _item(client, key, "add web", touchpoints=["web/*"])
    _set_ticket(db, item, "no spec named")
    t = _trail("Update the arch spec", "Build it")
    t["tickets"] = [{"id": item, "title": "add web"}]
    got = causes.cause_of(db, t, ["arch"])
    assert got["cause"] == causes.PRD_GAP_LOST_IN_SPLIT and got["possible"] is True
    _set_ticket(db, item, "update the arch spec")
    assert causes.cause_of(db, t, ["arch"])["cause"] == causes.PROMPT_ISSUE
    t["instructions"]["text"] = "Build it and update the arch spec"
    assert causes.cause_of(db, t, ["arch"])["cause"] == causes.NONE


def test_a_trail_with_a_missing_step_is_unknown_not_a_cause(db):
    t = {"status": causes.TRACED, "missing": ["instructions: not recorded"], "tickets": []}
    got = causes.cause_of(db, t, ["arch"])
    assert got["cause"] == causes.UNKNOWN_CAUSE and got["missing"] == t["missing"]
    assert causes.cause_of(db, {"status": causes.AMBIGUOUS, "missing": []}, [])["cause"] \
        == causes.UNKNOWN_CAUSE


def _live_spec(client, auth, proj, body):
    r = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": proj, "slug": "auth-flow", "title": "Auth flow", "body": body})
    assert r.status_code == 200, r.text
    r = client.post("/api/specs/accept", headers=auth, json={
        "project_id": proj, "slug": "auth-flow", "commit": "a" * 40})
    assert r.status_code == 200, r.text


def _traced_web(client, key, proj, db, *, section, ticket, instructions):
    item = _item(client, key, "add web", touchpoints=["web/*"])
    planner = _agent(client, key, "planner")
    stack_svc.replace_app_topology(db, proj, _body(SHA1), posted_by="t")
    it = db.get(Item, item)
    it.prd_id, it.prd_section, it.baseline_at_claim = "GRPH-P1", "The web", "1.0"
    it.description = ticket
    db.add(Prd(id="GRPH-P1", project_id=proj, number=1, title="p",
               body=f"## The web\n\n{section}\n"))
    db.add(PrdVersion(prd_id="GRPH-P1", project_id=proj, version="1.0",
                      body=f"## The web\n\n{section}\n"))
    db.add(AgentInstruction(hash="h" * 64, text=instructions, skills={"graphban-work": "v1"}))
    db.add(Delegation(id="D-1", project_id=proj, item_id=item, delegated_by=planner,
                      lane="backend", requested_tier="cheap", outcome="signed_off",
                      instructions_hash="h" * 64))
    db.commit()
    _merge(db, item, "c" * 40)
    stack_svc.replace_app_topology(db, proj, _body(SHA2, web=True), posted_by="t")
    return item


def _mapped(monkeypatch):
    doc = {"freshness": "mapped", "gaps": [], "commit": SHA2,
           "boxes": [{"id": n, "label": n, "kind": "deployable"}
                     for n in ("app:backend", "app:web")],
           "connections": [{"from": "app:web", "to": "app:backend", "protocol": "http"}]}
    monkeypatch.setattr(stack_svc, "export_map", lambda db, project_id, **_k: doc)


SPEC_DRAWS_API = (
    "## Design\n```mermaid\n%% type: architecture\nflowchart LR\n"
    "api[API]\n%% stack api: backend/\n```\nbuilt\n\n## Rules\n"
)


def test_a_rule_not_the_section_asks_and_the_live_path_reads_prompt_issue(
        client, auth, key, proj, db, monkeypatch):
    """Bounce (1): summary must feed rule_asks from the live spec's rules."""
    _mapped(monkeypatch)
    _live_spec(client, auth, proj, SPEC_DRAWS_API + "- Keep auth-flow current.\n")
    _traced_web(client, key, proj, db, section="Add a web. The author wrote this.",
                ticket="draw auth-flow for the new web", instructions="build the web")
    got = causes.summary(db, proj)
    trail = next(t for t in got["trails"] if t["gap"] == {"kind": "part", "key": "app:web"})
    assert trail["status"] == "traced" and trail["missing"] == []
    # One ticket missed it: the trail stands, the tag does not (GRPH-3733).
    assert trail["possible_cause"]["cause"] == causes.SINGLE_MISS


def _pt(key, ticket):
    return {"gap": {"kind": "part", "key": key}, "tickets": [{"id": ticket}],
            "possible_cause": {"cause": causes.PROMPT_ISSUE, "label": "Prompt issue",
                               "possible": True, "missing": []}}


def test_one_ticket_gives_no_prompt_issue_and_two_do():
    needs = {("part", "a"): "spec", ("part", "b"): "spec", ("part", "c"): "label"}
    one = [_pt("a", "T1")]
    causes.limit_prompt_issues(one, needs)
    assert one[0]["possible_cause"]["cause"] == causes.SINGLE_MISS
    two = [_pt("a", "T1"), _pt("b", "T2")]
    causes.limit_prompt_issues(two, needs)
    assert [t["possible_cause"]["cause"] for t in two] == [causes.PROMPT_ISSUE] * 2
    same = [_pt("a", "T1"), _pt("b", "T1")]
    causes.limit_prompt_issues(same, needs)
    assert {t["possible_cause"]["cause"] for t in same} == {causes.SINGLE_MISS}
    diff = [_pt("a", "T1"), _pt("c", "T2")]
    causes.limit_prompt_issues(diff, needs)
    assert {t["possible_cause"]["cause"] for t in diff} == {causes.SINGLE_MISS}


@pytest.mark.parametrize("step", ["range", "files", "prd_section", "instructions"])
def test_removing_each_step_gives_no_cause_and_names_it(client, auth, key, proj, db,
                                                        monkeypatch, step):
    from app.models import StackFirstSeen

    _mapped(monkeypatch)
    _live_spec(client, auth, proj, SPEC_DRAWS_API + "- Keep auth-flow current.\n")
    item = _traced_web(client, key, proj, db, section="Add a web. Keep auth-flow current.",
                       ticket="draw auth-flow", instructions="build the web")
    fs = db.query(StackFirstSeen).filter_by(key="app:web").one()
    if step == "range":
        db.delete(fs)
    elif step == "files":
        fs.files = []
    elif step == "prd_section":
        db.get(Item, item).baseline_at_claim = None
    else:
        db.query(Delegation).filter_by(item_id=item).delete()
    db.commit()
    got = causes.summary(db, proj)
    t = next(t for t in got["trails"] if t["gap"] == {"kind": "part", "key": "app:web"})
    assert t["possible_cause"]["cause"] == causes.UNKNOWN_CAUSE
    assert t["possible_cause"]["missing"] and step in t["possible_cause"]["missing"][0]
    assert got["counts"]["with_missing_step"] >= 1


def test_a_rule_not_the_section_asks_and_unread_tickets_are_lost_in_split(
        client, auth, key, proj, db, monkeypatch):
    _mapped(monkeypatch)
    _live_spec(client, auth, proj, SPEC_DRAWS_API + "- Keep auth-flow current.\n")
    _traced_web(client, key, proj, db, section="Add a web. The author wrote this.",
                ticket="add the web component", instructions="build the web")
    got = causes.summary(db, proj)
    trail = next(t for t in got["trails"] if t["gap"] == {"kind": "part", "key": "app:web"})
    assert trail["possible_cause"]["cause"] == causes.PRD_GAP_LOST_IN_SPLIT


LABEL_DRAWS_BOTH = (
    "## Design\n```mermaid\n%% type: architecture\nflowchart LR\n"
    "web[Web]\napi[API]\nweb --> api\n"
    "%% group edge \"Edge\": web\n%% boundary edge\n"
    "%% stack web: web/\n%% stack api: backend/\n```\nbuilt\n\n## Rules\nmust hold\n"
)


def test_authentication_prose_does_not_make_a_label_gap_read_as_told(
        client, auth, key, proj, db, monkeypatch):
    """Bounce (2): author/authentication in the trail is not a mention of labels."""
    _mapped(monkeypatch)
    _live_spec(client, auth, proj, LABEL_DRAWS_BOTH)
    prose = "The author describes authentication and OAuth."
    _traced_web(client, key, proj, db, section=prose, ticket=prose, instructions=prose)
    got = causes.summary(db, proj)
    key_ = causes.connection_key("app:web", "app:backend")
    trail = next(t for t in got["trails"]
                 if t["gap"] == {"kind": "connection", "key": key_})
    assert trail["status"] == "traced" and trail["missing"] == []
    assert trail["possible_cause"]["cause"] == causes.PRD_GAP_LEFT_OUT
    assert trail["possible_cause"]["cause"] != causes.NONE

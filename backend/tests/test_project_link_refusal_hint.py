"""A scope refusal a project link would have admitted names the link (GRPH-2657).

`through_link` keeps a missing link and a project the key was never aimed at as one
sentence, so a refusal does not reveal which projects exist. The hint naming
`create_project_link` is added only when the key's owner already has write
membership on the target, which reveals nothing new. Everyone else, and any tool a
link would not allow, keeps today's refusal.

A key that was not minted with the tier that lists that tool is told the tier, and
that the call still dispatches (GRPH-2683). A key that has the tier gets the same
sentence as before.
"""
import ast
from pathlib import Path

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Membership
from app.services import tool_tiers

from tests.test_project_link_reach import _err, _fix, _mcp, _ok, world

APP = Path(__file__).resolve().parents[1] / "app"

# Snake_case a hint mentions that is a field or a script, not an MCP tool.
# Each one is asserted to still appear, so an exclusion cannot hide a name the
# scan no longer sees, and none of them may also be a real tool.
NOT_A_TOOL = {
    "tests_failed": "an evidence field on a sabotage receipt",
    "blob_status": "a document column the blob-store hint names",
    "skip_locked": "an argument of applying a rules profile",
    "spec_review_seat": "a mint field on POST /fleet/keys, not an MCP tool",
}


def _hint(client, key, name, args):
    res = _mcp(client, key, name, args)
    assert res.get("isError") is True, res
    err = res["structuredContent"]["error"]
    return err["code"], err["message"], err.get("hint")


def _drop_membership(client, auth, project_id):
    me = client.get("/api/auth/me", headers=auth).json()["id"]
    s = SessionLocal()
    try:
        row = s.scalars(select(Membership).where(
            Membership.user_id == me, Membership.project_id == project_id,
        )).one()
        s.delete(row)
        s.commit()
    finally:
        s.close()


def test_create_item_without_a_link_names_create_project_link_to_a_member(client, auth):
    w = world(client, auth, link=False, source="Hint Source", target="Hint Target")
    code, message, hint = _hint(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        **_fix("No road yet", "backend/app/security/authz.py"),
    })
    assert code == "unauthorized"
    assert message == (f"project {w.target!r} is outside this key's write scope "
                       f"(in scope: {w.source})")
    assert hint is not None
    assert "create_project_link" in hint
    assert f"{w.source} → {w.target}" in hint
    assert "planner-only" in hint


def test_linked_read_and_dependency_without_a_link_carry_the_hint(client, auth):
    w = world(client, auth, link=False, source="Read Source", target="Read Target")
    code, _message, hint = _hint(client, w.worker_key, "get_backlog", {
        "project_id": w.target, "agent_id": w.worker,
    })
    assert code == "unauthorized"
    assert hint and "create_project_link" in hint

    ours = _ok(client, w.worker_key, "create_item", {
        "title": "Ours", "kind": "feature", "agent_id": w.worker,
    })
    theirs = client.post("/api/items", json={
        "title": "Theirs", "project_id": w.target, "kind": "feature",
    }, headers=auth).json()
    code, _message, hint = _hint(client, w.worker_key, "get_item_details", {
        "id": theirs["id"], "agent_id": w.worker,
    })
    assert code == "unauthorized"
    assert hint and "create_project_link" in hint

    code, _message, hint = _hint(client, w.worker_key, "link_items", {
        "a": ours["id"], "b": theirs["id"], "type": "dependency", "agent_id": w.worker,
    })
    assert code == "unauthorized"
    assert hint and "create_project_link" in hint

    # A semantic link is not one a project link would allow: no hint names it.
    _code, _message, hint = _hint(client, w.worker_key, "link_items", {
        "a": ours["id"], "b": theirs["id"], "type": "semantic", "agent_id": w.worker,
    })
    assert not hint or "create_project_link" not in hint


def test_a_non_member_keeps_todays_sentence_and_no_hint_names_the_target(client, auth):
    w = world(client, auth, link=False, source="Stranger Source", target="Stranger Target")
    _drop_membership(client, auth, w.target)
    code, message, hint = _hint(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        **_fix("No road", "backend/app/services/project_links.py"),
    })
    assert code == "unauthorized"
    assert message == (f"project {w.target!r} is outside this key's write scope "
                       f"(in scope: {w.source})")
    assert hint is None or w.target not in hint
    _code, _message, hint = _hint(client, w.worker_key, "get_backlog", {
        "project_id": w.target, "agent_id": w.worker,
    })
    assert hint is None or w.target not in hint


def test_a_tool_no_link_allows_keeps_todays_refusal(client, auth):
    w = world(client, auth, link=False, source="Prd Source", target="Prd Target")
    planner_code, text = _err(client, w.planner_key, "update_prd", {
        "project_id": w.target, "prd_id": "PRD-1", "title": "x", "agent_id": w.planner,
    })
    assert planner_code == "unauthorized", text
    assert f"project {w.target!r} is outside this key's write scope" in text
    assert "create_project_link" not in text


def test_an_existing_link_is_not_hinted(client, auth):
    w = world(client, auth, source="Live Source", target="Live Target")
    filed = _ok(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        **_fix("Files fine", "backend/app/mcp_server.py"),
    })
    assert filed["project_id"] == w.target


def _reach_hint(home: str, target: str, tool: str) -> str:
    """The sentence `missing_link_hint` returns, with no tier clause."""
    return (
        f"project_links.reach: there is no project link from {home} to {target}. "
        f"A one-way link {home} → {target} allows {tool} with this key; a planner "
        f"on {home} creates it with create_project_link(to_project_id={target!r}) "
        f"(planner-only, called with a key on {home})"
    )


def _tier_clause(name: str, tier: str) -> str:
    return (
        f"{name} is in the {tier} tier and is not listed in this key's manifest. "
        f"Re-mint the key with the {tier} tier, or reconnect after that key is minted. "
        "An authorised call dispatches even though the tool is not listed."
    )


def test_a_key_lacking_misc_is_told_the_tier_and_that_the_call_dispatches(client, auth):
    """The incident: search_items into another project, on a key whose manifest
    does not list create_project_link because misc was not minted."""
    w = world(client, auth, link=False, source="Untiered Source", target="Untiered Target")
    minted = client.post(
        "/api/api-keys",
        json={"name": "no-misc", "project_id": w.source},
        headers=auth,
    )
    assert minted.status_code == 201, minted.text
    assert not minted.json().get("tool_tiers")
    code, _message, hint = _hint(client, minted.json()["plaintext"], "search_items", {
        "project_id": w.target,
    })
    assert code == "unauthorized"
    base = _reach_hint(w.source, w.target, "search_items")
    assert hint == base + " " + _tier_clause("create_project_link", "misc")


def test_a_key_with_misc_keeps_the_reach_hint_unchanged(client, auth):
    w = world(client, auth, link=False, source="Tiered Source", target="Tiered Target")
    code, _message, hint = _hint(client, w.worker_key, "search_items", {
        "project_id": w.target, "agent_id": w.worker,
    })
    assert code == "unauthorized"
    assert hint == _reach_hint(w.source, w.target, "search_items")


def _string_chunks(node):
    if node is None:
        return
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.JoinedStr):
        for value in node.values:
            yield from _string_chunks(value)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        yield from _string_chunks(node.left)
        yield from _string_chunks(node.right)
    elif isinstance(node, ast.IfExp):
        yield from _string_chunks(node.body)
        yield from _string_chunks(node.orelse)
    elif isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _string_chunks(value)


def _hint_function_text(fn: ast.FunctionDef) -> str:
    """Return and assignment strings. The docstring is neither, so it cannot
    smuggle a name into the set or hide one from it."""
    parts: list[str] = []
    for node in ast.walk(fn):
        if isinstance(node, (ast.Return, ast.Assign, ast.AnnAssign)):
            value = node.value
            parts.extend(_string_chunks(value))
    return "\n".join(parts)


def _refusal_hint_texts() -> list[str]:
    """Every refusal hint the server can hand an agent.

    A `hint=` string, an assignment to `hint`, and the returns of a function a
    `hint=` call actually invokes (so `missing_link_hint` is in the set, not
    only the call that passes it through).
    """
    functions: dict[str, list[ast.FunctionDef]] = {}
    trees: list[tuple[Path, ast.AST]] = []
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text())
        trees.append((path, tree))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                functions.setdefault(node.name, []).append(node)

    texts: list[str] = []
    for _path, tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "hint"
                for target in node.targets
            ):
                blob = "\n".join(_string_chunks(node.value))
                if blob:
                    texts.append(blob)
            if not (isinstance(node, ast.keyword) and node.arg == "hint" and node.value is not None):
                continue
            parts = list(_string_chunks(node.value))
            call = node.value
            if isinstance(call, ast.Call):
                func = call.func
                fname = func.id if isinstance(func, ast.Name) else (
                    func.attr if isinstance(func, ast.Attribute) else "")
                if "hint" in fname:
                    for fn in functions.get(fname, []):
                        parts.append(_hint_function_text(fn))
            blob = "\n".join(part for part in parts if part)
            if blob:
                texts.append(blob)
    return texts


def test_every_refusal_hint_names_a_tool_that_exists():
    """A hint that names a tool in no tier and not core is naming a tool that
    does not exist (GRPH-2683). The scan has to reach the project-link hint:
    an empty set would otherwise read as a clean pass."""
    named: set[str] = set()
    for text in _refusal_hint_texts():
        named.update(tool_tiers.tools_named(text))
    known = set(tool_tiers.CORE_TOOLS) | set(tool_tiers.TOOL_TIERS)
    assert not (set(NOT_A_TOOL) & known), "an exclusion is a real tool"
    missing_exclusions = sorted(set(NOT_A_TOOL) - named)
    assert not missing_exclusions, (
        f"these exclusions are no longer named by a hint: {missing_exclusions}"
    )
    invented = sorted(named - known - set(NOT_A_TOOL))
    assert not invented, (
        "a hint names a tool that is in no tier and not core "
        f"(a hint naming a tool that does not exist): {invented}. "
        "If the name is a field or a script, add it to NOT_A_TOOL with why."
    )
    assert "create_project_link" in named, "the scan never reached the project-link hint"

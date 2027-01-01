"""Every blocker gbfleet writes passes the server's real blocker rule (GRPH-1969).

GRPH-1960 refuses an `update_item(blocker=...)` that names nothing it waits on. GRPH-1965
made the supervisor's merge-did-not-land blocker start with `MERGE_BLOCKER_PREFIX` so the
rule accepts it. The fleet suite can only check that against a COPY of the server's regexes
(`fleet/` cannot import `backend`), so a change to `_PERSON_OR_DECISION` or `_GBFLEET_HOLD`
here would leave both suites green while the fleet's write is refused again.

This side can see both. It reads gbfleet's source as TEXT (the backend venv does not install
`gbfleet`) and runs the real `refuse_unnamed_blocker` on what it finds. Nothing falls back to a
default string: a missing file, a renamed constant, or a new blocker writer fails the test.

In scope: every `blocker=` keyword and `"blocker":` dict entry in `fleet/src/gbfleet/*.py`.
Empty strings are clears, not blockers, and are skipped. `OpenItem(blocker=...)` builds a
read model from a row the server already holds, so it writes nothing and is skipped.
"""
from __future__ import annotations

import ast
import re
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.errors import Refused
from app.services.delegation import PUSH_HOLD_MARK, push_hold_block
from app.services.items import blocker_names_person_or_decision, refuse_unnamed_blocker

FLEET = Path(__file__).resolve().parents[2] / "fleet" / "src" / "gbfleet"

#: Every non-empty blocker gbfleet writes, as (module, source of the written expression).
#: A new writer turns `test_every_blocker_writer_is_known` red until it is added here AND
#: given a marker check below — that is the point.
KNOWN_WRITERS = {
    ("supervisor.py", "merge_blocker(reason)"),
    # GRPH-2579. `_absorb_wait` writes `text` from `cross_project_wait_text`.
    # `sync_cross_project_waits` calls it for the brief pass and the scoped pass
    # (GRPH-2614). `test_cross_project_wait_sentence_is_accepted` holds that
    # sentence to the server rule.
    ("supervisor.py", "text"),
    ("until_merge.py", "external_hold_text(checks)"),
    ("until_merge.py", "push_hold_text(probe.detail, probe.remedy)"),
    ("until_delegate.py", "text"),
    ("until_notices.py", "text"),
    ("until_review.py", "f'planner decision: duplicate or superseded — {detail}'"),
    # GRPH-3693. `_note_handoff_refusal` blocks a task whose move to review was
    # refused for an hour. `test_handoff_refusal_blocker_names_a_person` holds
    # that sentence to the server rule.
    ("until_review.py",
     "f'needs a person: the move to review was refused for an hour: {said}'"),
    # Not a write: the no-progress backstop's local record of an item's current blocker,
    # read from the server row. `test_no_progress_record_is_not_sent` holds it to that.
    ("until_notices.py", "str((row or {}).get('blocker') or '')"),
}

#: `blocker=text` writers in the `until_*.py` modules (GRPH-2455 split `until.py`), by enclosing
#: function, and what builds `text`.
TEXT_WRITERS = {
    "_hold": "dependency hold",
    "_keep_for_rework": "dependency hold",
    "_write_no_progress_blocker": "no-progress stop",
}


def _tree(name: str) -> ast.Module:
    path = FLEET / name
    if not path.is_file():
        pytest.fail(f"{path} is missing: the fleet/backend blocker contract cannot be checked")
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _module_str(name: str, const: str) -> str:
    """The string a module-level `const = "..."` assigns. Fails if it is not there."""
    for node in _tree(name).body:
        targets = (node.targets if isinstance(node, ast.Assign)
                   else [node.target] if isinstance(node, ast.AnnAssign) else [])
        if any(isinstance(t, ast.Name) and t.id == const for t in targets):
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value:
                return value.value
            pytest.fail(f"{name}: {const} is no longer a non-empty string literal")
    pytest.fail(f"{name} no longer assigns {const} at module level")


def _function(name: str, func: str) -> ast.FunctionDef:
    for node in ast.walk(_tree(name)):
        if isinstance(node, ast.FunctionDef) and node.name == func:
            return node
    pytest.fail(f"{name} no longer defines {func}")


def _returns_use(fn: ast.FunctionDef, const: str) -> bool:
    """Every `return` in `fn` builds its value from `const`."""
    returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return) and n.value is not None]
    return bool(returns) and all(
        any(isinstance(n, ast.Name) and n.id == const for n in ast.walk(r.value))
        for r in returns)


def _writers() -> list[tuple[str, ast.expr, ast.FunctionDef | None]]:
    """(module, written expression, innermost enclosing function) for each blocker write."""
    found = []
    for path in sorted(FLEET.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        owner: dict[ast.AST, ast.FunctionDef] = {}
        for fn in ast.walk(tree):  # outer functions first, so inner ones overwrite
            if isinstance(fn, ast.FunctionDef):
                for child in ast.walk(fn):
                    owner[child] = fn
        for node in ast.walk(tree):
            values = []
            if isinstance(node, ast.Call):
                if ast.unparse(node.func).endswith("OpenItem"):
                    continue  # a read model, not a write
                values = [k.value for k in node.keywords if k.arg == "blocker"]
            elif isinstance(node, ast.Dict):
                values = [v for k, v in zip(node.keys, node.values)
                          if isinstance(k, ast.Constant) and k.value == "blocker"]
            for v in values:
                if isinstance(v, ast.Constant) and v.value == "":
                    continue  # a clear
                found.append((path.name, v, owner.get(node)))
    if not found:
        pytest.fail(f"no blocker writers found under {FLEET}: the scan is broken")
    return found


def _accepted(text: str) -> bool:
    """The server's real rule, on an item with no wait tag. Refused → False."""
    item = SimpleNamespace(id=-1, key="GRPH-0", tags=[])
    try:
        refuse_unnamed_blocker(None, item, text, tags=[])
    except Refused:
        return False
    return True


def test_the_rule_still_refuses_a_bare_reason():
    """Non-vacuity: the predicate this file relies on can say no."""
    assert not _accepted("rebase conflict in backend/app/services/prds.py")


def test_every_blocker_writer_is_known():
    seen = {(name, ast.unparse(v)) for name, v, _ in _writers()}
    assert seen == KNOWN_WRITERS, (
        "gbfleet's blocker writers changed. Add the new one to KNOWN_WRITERS and give it a "
        f"check in this file. new={seen - KNOWN_WRITERS} gone={KNOWN_WRITERS - seen}")


def test_a_new_module_writing_a_blocker_fails_the_contract(tmp_path, monkeypatch):
    """Exercise the same inventory assertion CI selects, including discovery of a new file."""
    for module in {name for name, _ in KNOWN_WRITERS}:
        shutil.copyfile(FLEET / module, tmp_path / module)
    monkeypatch.setattr(sys.modules[__name__], "FLEET", tmp_path)
    test_every_blocker_writer_is_known()
    (tmp_path / "new_writer.py").write_text("update_item(blocker='waiting')\n")
    with pytest.raises(AssertionError, match="new_writer.py"):
        test_every_blocker_writer_is_known()


def test_merge_blocker_prefix_names_a_person():
    prefix = _module_str("supervisor.py", "MERGE_BLOCKER_PREFIX")
    assert blocker_names_person_or_decision(prefix), prefix
    assert _accepted(prefix)
    assert _returns_use(_function("supervisor.py", "merge_blocker"), "MERGE_BLOCKER_PREFIX")


def test_cross_project_wait_sentence_is_accepted(client, auth):
    """`_absorb_wait` writes `blocker: text` from `cross_project_wait_text`.

    `sync_cross_project_waits` calls it for the brief pass and the scoped pass
    (GRPH-2614). The fleet posts that sentence through `update_item`. The
    server accepts it because the other item's key resolves, and refuses the
    same sentence when that key resolves to nothing — the mark alone is not a
    hold the rule knows.
    """
    mark = _module_str("supervisor.py", "CROSS_PROJECT_WAIT")
    assert _returns_use(
        _function("supervisor.py", "cross_project_wait_text"), "CROSS_PROJECT_WAIT")
    writer = _function("supervisor.py", "_absorb_wait")
    built = [ast.unparse(n.value) for n in ast.walk(writer)
             if isinstance(n, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == "text" for t in n.targets)]
    assert built == ["cross_project_wait_text(keys)"], built
    writes = [ast.unparse(v) for name, v, fn in _writers()
              if name == "supervisor.py" and fn is not None
              and fn.name == "_absorb_wait"]
    assert writes == ["text"], writes

    def _make(title: str) -> dict:
        response = client.post(
            "/api/items", json={"title": title, "project_id": "core"}, headers=auth)
        assert response.status_code == 201, response.text
        body = response.json()
        assert body.get("id"), body
        return body

    other = _make("the other project's item")
    waiter = _make("the item that waits")

    from app.db import SessionLocal
    from app.models import Item

    db = SessionLocal()
    try:
        # `cross_project_waits` names `dep.key`, the rendered key, which is what
        # the fleet puts in the sentence. The create reply's id is the stored id.
        other_row = db.get(Item, other["id"])
        waiter_row = db.get(Item, waiter["id"])
        assert other_row is not None and waiter_row is not None
        text = _rendered("supervisor.py", "cross_project_wait_text", {
            "', '.join(keys)": other_row.key,
            "CROSS_PROJECT_WAIT": mark,
        })
        assert text == f"waiting on {other_row.key} {mark}", text
        item = SimpleNamespace(id=waiter_row.id, key=waiter_row.key, tags=[])
        refuse_unnamed_blocker(db, item, text, tags=[])
        missing = text.replace(other_row.key, "ZZZZ-999", 1)
        with pytest.raises(Refused):
            refuse_unnamed_blocker(db, item, missing, tags=[])
    finally:
        db.close()


def test_dependency_hold_mark_is_a_gbfleet_hold():
    mark = _module_str("deps.py", "HOLD_MARK")
    assert _accepted(mark), mark
    assert _returns_use(_function("deps.py", "hold_text"), "HOLD_MARK")
    # Every `blocker=text` writer in the `until_*.py` modules is listed, and the dependency-hold
    # ones build `text` from the hold.
    texts = [fn for name, v, fn in _writers()
             if name.startswith("until") and ast.unparse(v) == "text"]
    assert all(fn is not None for fn in texts), texts
    assert sorted(fn.name for fn in texts) == sorted(TEXT_WRITERS), [fn.name for fn in texts]
    for fn in texts:
        if TEXT_WRITERS[fn.name] != "dependency hold":
            continue
        built = [n.value for n in ast.walk(fn) if isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "text" for t in n.targets)]
        assert built, fn.name
        for value in built:
            src = ast.unparse(value)
            assert "hold_text(" in src or "HOLD_MARK" in src, (fn.name, src)


def test_external_check_hold_mark_is_a_gbfleet_hold():
    mark = _module_str("until_merge.py", "EXTERNAL_HOLD_MARK")
    assert _accepted(mark), mark
    assert _returns_use(_function("until_merge.py", "external_hold_text"), "EXTERNAL_HOLD_MARK")


def test_push_hold_is_accepted_and_carries_the_mark_the_server_reads():
    """GRPH-2824. `delegation.push_hold_block` keeps the builder's attempt open on this mark.
    Two spellings would leave both suites green and record a failed attempt again."""
    mark = _module_str("until_merge.py", "PUSH_HOLD_MARK")
    assert mark == PUSH_HOLD_MARK
    assert _returns_use(_function("until_merge.py", "push_hold_text"), "PUSH_HOLD_MARK")
    text = _rendered("until_merge.py", "push_hold_text", {"PUSH_HOLD_MARK": mark})
    assert blocker_names_person_or_decision(text), text
    assert _accepted(text), text
    assert push_hold_block(text), text


def _until_review_joined(prefix: str) -> ast.JoinedStr:
    """The one f-string blocker `until_review.py` writes that starts with `prefix`."""
    found = [v for name, v, _ in _writers()
             if name == "until_review.py" and isinstance(v, ast.JoinedStr)
             and ast.unparse(v).startswith(f"f'{prefix}")]
    assert len(found) == 1, [ast.unparse(v) for v in found]
    return found[0]


def test_planner_decision_blocker_names_a_decision():
    value = _until_review_joined("planner decision:")
    head = value.values[0]
    assert isinstance(head, ast.Constant) and isinstance(head.value, str)
    assert _accepted(head.value), head.value


def test_handoff_refusal_blocker_names_a_person():
    """GRPH-3693. After an hour of the same review-move refusal, the drain
    writes `needs a person: …` with the server's own words. The prefix alone
    must pass the real blocker rule, or the hour-long handoff is refused."""
    value = _until_review_joined("needs a person:")
    head = value.values[0]
    assert isinstance(head, ast.Constant) and isinstance(head.value, str)
    assert head.value.startswith("needs a person:"), head.value
    assert _accepted(head.value), head.value


def _rendered(name: str, func: str, consts: dict[str, str]) -> str:
    """The string `func` returns, with each `{NAME}` from `consts` filled in and every other
    placeholder left empty. `func` must return one f-string (or a concatenation of them)."""
    returns = [n.value for n in ast.walk(_function(name, func))
               if isinstance(n, ast.Return) and n.value is not None]
    assert len(returns) == 1, f"{name}:{func} no longer returns one string"
    parts: list[str] = []
    for node in ast.walk(returns[0]):
        if isinstance(node, ast.JoinedStr):
            for piece in node.values:
                if isinstance(piece, ast.Constant):
                    parts.append(str(piece.value))
                elif isinstance(piece, ast.FormattedValue):
                    parts.append(consts.get(ast.unparse(piece.value), ""))
    assert parts, f"{name}:{func} no longer returns an f-string"
    return "".join(parts)


def test_no_progress_stop_blocker_is_accepted():
    """`_write_no_progress_blocker` writes `drain_outcome.no_progress_blocker(...)`."""
    fn = _function("until_notices.py", "_write_no_progress_blocker")
    built = [ast.unparse(n.value) for n in ast.walk(fn) if isinstance(n, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == "text" for t in n.targets)]
    assert built and all("no_progress_blocker(" in src for src in built), built
    mark = _module_str("drain_outcome.py", "NO_PROGRESS_MARK")
    text = _rendered("drain_outcome.py", "no_progress_blocker", {"NO_PROGRESS_MARK": mark})
    assert mark in text, text
    assert _accepted(text), text


def test_no_progress_record_is_not_sent():
    """The `"blocker":` entry in `_stop_no_progress_items` is a local record. The function
    sends nothing to the server itself; the write goes through `_write_no_progress_blocker`."""
    fn = _function("until_notices.py", "_stop_no_progress_items")
    calls = [ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n, ast.Call)]
    assert not any(c.endswith(".call") for c in calls), calls
    assert "_write_no_progress_blocker" in calls, calls

# --- GRPH-3410 ---

_OWNER_STEPS_3410 = [
    "Waiting on a decision by Dana, the project owner: whether to accept the auth spec as built.",
    "Dana, the project owner, reads the auth spec and, if it is right, chooses \"Accept as built\".",
    "Waiting on a decision by Dana, the project owner: Dana reads the auth spec and chooses "
    "\"Accept as built\" on its page.",
    "the owner reads the spec and chooses Accept as built",
]


@pytest.mark.parametrize("text", _OWNER_STEPS_3410)
def test_fleet_and_server_classify_owner_texts_alike_3410(text):
    from app.services.items import _blocker_states_a_step
    assert blocker_names_person_or_decision(text) and _blocker_states_a_step(text)
    src = (FLEET / "supervisor.py").read_text()
    m = re.search(r"^_PERSON_OR_DECISION = re\.compile\((.+), re\.IGNORECASE\)$", src, re.M)
    assert m
    assert re.search(eval(m.group(1)), text, re.IGNORECASE)

"""Read the possible Live question states from waits.py without importing the server."""

import ast
import json
import sys
from collections import defaultdict


def assignments(nodes):
    values = {}
    for node in nodes:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if node.value is not None:
                values[target] = node.value
    return values


def binding_name(node):
    if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
        return node.id
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, ast.alias):
        return node.asname or node.name.split(".")[0]
    if isinstance(node, (ast.ExceptHandler, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name
    if isinstance(node, (ast.MatchAs, ast.MatchStar)):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest


def bindings_for(nodes, values):
    # Keep every binding, including those without a readable assignment. Only
    # names that contribute to a state need to have all their values resolved.
    bindings = defaultdict(dict)
    for node in nodes:
        name = binding_name(node)
        if name is not None:
            bindings[name][node] = values.get(node)
    return bindings


def unreadable(node):
    raise ValueError(f"cannot read backend waits.py line {node.lineno}: {ast.unparse(node)}")


def read_states(expr, bindings, seen):
    if isinstance(expr, ast.Constant):
        if expr.value is None:
            return
        if isinstance(expr.value, str):
            yield expr.value
            return
    if isinstance(expr, ast.IfExp):
        yield from read_states(expr.body, bindings, seen)
        yield from read_states(expr.orelse, bindings, seen)
        return
    if isinstance(expr, ast.Name) and expr.id in bindings and expr.id not in seen:
        for target, value in bindings[expr.id].items():
            if value is None:
                unreadable(target)
            yield from read_states(value, bindings, seen | {expr.id})
        return
    # These pass through states already read from the shared helpers.
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        if expr.func.id in {"_open_decision_state", "_state_with_deps"} and expr.func.id not in bindings:
            return
    unreadable(expr)


def batch_values(function, nodes, values, bindings, returns):
    # The map may only be initialized empty, filled by direct subscript
    # assignments and returned. Reject aliases and mutations such as update().
    allowed = set()
    for target, value in bindings.get("states", {}).items():
        if allowed or not isinstance(value, ast.Dict) or value.keys:
            unreadable(target)
        allowed.add(target)
    if not allowed:
        unreadable(function)
    for node in returns:
        if not isinstance(node.value, ast.Name) or node.value.id != "states":
            unreadable(node)
        allowed.add(node.value)
    writes = []
    for target, value in values.items():
        if not isinstance(target, ast.Subscript):
            continue
        if isinstance(target.value, ast.Name) and target.value.id == "states":
            allowed.add(target.value)
            writes.append(value)
    for node in nodes:
        if isinstance(node, ast.Name) and node.id == "states" and node not in allowed:
            unreadable(node)
    if not writes:
        unreadable(function)
    return writes


def question_states(source):
    module = ast.parse(source)
    module_values = assignments(module.body)
    constants = bindings_for(module_values.keys(), module_values)
    functions = {node.name: node for node in module.body if isinstance(node, ast.FunctionDef)}
    states = set()
    for name in ("_open_decision_state", "_state_with_deps", "question_state", "question_states"):
        if name not in functions:
            raise ValueError(f"backend waits.py no longer defines {name}")
        function = functions[name]
        nodes = list(ast.walk(function))
        values = assignments(nodes)
        bindings = {**constants, **bindings_for(nodes, values)}
        returns = [node for node in nodes if isinstance(node, ast.Return)]
        if not returns:
            unreadable(function)
        if name == "question_states":
            expressions = batch_values(function, nodes, values, bindings, returns)
        else:
            expressions = [node.value for node in returns if node.value is not None]
        for expr in expressions:
            # Only the single-item read can pass through the warmed batch result.
            if name == "question_state" and isinstance(expr, ast.Subscript) and ast.unparse(expr) == "warmed[item.id]":
                continue
            states.update(read_states(expr, bindings, set()))
    if not states:
        raise ValueError("backend question states read as empty")
    return sorted(states)


if __name__ == "__main__":
    try:
        print(json.dumps(question_states(sys.stdin.read())))
    except (SyntaxError, ValueError) as error:
        sys.exit(str(error))

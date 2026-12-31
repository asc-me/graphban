"""Read the possible Live question states from waits.py without importing the server."""

import ast
import json
import sys
from collections import defaultdict


def assignments(nodes):
    values = defaultdict(list)
    for node in nodes:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and node.value is not None:
                values[target.id].append(node.value)
    return values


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
        for value in bindings[expr.id]:
            yield from read_states(value, bindings, seen | {expr.id})
        return
    # These pass through states already read from the shared helpers.
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        if expr.func.id in {"_open_decision_state", "_state_with_deps"}:
            return
    if isinstance(expr, ast.Subscript) and ast.unparse(expr) == "warmed[item.id]":
        return
    raise ValueError(f"cannot read a return in backend waits.py: {ast.unparse(expr)}")


def question_states(source):
    module = ast.parse(source)
    constants = assignments(module.body)
    functions = {node.name: node for node in module.body if isinstance(node, ast.FunctionDef)}
    states = set()
    for name in ("_open_decision_state", "_state_with_deps", "question_state"):
        if name not in functions:
            raise ValueError(f"backend waits.py no longer defines {name}")
        nodes = list(ast.walk(functions[name]))
        bindings = {**constants, **assignments(nodes)}
        returns = [node for node in nodes if isinstance(node, ast.Return)]
        if not returns:
            raise ValueError(f"backend waits.py {name} has no return the read can take")
        for node in returns:
            if node.value is not None:
                states.update(read_states(node.value, bindings, set()))
    if not states:
        raise ValueError("backend question states read as empty")
    return sorted(states)


if __name__ == "__main__":
    try:
        print(json.dumps(question_states(sys.stdin.read())))
    except (SyntaxError, ValueError) as error:
        sys.exit(str(error))

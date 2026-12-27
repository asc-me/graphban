"""PRD-151: every gban command's human output goes through `gban.output`."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "gban"


def prints(source: str) -> list[int]:
    """Lines that write to the terminal another way: `print`, or anything on
    `sys.stdout` / `sys.stderr` that writes."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name) and node.id == "print":
            found.append(node.lineno)
        elif (isinstance(node, ast.Attribute) and node.attr in ("write", "writelines", "buffer")
              and isinstance(node.value, ast.Attribute)
              and node.value.attr in ("stdout", "stderr", "__stdout__", "__stderr__")):
            found.append(node.lineno)
    return sorted(found)


def test_no_module_prints_outside_the_shared_layout():
    bad = [f"{path.relative_to(SRC)}:{line}"
           for path in sorted(SRC.rglob("*.py")) if path != SRC / "output.py"
           # Data files that ship with the package are not gban's own output.
           if not {"data", "skills"} & set(path.relative_to(SRC).parts)
           for line in prints(path.read_text(encoding="utf-8"))]
    assert not bad, "print through gban.output instead: " + ", ".join(bad)


@pytest.mark.parametrize("source", [
    "print('x')", "import sys\nsys.stdout.write('x')", "import sys\nsys.stderr.write('x')",
    "say = print",
])
def test_the_guard_sees_each_way_of_printing(source):
    assert prints(source)

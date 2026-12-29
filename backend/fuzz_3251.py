"""Scratch fuzz for GRPH-3251 leftover (2): move when both groups name the box."""
import itertools
from app.services.diagram_edit import move_to_group, DiagramError
from app.services.diagrams import read_diagram

# Lines that name d, placed in group s and group t in various orders/shapes.
S_LINES = ["d[D]", "d --> e", "d{D2} --> e", "e --> d", "d -.-> e"]
T_LINES = ["d --> b", "d[D]", "d{D2} --> b", "b --> d", "d -.-> b"]

fails = []
count = 0
for s_line, t_line in itertools.product(S_LINES, T_LINES):
    for order in ("st", "ts"):
        for indent in ("", "  "):
            if order == "st":
                src = (f"flowchart TD\n{indent}subgraph s\n{indent}  {s_line}\n{indent}end\n"
                       f"{indent}subgraph t\n{indent}  {t_line}\n{indent}end")
            else:
                src = (f"flowchart TD\n{indent}subgraph t\n{indent}  {t_line}\n{indent}end\n"
                       f"{indent}subgraph s\n{indent}  {s_line}\n{indent}end")
            for target in ("s", "t"):
                count += 1
                before = read_diagram(src)
                if "d" not in before.boxes:
                    continue
                try:
                    after = move_to_group(src, "d", target)
                except DiagramError as e:
                    fails.append((src, target, f"REFUSED: {e}"))
                    continue
                after_d = read_diagram(after)
                if after == src and before.boxes["d"].group != target:
                    fails.append((src, target, f"NO-OP, d.group={before.boxes['d'].group}"))
                elif "d" in after_d.boxes and after_d.boxes["d"].group != target:
                    fails.append((src, target, f"d.group={after_d.boxes['d'].group}"))

print(f"tried {count}, failures {len(fails)}")
seen = set()
for src, target, why in fails:
    key = (src, target)
    if key in seen:
        continue
    seen.add(key)
    print("=" * 60)
    print(src)
    print(f"-> move d to {target}: {why}")
    if len(seen) >= 12:
        break

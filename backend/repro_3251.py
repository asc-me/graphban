"""Scratch reproduction for GRPH-3251 leftovers (deleted before commit)."""
from app.services.diagram_edit import remove_box, move_to_group
from app.services.diagrams import read_diagram, diagram_problems

print("=== (1) remove drops neighbour out of its group ===")
src = "flowchart TD\ne(e) --> d\nsubgraph t\ne -.-> a\nend"
before = read_diagram(src)
print("before: e.group =", before.boxes["e"].group)
after = remove_box(src, "a")
print(after)
print("after: e.group =", read_diagram(after).boxes["e"].group)

print()
print("=== (2) move to a group that already names the box ===")
src2 = "flowchart TD\nsubgraph s\nd[D]\nend\nsubgraph t\nd --> b\nend"
before2 = read_diagram(src2)
print("before: d.group =", before2.boxes["d"].group)
after2 = move_to_group(src2, "d", "t")
print(after2)
print("after: d.group =", read_diagram(after2).boxes["d"].group)
print("unchanged:", after2 == src2)

print()
print("=== (2b) reverse order ===")
src3 = "flowchart TD\nsubgraph s\nd --> b\nend\nsubgraph t\nd[D]\nend"
print("before: d.group =", read_diagram(src3).boxes["d"].group)
after3 = move_to_group(src3, "d", "t")
print(after3)
print("after: d.group =", read_diagram(after3).boxes["d"].group)
print("unchanged:", after3 == src3)

print()
print("=== main acceptance: flow reported broken after remove ===")
src4 = ('flowchart TD\na[A] --> b[B]\nb --> c[C]\n'
        '%% flow "f"\n%%   1. a > b: first\n%%   2. b > c: second')
after4 = remove_box(src4, "b")
print(after4)
body = "```mermaid\n" + after4 + "\n```"
for p in diagram_problems(body):
    print(p)

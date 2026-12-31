"""The review overlap asks `areas_collide` only of the pairs that can match (GRPH-3506)."""
from types import SimpleNamespace

from app.services import collision, fleet

# Every shape a rule of `areas_collide` / `why_match` reads: exact, case, prefix either way,
# same directory with and without named files, symbols, globs, padding and blanks.
AREAS = [
    "a/b/c.py", "A/B/C.py", " a/b/c.py ", "a/b/d.py", "a/b", "a/b/", "a", "a/b/c.py/x",
    "a/b/c.py::f", "a/b/c.py::F", "a/b/c.py::g", "A/B/C.PY::f", "a/b::f", "c.py::f", "c.py",
    "a/b/sub", "a/b/Makefile", "a/b/*", "a/b/**", "a/*.py", "a/b/test_?.py", "tests/*",
    "tests/test_a.py", "a/[x]/y.py", "a/[x]", "x/y.py", "x/z", "x/w", "Makefile", "docs",
    "docs/guide.md", "/lead/a.py", "/lead", "", "  ", "/",
]


def test_the_index_never_skips_a_pair_that_collides():
    near = collision._overlap_candidates(AREAS)
    skipped = [(x, y) for x in AREAS for n, y in enumerate(AREAS)
               if fleet.areas_collide([x], [y]) and n not in near([x])]
    assert skipped == []


def test_candidates_come_back_in_the_order_given():
    near = collision._overlap_candidates(["a/b/d.py", "z/q.py", "a/b", "a/b/c.py"])
    assert near(["a/b/c.py", "a/b/d.py"]) == [0, 2, 3]


def test_unrelated_files_are_not_compared(monkeypatch):
    """100 free items against 100 in review, one shared file: one comparison, not 10,000."""
    def item(key, status, path):
        return SimpleNamespace(id=key, key=key, status=status, touchpoints=[path])

    pool = [item(f"R{n}", "review", f"r{n}/m.py") for n in range(100)]
    pool += [item(f"F{n}", "next", f"f{n}/m.py") for n in range(99)]
    pool.append(item("F99", "next", "r7/m.py"))
    monkeypatch.setattr(fleet, "review_hold_read", lambda it, **_: {
        "holder": None, "lapse": None, "lapses_in": None})
    asked = []
    real = fleet.areas_collide

    def counted(a, b, **kw):
        asked.append((a, b))
        return real(a, b, **kw)

    monkeypatch.setattr(fleet, "areas_collide", counted)
    one = {"items": [i.id for i in pool], "areas": [], "because": []}
    out = collision._occupy_review_globs([one], pool)

    assert len(asked) == 1
    assert [o["by"] for c in out for o in c.get("soft_overlap", [])] == ["R7"]

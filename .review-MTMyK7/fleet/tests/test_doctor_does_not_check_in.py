"""GRPH-2547: `gbfleet doctor` never checks a machine in. `/api/machines/report` takes a
logged-in person (`gban login --pair` then `gban doctor` / `gban setup`); the planner key
gbfleet holds is a different credential, and teaching gbfleet to post it would be a new
credential contract."""
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def test_no_gbfleet_source_posts_the_machine_report():
    hits = [str(p.relative_to(SRC)) for p in SRC.rglob("*.py")
            if "/api/machines/report" in p.read_text(encoding="utf-8")]
    assert hits == []

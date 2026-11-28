"""decompose_prd links a section to one whose heading its body names outright (GRPH-2011).

GRPH-P105's sections head themselves "7. S1 — Per-job decider resolution", and S2 and S3
open with "Depends on 7. S1 — Per-job decider resolution." The heading pattern joined
words on spaces, hyphens, underscores and slashes only, so the em dash between "S1" and
"Per" stopped the match and both came back with `depends_on: []`.
"""
from app.services import prds as prd_svc

_S1 = "7. S1 — Per-job decider resolution"
_S2 = "8. S2 — Grill grading on the decider"


def _body(s2_text: str) -> str:
    return (
        "# Decider\n\n"
        f"## {_S1}\nEach job resolves its own decider.\n\n"
        f"## {_S2}\n{s2_text}\n\n"
        "## Acceptance\n"
        f"### {_S1}\n- a job resolves its decider\n"
        f"### {_S2}\n- a grill answer is graded\n"
    )


def _dry(client, auth, body):
    prd = client.post("/api/prds", json={"title": "Decider", "body": body},
                      headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    return {p["section"]: p for p in dry["proposals"]}


def test_a_body_naming_a_numbered_em_dash_heading_depends_on_it(client, auth):
    by = _dry(client, auth, _body(f"Depends on {_S1}. The decider grades each grill answer."))
    deps = by[_S2]["depends_on"]
    assert [d["section"] for d in deps] == [_S1]
    assert deps[0]["matched"] == "S1 — Per-job decider resolution"
    assert "heading" in deps[0]["why"]
    assert by[_S1]["depends_on"] == []


def test_the_same_prd_without_the_heading_links_nothing(client, auth):
    by = _dry(client, auth, _body("The decider grades each grill answer."))
    assert by[_S2]["depends_on"] == []
    assert by[_S1]["depends_on"] == []


def test_the_matcher_joins_en_and_em_dashes():
    matcher = prd_svc._heading_matcher(_S1)
    assert matcher.search("see S1 – Per-job decider resolution")
    assert matcher.search("see S1—Per-job decider resolution")
    assert not matcher.search("see S1 Per job decider")

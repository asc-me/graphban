"""The release story file: validation and records-over-draft (GRPH-3753).

Sabotage: let a draft's model/send_backs/prd through in `_card`, drop the missing-ticket check or
the source check for "how it helps", or the shared-order check in `make_story`; the matching test
fails.
"""
from __future__ import annotations

import copy

import pytest

from app.services import release_story as rs

from tests.test_arbiter_key import db, proj, other_proj  # noqa: F401 - fixtures

FACTS = {"GRPH-1": {"model": "sonnet", "send_backs": 2, "prd": "GRPH-P1"},
         "GRPH-2": {"model": "opus", "send_backs": 0, "prd": None},
         "GRPH-3": {"model": None, "send_backs": 0, "prd": None}}


def _draft():
    return {"format_version": 1, "cards": [
        {"ticket": "GRPH-1", "group": "New", "title": "A", "what_changed": "x",
         "how_it_helps": "y", "large": True, "order": 3,
         "sources": [{"claim": "how_it_helps", "kind": "ticket", "ref": "GRPH-1"}],
         "picture": {"template": "steps", "values": {"steps": ["a"]}}},
        {"ticket": "GRPH-2", "group": "Fixed", "title": "B", "order": 1},
        {"ticket": "GRPH-3", "group": "Under the hood", "title": "C", "order": 2}]}


def test_valid_file_round_trips():
    story = rs.make_story("2027.01.2", FACTS, _draft())
    assert rs.validate_story(copy.deepcopy(story), FACTS) == story
    assert story["totals"] == {"tickets": 3, "by_group": {"New": 1, "Better": 0, "Fixed": 1,
                                                          "Under the hood": 1}}
    # layout: large, then small, then under the hood, whatever the order numbers say
    assert [c["ticket"] for c in story["cards"]] == ["GRPH-1", "GRPH-2", "GRPH-3"]


def test_records_win_over_the_draft():
    d = _draft()
    d["cards"][0].update(model="gpt", send_backs=9, prd="GRPH-P9")
    c = rs.make_story("v", FACTS, d)["cards"][0]
    assert (c["model"], c["send_backs"], c["prd"]) == ("sonnet", 2, "GRPH-P1")


def test_refusals_name_the_reason():
    d = _draft(); d["format_version"] = 2
    with pytest.raises(rs.StoryInvalid, match="format version"):
        rs.make_story("v", FACTS, d)
    d = _draft(); d["cards"][0]["picture"]["template"] = "pie"
    with pytest.raises(rs.StoryInvalid, match="template"):
        rs.make_story("v", FACTS, d)
    d = _draft(); d["cards"][0]["ticket"] = "GRPH-99"
    with pytest.raises(rs.StoryInvalid, match="not a ticket"):
        rs.make_story("v", FACTS, d)


def test_plain_card_needs_no_how_it_helps_but_a_claim_needs_a_source():
    rs.make_story("v", FACTS, _draft())  # GRPH-2 has none
    d = _draft(); d["cards"][0]["sources"] = []
    with pytest.raises(rs.StoryInvalid, match="needs a source"):
        rs.make_story("v", FACTS, d)
    d = _draft(); d["cards"][1]["how_it_helps"] = "z"  # any group
    with pytest.raises(rs.StoryInvalid, match="needs a source"):
        rs.make_story("v", FACTS, d)


def test_shared_place_is_refused():
    d = _draft(); d["cards"][1]["order"] = 3
    with pytest.raises(rs.StoryInvalid, match="share place"):
        rs.make_story("v", FACTS, d)


def test_one_card_per_ticket():
    d = _draft(); d["cards"].pop()
    with pytest.raises(rs.StoryInvalid, match="no card for GRPH-3"):
        rs.make_story("v", FACTS, d)
    d = _draft(); d["cards"].append({**d["cards"][1], "order": 9})
    with pytest.raises(rs.StoryInvalid, match="more than one card"):
        rs.make_story("v", FACTS, d)


def test_under_the_hood_has_no_picture_and_is_never_large():
    d = _draft(); d["cards"][2]["picture"] = {"template": "steps", "values": {}}
    with pytest.raises(rs.StoryInvalid, match="no picture"):
        rs.make_story("v", FACTS, d)
    d = _draft(); d["cards"][2]["large"] = True
    assert rs.make_story("v", FACTS, d)["cards"][2]["large"] is False


def test_ticket_facts_cover_each_ticket_in_the_release(client, auth, proj, db):
    from app.models import Release
    from tests.test_releases import A, _post, _task

    t = _task(client, auth, proj, db, "in first", commit=A)
    assert _post(client, auth, proj).status_code == 201
    db.expire_all()
    release = db.query(Release).one()
    assert rs.ticket_facts(db, release) == {t: {"model": None, "send_backs": 0, "prd": None}}


def test_reading_unknown_template_drops_only_the_picture():
    d = _draft()
    d["release"] = "2027.01.2"
    d["cards"][0]["picture"] = {"template": "hologram", "values": {}}
    with pytest.raises(rs.StoryInvalid):
        rs.make_story("2027.01.2", FACTS, d)
    story = rs.read_story(d, FACTS)
    assert story is not None and len(story["cards"]) == 3
    card = next(c for c in story["cards"] if c["ticket"] == "GRPH-1")
    assert card["picture"] is None and card["title"] == "A"


def test_reading_unknown_format_version_or_invalid_file_is_no_story():
    d = _draft()
    d["release"] = "2027.01.2"
    assert rs.read_story(copy.deepcopy(d), FACTS) is not None
    d["format_version"] = 2
    assert rs.read_story(d, FACTS) is None
    d["format_version"] = 1
    d["cards"].pop()
    assert rs.read_story(d, FACTS) is None
    assert rs.read_story("nope", FACTS) is None


def _many(n_large):
    cards = [{"ticket": f"T-{i}", "group": "New", "title": "t", "large": True, "order": i}
             for i in range(n_large)]
    facts = {c["ticket"]: {} for c in cards}
    return facts, {"cards": cards}


def test_a_seventh_large_card_is_refused():
    facts, d = _many(6)
    rs.make_story("v", facts, d)
    facts, d = _many(7)
    with pytest.raises(rs.StoryInvalid, match="large"):
        rs.make_story("v", facts, d)


def test_no_large_cards_and_only_plain_cards_read():
    facts, d = _many(0)
    assert rs.make_story("v", facts, d)["cards"] == []
    facts = {"A": {}}
    d = {"cards": [{"ticket": "A", "group": "Fixed", "title": "t", "order": 1}]}
    assert rs.make_story("v", facts, d)["cards"][0]["large"] is False


def test_read_story_without_records_trusts_the_file_and_bad_file_is_none():
    story = rs.make_story("v", FACTS, _draft())
    got = rs.read_story(copy.deepcopy(story))
    assert got == story
    assert rs.read_story({"release": "v", "format_version": 9, "cards": []}) is None
    assert rs.read_story(None) is None


def test_release_story_endpoint(client, auth, monkeypatch):
    from app.services import instance_update
    story = rs.make_story("v", FACTS, _draft())
    monkeypatch.setattr(instance_update, "fetch_story", lambda tag: story)
    r = client.get("/api/platform/release-story/v", headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "present" and r.json()["linked"] is False
    monkeypatch.setattr(instance_update, "fetch_story", lambda tag: None)
    assert client.get("/api/platform/release-story/v", headers=auth).json()["state"] == "none"


def test_tickets_linked_looks_past_the_first_five_cards(client, auth, proj, db):
    from app.models import Project

    r = client.post("/api/items", json={"title": "held ticket", "project_id": proj}, headers=auth)
    assert r.status_code in (200, 201), r.text
    held = r.json()["id"]
    tag = db.get(Project, proj).tag
    cards = [{"ticket": f"ZZZZ-{i}"} for i in range(1, 6)] + [{"ticket": held}]
    assert tag  # the fixture project has a tag; the held id uses it
    assert rs.tickets_linked(db, {"cards": cards[:5]}) is False
    assert rs.tickets_linked(db, {"cards": cards}) is True


def test_fetch_story_caches_and_honours_rate_limit_backoff(monkeypatch):
    import time
    from app.services import instance_update as svc

    svc.reset_github_state()
    calls: list[str] = []

    monkeypatch.setattr(svc, "fetch_tag", lambda tag: {
        "tag": tag, "story_asset": "https://example/release-story.json"})

    class Resp:
        def __init__(self, status, body=None, headers=None):
            self.status_code = status
            self._body = body
            self.headers = headers or {}

        def json(self):
            return self._body

    def get(url, **_kw):
        calls.append(url)
        return Resp(200, {"format_version": 1, "release": "v", "cards": []})

    monkeypatch.setattr(svc.httpx, "get", get)
    first = svc.fetch_story("2027.01.1")
    second = svc.fetch_story("2027.01.1")
    assert first == second == {"format_version": 1, "release": "v", "cards": []}
    assert calls == ["https://example/release-story.json"]

    svc.reset_github_state()
    calls.clear()
    svc._backoff["until"] = time.time() + 60
    assert svc.fetch_story("2027.01.1") is None
    assert calls == []

    svc.reset_github_state()
    calls.clear()

    def limited(url, **_kw):
        calls.append(url)
        return Resp(429, None, {"x-ratelimit-remaining": "0",
                                "x-ratelimit-reset": str(int(time.time()) + 90)})

    monkeypatch.setattr(svc.httpx, "get", limited)
    assert svc.fetch_story("2027.01.1") is None
    assert svc.backoff_until() > time.time()
    assert svc.fetch_story("2027.01.1") is None
    assert calls == ["https://example/release-story.json"]


def test_release_path_fake_model_draft_rules_correction_then_page(client, auth, proj, db, monkeypatch):
    """Draft from a fake model, rule refusal, a correction, then the page on a server that holds
    the tickets. Approval and packaging are not in this branch (GRPH-3765/3766 build on this)."""
    from app.models import Project
    from app.services import instance_update

    from app.models import Item
    from tests.test_releases import A, _post, _task

    held = _task(client, auth, proj, db, "held ticket", commit=A)
    item = db.query(Item).filter(Item.project_id == proj, Item.title == "held ticket").one()
    item.description = "Search took 9 ms and now takes 2 ms"
    db.commit()
    assert _post(client, auth, proj, tag="v", version="v").status_code == 201
    db.expire_all()
    assert db.get(Project, proj).tag
    facts = {held: {"model": "sonnet", "send_backs": 1, "prd": None}}

    def fake_model(corrected: bool) -> dict:
        source = ([{"claim": "how_it_helps", "kind": "ticket", "ref": held},
                   {"claim": "what_changed", "kind": "ticket", "ref": held}]
                  if corrected else [])
        return {"format_version": 1, "cards": [
            {"ticket": held, "group": "Better", "title": "Faster", "what_changed": "x",
             "how_it_helps": "y", "large": True, "order": 1, "sources": source,
             "picture": {"template": "before_after_bars", "values": {"before": 9, "after": 2}}}]}

    with pytest.raises(rs.StoryInvalid):  # rule result: a claim with no source is refused
        rs.make_story("v", facts, fake_model(False))
    story = rs.make_story("v", facts, fake_model(True))  # the correction passes
    monkeypatch.setattr(instance_update, "fetch_story", lambda tag: story)
    body = client.get("/api/platform/release-story/v", headers=auth).json()
    assert body["state"] == "present" and body["linked"] is True
    card = body["story"]["cards"][0]
    assert card["ticket"] == held and card["send_backs"] == 1 and card["model"] == "sonnet"
    monkeypatch.setattr(instance_update, "fetch_story", lambda tag: {**story, "cards": [
        {**story["cards"][0], "what_changed": "Now 42 pages"}]})
    # Reading an approved page checks shape only: an unsourced number still shows.
    shown = client.get("/api/platform/release-story/v", headers=auth).json()
    assert shown["state"] == "present"
    assert shown["story"]["cards"][0]["what_changed"] == "Now 42 pages"


def test_approved_page_still_shows_after_a_ticket_in_it_is_edited(client, auth, proj, db,
                                                                  monkeypatch):
    from app.models import Item
    from app.services import instance_update
    from tests.test_releases import A, _post, _task

    held = _task(client, auth, proj, db, "held ticket", commit=A)
    item = db.query(Item).filter(Item.project_id == proj, Item.title == "held ticket").one()
    item.description = "Search took 9 ms and now takes 2 ms"
    db.commit()
    assert _post(client, auth, proj, tag="v", version="v").status_code == 201
    facts = {held: {"model": "sonnet", "send_backs": 0, "prd": None}}
    story = rs.make_story("v", facts, {"cards": [
        {"ticket": held, "group": "Better", "title": "Faster",
         "what_changed": "Takes 2 ms, measured by CI on the test runner",
         "how_it_helps": "waits less", "order": 1,
         "sources": [{"claim": "how_it_helps", "kind": "ticket", "ref": held},
                     {"claim": "what_changed", "kind": "ticket", "ref": held}]}]})
    monkeypatch.setattr(instance_update, "fetch_story", lambda tag: story)
    assert client.get("/api/platform/release-story/v", headers=auth).json()["state"] == "present"
    item.title = "held ticket edited"
    item.description = "Search is quicker"
    db.commit()
    body = client.get("/api/platform/release-story/v", headers=auth).json()
    assert body["state"] == "present"
    card = body["story"]["cards"][0]
    assert card["ticket"] == held
    assert card["what_changed"].startswith("Takes 2 ms")
    assert not card.get("reasons")

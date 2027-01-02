"""The release story file: what it holds and how a draft becomes a valid one (GRPH-3753, P177).

A story is one JSON document (`release-story.json`): a format version, the release version,
totals and one card per ticket in the release. `make_story` takes a draft (what the AI wrote)
and the facts Graphban's records hold for each ticket, and returns a valid story or raises
`StoryInvalid` with the reason. `validate_story` checks a finished file the same way.

Model, send-backs, PRD and totals always come from the records: whatever the draft sent for
them is dropped. Nothing here calls an AI or reads the repository.
"""
# area: accounts
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Delegation, Item, Release
from app.services import releases as releases_svc

FORMAT_VERSION = 1
#: The page gives large cards room for six; a seventh would crowd the page, so it is refused.
MAX_LARGE = 6
GROUPS = ("New", "Better", "Fixed", "Under the hood")
UNDER_THE_HOOD = "Under the hood"
TEMPLATES = ("before_after_bars", "before_after_screens", "steps", "allowed_refused",
             "list_with_states", "page_outline")
SOURCE_KINDS = ("ticket", "evidence", "prd_section")
#: What a source can back. "How it helps" is the claim that must always have one.
CLAIMS = ("what_changed", "how_it_helps")

#: Fields a card owes to the records; a draft's values for them are ignored.
RECORD_FIELDS = ("model", "send_backs", "prd")


class StoryInvalid(ValueError):
    """The story is malformed; the message says what to fix."""


def _text(value, what: str, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise StoryInvalid(f"{what} must be text")
    value = value.strip()
    if required and not value:
        raise StoryInvalid(f"{what} is required")
    return value


def _picture(raw, ticket: str, group: str, reading: bool = False) -> dict | None:
    if raw in (None, {}):
        return None
    if group == UNDER_THE_HOOD:
        raise StoryInvalid(f"{ticket}: a card under the hood has no picture")
    if not isinstance(raw, dict):
        raise StoryInvalid(f"{ticket}: picture must be a template and its values")
    template = raw.get("template")
    if template not in TEMPLATES:
        if reading:
            return None  # reading: show the card without its picture
        raise StoryInvalid(f"{ticket}: unknown picture template {template!r}; "
                           f"use one of {', '.join(TEMPLATES)}")
    values = raw.get("values", {})
    if not isinstance(values, dict):
        raise StoryInvalid(f"{ticket}: picture values must be an object")
    return {"template": template, "values": values}


def _sources(raw, ticket: str) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StoryInvalid(f"{ticket}: sources must be a list")
    out = []
    for s in raw:
        if not isinstance(s, dict):
            raise StoryInvalid(f"{ticket}: each source is an object with claim, kind and ref")
        claim, kind = s.get("claim"), s.get("kind")
        ref = _text(s.get("ref"), f"{ticket}: source ref")
        if claim not in CLAIMS:
            raise StoryInvalid(f"{ticket}: source claim must be one of {', '.join(CLAIMS)}")
        if kind not in SOURCE_KINDS:
            raise StoryInvalid(f"{ticket}: source kind must be one of {', '.join(SOURCE_KINDS)}")
        if not ref:
            raise StoryInvalid(f"{ticket}: a source names its ref")
        out.append({"claim": claim, "kind": kind, "ref": ref})
    return out


def _band(card: dict) -> int:
    """The page's layout: large cards, then smaller ones, then the work under the hood."""
    if card["group"] == UNDER_THE_HOOD:
        return 2
    return 0 if card["large"] else 1


def _try_it(raw, ticket: str, reading: bool, *, from_model: bool = False) -> str | None:
    """A page of the app, or `command: ...`. Making a story refuses a page the app does not
    list; reading keeps the card and drops the place. A model card keeps the text so the
    draft rules can mark it instead of failing the batch."""
    text = _text(raw, f"{ticket}: place to try it") or None
    if text is None:
        return None
    from app.services import app_pages

    why = app_pages.check_try_it(text)
    if why:
        if reading:
            return None
        if from_model:
            return text
        raise StoryInvalid(f"{ticket}: {why}")
    return text


def _card(raw, facts: dict, reading: bool = False, *, from_model: bool = False) -> dict:
    if not isinstance(raw, dict):
        raise StoryInvalid("each card is an object")
    ticket = _text(raw.get("ticket"), "a card's ticket", required=True)
    if ticket not in facts:
        raise StoryInvalid(f"{ticket} is not a ticket in this release")
    group = raw.get("group")
    if group not in GROUPS:
        raise StoryInvalid(f"{ticket}: group must be one of {', '.join(GROUPS)}")
    order = raw.get("order")
    if isinstance(order, bool) or not isinstance(order, int):
        raise StoryInvalid(f"{ticket}: order must be a whole number")
    sources = _sources(raw.get("sources"), ticket)
    helps = _text(raw.get("how_it_helps"), f"{ticket}: how it helps")
    # Making a story still refuses an unsourced "how it helps". A model card keeps the
    # claim so `check_card` can mark it the same way as an unsourced "what changed".
    if helps and not any(s["claim"] == "how_it_helps" for s in sources) and not from_model:
        raise StoryInvalid(f"{ticket}: how it helps needs a source "
                           "(a ticket in the release, its evidence, or its PRD section)")
    rec = facts[ticket]
    card = {
        "ticket": ticket,
        "group": group,
        "title": _text(raw.get("title"), f"{ticket}: title", required=True),
        "what_changed": _text(raw.get("what_changed"), f"{ticket}: what changed"),
        "how_it_helps": helps,
        "prd": rec.get("prd"),
        "model": rec.get("model"),
        "send_backs": int(rec.get("send_backs") or 0),
        # Under the hood is never large: the layout wins over what the card says.
        "large": bool(raw.get("large")) and group != UNDER_THE_HOOD,
        "order": order,
        "picture": _picture(raw.get("picture"), ticket, group, reading),
        "try_it": _try_it(raw.get("try_it"), ticket, reading, from_model=from_model),
        "sources": sources,
    }
    # Security flag, its confirmation and who removed it (GRPH-3759). Kept only when set, so a
    # card with none round-trips unchanged. The model may add the flag; confirmation and the
    # removal record are a person's act, so a model-written card cannot carry them.
    if raw.get("security") is True:
        card["security"] = True
    if not from_model:
        confirmed = raw.get("security_confirmed")
        if isinstance(confirmed, str) and confirmed.strip():
            card["security_confirmed"] = confirmed.strip()
        removed = raw.get("security_removed_by")
        if isinstance(removed, str) and removed.strip():
            card["security_removed_by"] = removed.strip()
    reasons = raw.get("reasons")
    if reasons is not None:
        if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
            raise StoryInvalid(f"{ticket}: reasons must be a list of text")
        kept = [r.strip() for r in reasons if r.strip()]
        if kept:
            card["reasons"] = kept
    return card


def make_story(version: str, facts: dict[str, dict], draft: dict, *, reading: bool = False,
               source_texts: dict | None = None) -> dict:
    """A valid story for release `version`, from `draft` and the records in `facts`.

    `facts` maps each ticket in the release to `{"model", "send_backs", "prd"}`. Raises
    `StoryInvalid` for an unknown format version, a ticket not in the release, a missing or
    repeated ticket, an unknown template, a "how it helps" with no source, or two cards
    with the same place in the order."""
    if not isinstance(draft, dict):
        raise StoryInvalid("the draft is an object")
    fv = draft.get("format_version", FORMAT_VERSION)
    if fv != FORMAT_VERSION or isinstance(fv, bool):
        raise StoryInvalid(f"unknown format version {fv!r}; this server reads {FORMAT_VERSION}")
    raw_cards = draft.get("cards")
    if not isinstance(raw_cards, list):
        raise StoryInvalid("the draft has a list of cards")
    cards = [_card(c, facts, reading) for c in raw_cards]
    seen: dict[str, int] = {}
    for c in cards:
        seen[c["ticket"]] = seen.get(c["ticket"], 0) + 1
    repeated = sorted(t for t, n in seen.items() if n > 1)
    if repeated:
        raise StoryInvalid(f"more than one card for {', '.join(repeated)}")
    missing = sorted(set(facts) - set(seen))
    if missing:
        raise StoryInvalid(f"no card for {', '.join(missing)}")
    orders: dict[int, str] = {}
    for c in cards:
        if c["order"] in orders:
            raise StoryInvalid(f"{orders[c['order']]} and {c['ticket']} share place {c['order']}")
        orders[c["order"]] = c["ticket"]
    large = sum(1 for c in cards if c["large"])
    if large > MAX_LARGE:
        raise StoryInvalid(f"{large} large cards; at most {MAX_LARGE} can be large")
    if source_texts is not None:
        from app.services import release_story_rules as rules

        rules.mark_cards(cards, source_texts, rules.record_numbers(facts))
    cards.sort(key=lambda c: (_band(c), c["order"]))
    by_group = {g: sum(1 for c in cards if c["group"] == g) for g in GROUPS}
    return {"format_version": FORMAT_VERSION, "release": version,
            "totals": {"tickets": len(cards), "by_group": by_group}, "cards": cards}


def validate_story(story: dict, facts: dict[str, dict], *,
                   source_texts: dict | None = None) -> dict:
    """Check a finished story file; returns it as the records say it should read.

    A valid file round-trips: `validate_story(s, facts) == s`. Saving a draft passes
    `source_texts` so a card that fails a source or number rule is marked with the reason."""
    if not isinstance(story, dict):
        raise StoryInvalid("a story is an object")
    version = _text(story.get("release"), "the release version", required=True)
    return make_story(version, facts, story, source_texts=source_texts)


def save_story(story: dict, facts: dict[str, dict], source_texts: dict) -> dict:
    """A draft stored for approval: shape is checked, and a card that fails a source or
    number rule is kept with the reasons on it. Approving needs a clean result (GRPH-3760)."""
    if source_texts is None:
        raise StoryInvalid("source texts are required to save a story")
    return validate_story(story, facts, source_texts=source_texts)


def ticket_facts(db: Session, release: Release) -> dict[str, dict]:
    """The records for each ticket in a release: its model, send-backs and PRD."""
    facts: dict[str, dict] = {}
    for t in releases_svc.release_tasks(db, release)["tasks"]:
        facts[t["id"]] = {"model": None, "send_backs": 0, "prd": None}
    if not facts:
        return facts
    items = db.scalars(select(Item).where(Item.project_id == release.project_id)).all()
    by_key = {i.key: i for i in items if i.key in facts}
    for key, item in by_key.items():
        rows = db.scalars(select(Delegation).where(Delegation.item_id == item.id)
                          .order_by(Delegation.id)).all()
        model = next((d.declared_model for d in reversed(rows)
                      if d.outcome == "signed_off" and d.declared_model), None)
        facts[key] = {"model": model or next((d.declared_model for d in reversed(rows)
                                              if d.declared_model), None),
                      "send_backs": sum(1 for d in rows if d.outcome == "bounced"),
                      "prd": item.prd_key}
    return facts


def read_story(raw, facts: dict[str, dict] | None = None) -> dict | None:
    """A story file as the server shows it, or None when there is no usable story.

    Reading is kinder than making: a card whose picture template is unknown is kept without
    its picture. An unknown format version, or a file that fails validation for any other
    reason, is no story; the caller shows today's grouped notes. Reading an approved page
    checks the file's shape only: the approver decided, and a ticket edited later must not
    hide a page that is out."""
    if not isinstance(raw, dict):
        return None
    if facts is None:
        # A server without this release's tickets: the file's own card facts stand.
        facts = {}
        for c in raw.get("cards") if isinstance(raw.get("cards"), list) else []:
            if isinstance(c, dict) and isinstance(c.get("ticket"), str):
                facts[c["ticket"].strip()] = {k: c.get(k) for k in RECORD_FIELDS}
    try:
        version = _text(raw.get("release"), "the release version", required=True)
        return make_story(version, facts, raw, reading=True)
    except StoryInvalid:
        return None


def tickets_linked(db: Session, story: dict) -> bool:
    """True when this server holds the story's tickets (Graphban's own), so cards can link."""
    from app import tagging
    from app.models import Project

    for c in story.get("cards", []):
        parsed = tagging.parse(c["ticket"])
        if not parsed or parsed[1] != "item":
            continue
        tag, _kind, number = parsed
        found = db.scalar(select(Item.id).join(Project, Project.id == Item.project_id)
                          .where(Project.tag == tag, Item.number == number).limit(1))
        if found is not None:
            return True
    return False

"""The rules a release-story draft must pass: sources and numbers (GRPH-3758, GRPH-3759, P177).

Graphban checks these itself; the model never judges its own draft. A check answers "does the
named source exist, and is every number in the source?" It does not judge whether a sentence is
a fair reading of its source: that is the approver's call.

`texts` maps each ticket key in the release to what its sources say:
`{"ticket": title + description, "evidence": notes and measurements, "prd_section": section text}`.
`records` is the set of numbers Graphban's own records hold (ticket counts, send-backs).
"""
# area: accounts
from __future__ import annotations

import re

from app.services import release_story as story_svc

WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
         "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "twenty": 20,
         "once": 1, "twice": 2, "thrice": 3, "double": 2, "triple": 3}
#: "one" and "once" are ordinary words ("one page", "in one place"). Count them only in a
#: comparison ("one times") or with a unit ("one ms").
_SOFT = ("one", "once")
_HARD = tuple(w for w in WORDS if w not in _SOFT)
_KEY = re.compile(r"\b[A-Z][A-Z0-9]*-P?\d+\b")
_VERSION = re.compile(r"\b\d+(?:\.\d+){2,}\b")
_NUM = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)*)(?![\w])|\b(" + "|".join(_HARD) + r")\b", re.I)
_TIMES = re.compile(r"\b(over |more than |nearly )?(\d+(?:\.\d+)?|" + "|".join(WORDS) +
                    r")(?: times|x|×)(?!\w)", re.I)
_SOFT_UNIT = re.compile(r"\b(?:one|once)\s+(?:ms|s|sec|seconds?|minutes?|min|%|MB|GB)\b", re.I)
_MEASURE = re.compile(r"(?:\d|\bone\b|\bonce\b)\s*(?:ms|s|sec|seconds?|minutes?|min|%|MB|GB)\b|"
                      r"(?:\d+(?:\.\d+)?|\bone\b|\bonce\b)\s*(?:times|x|×)\s+"
                      r"(?:faster|slower|smaller|larger)", re.I)
_MEASURED_BY = re.compile(r"measured by .+? on .+", re.I)


def _value(token: str) -> float | None:
    t = token.lower()
    if t in WORDS:
        return float(WORDS[t])
    try:
        return float(t.replace(",", ""))
    except ValueError:
        return None


def numbers(text: str) -> set[float]:
    """Every number in `text`, as digits or as a word such as "twice". Ticket keys and
    version strings are not numbers. "one" and "once" count only in a comparison or with
    a unit."""
    text = _VERSION.sub(" ", _KEY.sub(" ", text or ""))
    out = set()
    for m in _NUM.finditer(text):
        v = _value(m.group(1) or m.group(2))
        if v is not None:
            out.add(v)
    if _SOFT_UNIT.search(text):
        out.add(1.0)
    for m in _TIMES.finditer(text):
        n = _value(m.group(2))
        if n == 1.0:
            out.add(1.0)
    return out


def _walk(value):
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        yield float(value)
    elif isinstance(value, str):
        yield from numbers(value)
    elif isinstance(value, dict):
        for v in value.values():
            yield from _walk(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _walk(v)


def _source_text(card: dict, texts: dict) -> tuple[str, list[str]]:
    """The joined text of the card's sources, and the reasons a named source does not exist."""
    parts, problems = [], []
    for s in card.get("sources") or []:
        ref = s["ref"].split("#", 1)[0].strip()
        have = texts.get(ref)
        if have is None:
            problems.append(f"{card['ticket']}: source {s['ref']} is not a ticket in this release")
            continue
        body = have.get(s["kind"])
        if body is None:
            problems.append(f"{card['ticket']}: {s['ref']} has no {s['kind']} to cite")
            continue
        parts.append(body)
    return "\n".join(parts), problems


def _comparison_ok(n: float, over: bool, pool: set[float]) -> bool:
    for a in pool:
        for b in pool:
            if b > 0 and a != b and (a / b > n if over else a / b >= n):
                return True
    return False


def is_plain(card: dict) -> bool:
    """A plain card: ticket title, under the hood, no claims, no picture, no sources.

    Sitting in the hood is not enough: leftover claims still show in the sheet, so they
    are judged. Moving a card there (`edit_card`) strips those claims and restores the
    ticket title, which is what makes the card plain."""
    return (card.get("group") == story_svc.UNDER_THE_HOOD
            and not (card.get("what_changed") or "").strip()
            and not (card.get("how_it_helps") or "").strip()
            and not (card.get("sources") or [])
            and not card.get("picture"))


def _ticket_title(card: dict, texts: dict) -> str:
    """The ticket's own title: the first line of its source text, or the ticket key."""
    body = ((texts.get(card.get("ticket")) or {}).get("ticket") or "").strip()
    if body:
        return body.split("\n", 1)[0].strip() or (card.get("ticket") or "")
    return card.get("ticket") or ""


def make_plain(card: dict, texts: dict) -> dict:
    """Drop claims, picture, sources and try-it, and restore the ticket title. Under the
    hood is a list of ticket titles; leftover text or a leftover place would still open
    in the sheet, and a leftover unknown page would still mark the card."""
    card["group"] = story_svc.UNDER_THE_HOOD
    card["title"] = _ticket_title(card, texts)
    card["what_changed"] = ""
    card["how_it_helps"] = ""
    card["picture"] = None
    card["try_it"] = None
    card["sources"] = []
    card["large"] = False
    return card


def _title_problems(card: dict, texts: dict, records: set[float] | frozenset) -> list[str]:
    """Numbers in the title that the ticket (and records) do not hold. The page shows
    the title even under the hood, so a plain card is still judged on it."""
    t = card["ticket"]
    own = numbers((texts.get(t) or {}).get("ticket") or "")
    title = card.get("title") or ""
    return [f"{t}: the number {n:g} is in no source"
            for n in sorted(numbers(title) - own - set(records))]


def _try_it_problems(card: dict) -> list[str]:
    """"Try it out" must point to a page in this release's list of pages (or be a command)."""
    place = card.get("try_it")
    if not place:
        return []
    from app.services import app_pages

    why = app_pages.check_try_it(place)
    return [f"{card['ticket']}: try it out: {why}"] if why else []


def check_card(card: dict, texts: dict, records: set[float] | frozenset = frozenset()) -> list[str]:
    """The reasons `card` fails; an empty list means it passes.

    A plain card never fails a claim rule. Its title is still checked: the page shows it.
    A card's own ticket is always a source for its title."""
    if is_plain(card):
        return _title_problems(card, texts, records) + _try_it_problems(card)
    t = card["ticket"]
    problems: list[str] = _try_it_problems(card)
    claims = {"what_changed": card.get("what_changed") or "",
              "how_it_helps": card.get("how_it_helps") or ""}
    for claim, text in claims.items():
        if text and not any(s["claim"] == claim for s in card.get("sources") or []):
            problems.append(f"{t}: {claim.replace('_', ' ')} names no source")
    body, missing = _source_text(card, texts)
    problems += missing
    pool = numbers(body)
    allowed = pool | set(records)
    own = numbers((texts.get(t) or {}).get("ticket") or "")
    title_allowed = allowed | own
    title = card.get("title") or ""
    prose = " ".join([title, *claims.values()])
    derived: set[float] = set()
    for m in _TIMES.finditer(prose):
        n = _value(m.group(2))
        if n is None:
            continue
        if n in allowed:
            continue
        if _comparison_ok(n, bool(m.group(1)), pool):
            derived.add(n)
    for n in sorted(numbers(title) - title_allowed - derived):
        problems.append(f"{t}: the number {n:g} is in no source")
    claim_prose = " ".join(claims.values())
    for n in sorted(numbers(claim_prose) - allowed - derived):
        problems.append(f"{t}: the number {n:g} is in no source")
    pic = card.get("picture")
    if pic:
        for n in sorted(set(_walk(pic["values"])) - allowed):
            problems.append(f"{t}: the picture's number {n:g} is in no source")
        if pic["template"].startswith("before_after"):
            vals = pic["values"]
            for side in ("before", "after"):
                if not set(_walk(vals.get(side))):
                    problems.append(f"{t}: the picture needs a {side} value from a source")
    vals = (pic or {}).get("values") or {}
    said = _MEASURED_BY.search(prose) or (vals.get("measured_by") and vals.get("measured_on"))
    if _MEASURE.search(prose) and not said:
        problems.append(f"{t}: a measurement says who measured it and on what "
                        "(\"measured by ... on ...\")")
    problems += _problem_text(card, texts)
    return problems


# --- Security cards (GRPH-3759) ----------------------------------------------------------------
#: A security card says what is better now, never what was wrong. Graphban catches only the
#: plain case: a run of this many words copied from the ticket's problem description. A card
#: that says the same thing in other words is the person's to catch.
SHINGLE = 6
_WORD = re.compile(r"[a-z0-9']+")
_ACCESS = re.compile(r"\b(access|keys?|permissions?)\b", re.I)
REMOVERS = ("owner", "admin")
SECURITY_REMINDER = "Check that this card does not reveal the weakness or how it could be used."


def _words(text: str) -> list[str]:
    return _WORD.findall((text or "").lower())


def problem_description(ticket_text: str) -> str:
    """The ticket's text without its title line and its Acceptance section."""
    out = []
    for ln in (ticket_text or "").split("\n")[1:]:
        if re.match(r"\s*#{1,6}\s*acceptance\b", ln, re.I):
            break
        out.append(ln)
    return "\n".join(out)


def ticket_marked_security(item, finding_item_keys: set[str] | frozenset | None = None) -> bool:
    """A ticket is marked security by severity, a `security` tag in any letter case, or
    because it was filed from a security finding of a spec review."""
    if (getattr(item, "severity", None) or "") == "security":
        return True
    for tag in getattr(item, "tags", None) or []:
        if isinstance(tag, str) and tag.lower() == "security":
            return True
    key = getattr(item, "key", None)
    return bool(key and finding_item_keys and key in finding_item_keys)


def ticket_marked(card: dict, texts: dict) -> bool:
    """The card's ticket is marked security, whether or not the flag was later removed."""
    return bool((texts.get(card["ticket"]) or {}).get("security"))


def is_security(card: dict, texts: dict) -> bool:
    """Flagged by the ticket (marked security), the AI or a person.

    A recorded removal wins over the ticket's mark until the card is flagged again."""
    if card.get("security"):
        return True
    if card.get("security_removed_by"):
        return False
    return ticket_marked(card, texts)


def _problem_text(card: dict, texts: dict) -> list[str]:
    # Copied problem text is checked on a marked ticket even after the flag is removed.
    if not (card.get("security") or ticket_marked(card, texts)):
        return []
    problem = _words(problem_description((texts.get(card["ticket"]) or {}).get("ticket") or ""))
    have = {tuple(problem[i:i + SHINGLE]) for i in range(len(problem) - SHINGLE + 1)}
    if not have:
        return []
    prose = _words(" ".join([card.get("title") or "", card.get("what_changed") or "",
                             card.get("how_it_helps") or ""]))
    if any(tuple(prose[i:i + SHINGLE]) in have for i in range(len(prose) - SHINGLE + 1)):
        return [f"{card['ticket']}: a security card has text from the ticket's problem "
                "description; say what is better now, not what was wrong"]
    return []


def flag_security(cards: list[dict], texts: dict) -> list[dict]:
    """Set the flag on every card whose ticket is marked security. Never clears one.
    A recorded removal is left alone until a person or the AI flags the card again."""
    for c in cards:
        if ticket_marked(c, texts) and not c.get("security_removed_by"):
            c["security"] = True
    return cards


def set_security(card: dict, flag: bool, *, by: str, role: str | None, is_ai: bool = False
                 ) -> dict:
    """Add or remove a card's security flag. The AI can add it, never remove it; only an owner
    or admin can remove it, and who did is recorded. Removing clears the confirmation."""
    if flag:
        card["security"] = True
        card.pop("security_removed_by", None)
        return card
    if not card.get("security"):
        return card
    if is_ai or role not in REMOVERS:
        raise story_svc.StoryInvalid("only an owner or admin can remove a security flag")
    card.pop("security", None)
    card.pop("security_confirmed", None)
    card["security_removed_by"] = by
    return card


def _read_digest(card: dict) -> str:
    """What a person read when confirming: the title, the text and the picture."""
    import hashlib
    import json

    seen = [card.get("title") or "", card.get("what_changed") or "", card.get("how_it_helps") or "",
            card.get("picture")]
    return hashlib.sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()[:16]


def confirm_security(card: dict) -> dict:
    """Confirming covers the text as read: a change to the title, text or picture needs a new
    confirmation (the digest no longer matches)."""
    card["security_confirmed"] = _read_digest(card)
    return card


def is_confirmed(card: dict) -> bool:
    return bool(card.get("security_confirmed")) and card["security_confirmed"] == _read_digest(card)


def unflagged_mentions(cards: list[dict], texts: dict) -> list[str]:
    """When nothing is flagged: tickets of unflagged cards that mention access, keys or
    permissions. The approval screen lists them; each is confirmed before approving."""
    if any(is_security(c, texts) for c in cards):
        return []
    return [c["ticket"] for c in cards
            if _ACCESS.search((texts.get(c["ticket"]) or {}).get("ticket") or "")]


def approval_blockers(cards: list[dict], texts: dict) -> list[str]:
    """Why a page with these cards cannot be approved yet, for security cards only."""
    out = [f"{c['ticket']}: confirm this security card. {SECURITY_REMINDER}"
           for c in cards if is_security(c, texts) and not is_confirmed(c)]
    by_key = {c["ticket"]: c for c in cards}
    out += [f"{t}: its ticket mentions access, keys or permissions; confirm the card is fine"
            for t in unflagged_mentions(cards, texts) if not is_confirmed(by_key[t])]
    return out


def edit_card(card: dict, changes: dict, texts: dict,
              records: set[float] | frozenset = frozenset()) -> dict:
    """Apply a person's edit (title, text, picture, sources, group, order) and run the checks
    again, so an old reason never decides. A changed title, text or picture voids the
    confirmation."""
    for k in ("title", "what_changed", "how_it_helps", "picture", "sources", "group", "large",
              "try_it", "order"):
        if k in changes:
            card[k] = changes[k]
    if card.get("group") == story_svc.UNDER_THE_HOOD:
        make_plain(card, texts)
    if card.get("security_confirmed") and card["security_confirmed"] != _read_digest(card):
        card.pop("security_confirmed", None)
    reasons = check_card(card, texts, records)
    if reasons:
        card["reasons"] = reasons
    else:
        card.pop("reasons", None)
    return card


def approval_check(cards: list[dict], texts: dict, records: set[float] | frozenset = frozenset()
                   ) -> list[str]:
    """Everything that stops a page being approved. The checks run again on the cards as they
    are now; reasons stored earlier are ignored. Page and API call this alike."""
    return check_story(cards, texts, records) + approval_blockers(cards, texts)


def require_approvable(cards: list[dict], texts: dict,
                       records: set[float] | frozenset = frozenset()) -> None:
    blockers = approval_check(cards, texts, records)
    if blockers:
        raise story_svc.StoryInvalid("; ".join(blockers))


def check_story(cards: list[dict], texts: dict, records: set[float] | frozenset = frozenset()
                ) -> list[str]:
    return [p for c in cards for p in check_card(c, texts, records)]


def require(cards: list[dict], texts: dict, records: set[float] | frozenset = frozenset()) -> None:
    """Raise `StoryInvalid` naming every failed rule, or return."""
    problems = check_story(cards, texts, records)
    if problems:
        raise story_svc.StoryInvalid("; ".join(problems))


def mark_cards(cards: list[dict], texts: dict, records: set[float] | frozenset = frozenset()
               ) -> list[dict]:
    """Keep every card. A card that fails a rule carries the reasons; a clean card does not."""
    flag_security(cards, texts)
    for c in cards:
        reasons = check_card(c, texts, records)
        if reasons:
            c["reasons"] = reasons
        else:
            c.pop("reasons", None)
    return cards


def source_texts(items, section_text: dict[str, str] | None = None,
                 finding_item_keys: set[str] | frozenset | None = None) -> dict[str, dict]:
    """What each ticket's sources say, from the ticket rows of the release.

    `section_text` maps a ticket key to its PRD section body at the version the ticket was
    built from. Without it, `prd_section` is only the heading the item stores.
    `finding_item_keys` are tickets filed from a spec-review security finding."""
    section_text = section_text or {}
    out: dict[str, dict] = {}
    for i in items:
        ev = []
        for row in i.evidence or []:
            if isinstance(row, dict):
                ev.append(" ".join(str(v) for v in row.values() if v is not None))
        body = section_text.get(i.key)
        out[i.key] = {"ticket": f"{i.title}\n{i.description or ''}", "evidence": "\n".join(ev),
                      "security": ticket_marked_security(i, finding_item_keys),
                      "prd_section": body if body is not None else (i.prd_section or "")}
    return out


def record_numbers(facts: dict[str, dict]) -> set[float]:
    """Numbers Graphban's own records hold: the ticket count and each ticket's send-backs."""
    return {float(len(facts))} | {float(f.get("send_backs") or 0) for f in facts.values()}

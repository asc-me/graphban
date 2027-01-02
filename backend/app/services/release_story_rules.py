"""The rules a release-story draft must pass: sources and numbers (GRPH-3758, P177).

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
    """A plain card: ticket title, under the hood, no claims, no picture, no sources."""
    return (card.get("group") == story_svc.UNDER_THE_HOOD
            and not (card.get("what_changed") or "").strip()
            and not (card.get("how_it_helps") or "").strip()
            and not (card.get("sources") or [])
            and not card.get("picture"))


def check_card(card: dict, texts: dict, records: set[float] | frozenset = frozenset()) -> list[str]:
    """The reasons `card` fails; an empty list means it passes.

    A plain card never fails a rule. A card's own ticket is always a source for its title."""
    if is_plain(card):
        return []
    t = card["ticket"]
    problems: list[str] = []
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
    return problems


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
    for c in cards:
        reasons = check_card(c, texts, records)
        if reasons:
            c["reasons"] = reasons
        else:
            c.pop("reasons", None)
    return cards


def source_texts(items, section_text: dict[str, str] | None = None) -> dict[str, dict]:
    """What each ticket's sources say, from the ticket rows of the release.

    `section_text` maps a ticket key to its PRD section body at the version the ticket was
    built from. Without it, `prd_section` is only the heading the item stores."""
    section_text = section_text or {}
    out: dict[str, dict] = {}
    for i in items:
        ev = []
        for row in i.evidence or []:
            if isinstance(row, dict):
                ev.append(" ".join(str(v) for v in row.values() if v is not None))
        body = section_text.get(i.key)
        out[i.key] = {"ticket": f"{i.title}\n{i.description or ''}", "evidence": "\n".join(ev),
                      "prd_section": body if body is not None else (i.prd_section or "")}
    return out


def record_numbers(facts: dict[str, dict]) -> set[float]:
    """Numbers Graphban's own records hold: the ticket count and each ticket's send-backs."""
    return {float(len(facts))} | {float(f.get("send_backs") or 0) for f in facts.values()}

"""Rules every decomposition keeps (GRPH-2769).

Eight checks on a decompose dry-run, true for any PRD. Each check takes one
proposal (rule 6 takes the cycle-cut report) and returns findings. ``check_rules``
runs every check. The corpus test calls ``check_corpus_file``: it reads the PRD
markdown and the exceptions listed beside it.

An empty finding list means every check ran and none fired. It does not mean the
result was missing. A result with no ``proposals`` key, or a proposal with no
``acceptance`` or ``touchpoints``, is an ``unread`` finding.

A listed exception is ``{section, rule, reason}``. ``rule`` is ``"1"`` … ``"8"``
or the slug in ``RULE_NAMES``. ``check_rules`` skips findings that exception
covers. An exception that covers nothing is a ``stale_exception`` finding, so
CI fails until it is removed. A missing sidecar is an empty list that was
looked for, not a skip.

Rule 4 demands a dependency only when a section names, in backticks, a state or
record another section defines in backticks. A reference without backticks is
not a finding. ``expected_links`` are the dependencies the text cannot show;
a missing one fails rule 4. An extra dependency never fails rule 4.

Rule 7 (GRPH-2809) reads the PRD text with its own reader, not with decompose's
``own_acceptance_split``. A parser both sides share would agree with itself
when it stops reading the list.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from app.services.prds import (
    _ACCEPTANCE_SECTION_KEYS,
    _BACKTICK_SPAN,
    _CLI_COMMAND,
    _FENCED_BLOCK,
    _BACKEND_PIN,
    _FRONTEND_PIN,
    _STATE_VALUE,
    _section_key,
    acceptance_clauses,
    restated_by,
    section_bodies,
)

RULE_NAMES = {
    "1": "frontend_layer",
    "2": "backend_layer",
    "3": "cli_layer",
    "4": "defined_name",
    "5": "thin",
    "6": "cycle_cut",
    "7": "own_acceptance",
    "8": "sibling_tests",
}
_SLUGS = {slug: number for number, slug in RULE_NAMES.items()}

# "A user API key is refused" names a credential, not an API (GRPH-2886).
_NAMES_API = re.compile(
    r"\bAPI\b(?![\s-]+keys?\b)|`(?:GET|POST|PUT|PATCH|DELETE)\s+/[^`\n]+`",
    re.IGNORECASE,
)
_NAMES_STORED_FIELD = re.compile(
    r"\bstored\s+fields?\b"
    r"|\bfields?\b[^.\n]{0,80}\bstored\b"
    r"|\bstored\b[^.\n]{0,80}\bfields?\b",
    re.IGNORECASE,
)
_NAMES_MIGRATION = re.compile(r"\bmigrations?\b|\balembic\b", re.IGNORECASE)
_RECORD_BT = re.compile(
    r"`([^`/\n]+)`\s+is a record\b"
    r"|`([^`/\n]+)`(?:\s+[A-Za-z][\w-]*){1,6}\s+is a record\b"
    r"|\bis a record\b[^.\n]{0,40}`([^`/\n]+)`",
    re.IGNORECASE,
)
_NONE_KEPT = re.compile(r"none was kept", re.IGNORECASE)
_RULES_COMMENT = re.compile(r"<!--\s*decompose-rules\b.*?-->", re.DOTALL)
_HEADING_LINE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST_ITEM = re.compile(r"^(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")
_CHECKBOX = re.compile(r"^\[[ xX]\]\s+")
_NEEDS_MARK = re.compile(r"^\[needs:[^\]]*\]\s*|\s*\{needs:[^}]*\}\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Finding:
    """One rule that a proposal broke. ``rule`` is ``"1"`` … ``"8"``, ``unread`` or ``stale_exception``."""

    rule: str
    section: str
    detail: str

    def __str__(self) -> str:
        name = RULE_NAMES.get(self.rule, self.rule)
        place = f'"{self.section}"' if self.section else "the result"
        return f"rule {self.rule} ({name}) on {place}: {self.detail}"


def canonical_rule(value) -> str:
    """``"1"`` or ``"frontend_layer"`` → ``"1"``. Anything else is refused."""
    text = str(value).strip().lower()
    if text in RULE_NAMES:
        return text
    if text in _SLUGS:
        return _SLUGS[text]
    known = ", ".join(f"{n} ({s})" for n, s in RULE_NAMES.items())
    raise ValueError(f"unknown decompose rule {value!r}; known rules are {known}")


def exceptions_path(prd_path: Path | str) -> Path:
    """The sidecar beside a corpus PRD: ``GRPH-P138.md`` → ``GRPH-P138.exceptions.json``."""
    return Path(prd_path).with_suffix(".exceptions.json")


def load_listed(prd_path: Path | str) -> dict:
    """Exceptions and expected links for one corpus PRD.

    Reads the sidecar next to the file, and a ``<!-- decompose-rules {json} -->``
    comment in the markdown. Both are concatenated and de-duplicated. A missing
    sidecar and a missing comment is ``looked`` with empty lists. A file or a
    comment that does not parse raises: an empty list there would skip a listed
    exception and report a clean pass.
    """
    path = Path(prd_path)
    text = path.read_text() if path.is_file() else ""
    rows_e: list[dict] = []
    rows_l: list[dict] = []
    side = exceptions_path(path)
    if side.is_file():
        exc, links = _parse_listed(_read_json(side), str(side))
        rows_e.extend(exc)
        rows_l.extend(links)
    for payload in _comment_payloads(text):
        exc, links = _parse_listed(payload, f"{path} decompose-rules comment")
        rows_e.extend(exc)
        rows_l.extend(links)
    return {
        "exceptions": _dedupe(rows_e, ("section", "rule", "reason")),
        "expected_links": _dedupe(rows_l, ("section", "depends_on", "reason")),
        "looked": True,
    }


def check_corpus_file(prd_path: Path | str, result: dict) -> list[Finding]:
    """Check one corpus PRD file against a decompose dry-run of its body."""
    path = Path(prd_path)
    listed = load_listed(path)
    return check_rules(
        path.read_text() if path.is_file() else "",
        result,
        exceptions=listed["exceptions"],
        expected_links=listed["expected_links"],
    )


def check_rules(
    body: str,
    result: dict,
    *,
    exceptions: list[dict] | None = None,
    expected_links: list[dict] | None = None,
) -> list[Finding]:
    """Every rule against one decompose result, then the exception list.

    ``exceptions is None`` and ``[]`` are the same: a list that was supplied
    empty. Stale rows are findings. A result that is not a decompose reply
    (no ``proposals``) returns one ``unread`` finding and does not call the
    rules, so an exception is not reported stale for a result nobody read.
    """
    if not isinstance(result, dict) or "proposals" not in result:
        return [Finding(
            "unread", "",
            "proposals is absent, so the rules were not applied",
        )]
    proposals = result.get("proposals")
    if not isinstance(proposals, list):
        return [Finding(
            "unread", "",
            "proposals is not a list, so the rules were not applied",
        )]
    listed = _normalize_exceptions(exceptions)
    links = _normalize_links(expected_links)
    findings: list[Finding] = []
    seen: set[str] = set()
    for proposal in proposals:
        if not isinstance(proposal, dict):
            findings.append(Finding("unread", "", "a proposal is not an object"))
            continue
        section = _section(proposal)
        seen.add(section)
        findings.extend(check_frontend_layer(proposal, result))
        findings.extend(check_backend_layer(proposal, result))
        findings.extend(check_cli_layer(proposal, result))
        findings.extend(check_defined_name(proposal, body, expected_links=links))
        findings.extend(check_thin(proposal, result))
        findings.extend(check_own_acceptance(proposal, body))
        findings.extend(check_sibling_tests(proposal))
    for link in links:
        if link["section"] not in seen:
            why = f" ({link['reason']})" if link["reason"] else ""
            findings.append(Finding(
                "4", link["section"],
                f'expected link to "{link["depends_on"]}"{why} has no proposal to check',
            ))
    findings.extend(check_cycle_cut(result))
    return _apply_exceptions(findings, listed)


_SIBLING_EVIDENCE = re.compile(r"^sibling test of `([^`]+)`")


def check_sibling_tests(proposal: dict) -> list[Finding]:
    """Rule 8 (GRPH-2815). One source file brings at most three backend sibling tests."""
    brought: dict[str, set[str]] = {}
    for entry in proposal.get("touchpoint_evidence") or []:
        matched = _SIBLING_EVIDENCE.match(entry.get("evidence") or "")
        if matched and entry["path"].startswith("backend/tests/"):
            brought.setdefault(matched.group(1).split("::", 1)[0], set()).add(entry["path"])
    return [
        Finding("8", _section(proposal),
                f"`{source}` brings {len(tests)} sibling tests, and three is the most")
        for source, tests in sorted(brought.items()) if len(tests) > 3
    ]


def check_frontend_layer(proposal: dict, result: dict) -> list[Finding]:
    """Rule 1. Every acceptance clause is a frontend test → ``web/``, no ``cli/``, listed in ``ui_items``."""
    section = _section(proposal)
    clauses = _clauses(proposal)
    if clauses is None:
        return [_unread(section, "acceptance")]
    if not _all_frontend(clauses):
        return []
    paths = _paths(proposal)
    if paths is None:
        return [_unread(section, "touchpoints")]
    findings: list[Finding] = []
    if not _under(paths, "web/"):
        findings.append(Finding(
            "1", section,
            "acceptance clauses are all frontend tests and no touchpoint is under web/",
        ))
    if _under(paths, "cli/"):
        findings.append(Finding(
            "1", section,
            "acceptance clauses are all frontend tests and a touchpoint is under cli/",
        ))
    if "ui_items" not in result:
        findings.append(Finding(
            "1", section,
            "acceptance clauses are all frontend tests and ui_items is absent",
        ))
    elif section not in _ui_sections(result):
        findings.append(Finding(
            "1", section,
            "acceptance clauses are all frontend tests and the section is not listed in ui_items",
        ))
    return findings


def check_backend_layer(proposal: dict, _result: dict) -> list[Finding]:
    """Rule 2. Acceptance that names an API, a stored field, or a migration → a ``backend/`` touchpoint."""
    section = _section(proposal)
    clauses = _clauses(proposal)
    if clauses is None:
        return [_unread(section, "acceptance")]
    named = _backend_triggers(clauses)
    if not named:
        return []
    paths = _paths(proposal)
    if paths is None:
        return [_unread(section, "touchpoints")]
    if _under(paths, "backend/"):
        return []
    label = _join_named(named)
    return [Finding(
        "2", section,
        f"acceptance names {label} and no touchpoint is under backend/",
    )]


def check_cli_layer(proposal: dict, _result: dict) -> list[Finding]:
    """Rule 3. Acceptance that names a CLI command → a ``cli/`` touchpoint.

    A section whose clauses are all frontend tests is rule 1's. The command
    it quotes is what the page tells a person to run, and rule 1 forbids a
    ``cli/`` path (GRPH-2740). Demanding one here would fail that page.
    """
    section = _section(proposal)
    clauses = _clauses(proposal)
    if clauses is None:
        return [_unread(section, "acceptance")]
    if _all_frontend(clauses):
        return []
    command = _cli_command(clauses)
    if not command:
        return []
    paths = _paths(proposal)
    if paths is None:
        return [_unread(section, "touchpoints")]
    if _under(paths, "cli/"):
        return []
    return [Finding(
        "3", section,
        f"acceptance names the CLI command `{command}` and no touchpoint is under cli/",
    )]


def check_defined_name(
    proposal: dict,
    body: str,
    expected_links: list[dict] | None = None,
) -> list[Finding]:
    """Rule 4. A backticked state or record another section defines → a dependency.

    Only the strict case. An extra dependency is not a finding. Expected links
    whose ``section`` is this proposal are demanded even when the text has no
    backticks. Links for other sections are ignored here; ``check_rules``
    reports one whose section was never proposed.
    """
    section = _section(proposal)
    texts = _section_texts(body)
    use = _use_text(proposal, texts)
    spans = _spans(use)
    depends = _depends_on(proposal)
    findings: list[Finding] = []
    for token, kind, owner in _defined_elsewhere(texts, section):
        if token.lower() not in spans:
            continue
        if owner in depends:
            continue
        findings.append(Finding(
            "4", section,
            f"names `{token}` in backticks, which \"{owner}\" defines as a {kind}, "
            f"and does not depend on \"{owner}\"",
        ))
    for link in _normalize_links(expected_links):
        if link["section"] != section:
            continue
        if link["depends_on"] in depends:
            continue
        why = f" ({link['reason']})" if link["reason"] else ""
        findings.append(Finding(
            "4", section,
            f'expected link to "{link["depends_on"]}"{why} is missing',
        ))
    return findings


def check_thin(proposal: dict, result: dict) -> list[Finding]:
    """Rule 5. One touchpoint fails only when the proposal is not flagged ``thin``.

    Two touchpoints, or one that carries a non-empty ``thin`` (on the proposal
    or in the result's ``thin`` list), keep the rule. Zero touchpoints is not
    one, so this rule does not fire.
    """
    section = _section(proposal)
    paths = _paths(proposal)
    if paths is None:
        return [_unread(section, "touchpoints")]
    unique = list(dict.fromkeys(paths))
    if len(unique) != 1:
        return []
    if _flagged_thin(proposal, result, section):
        return []
    return [Finding(
        "5", section,
        f"one touchpoint ({unique[0]}) and thin is not set",
    )]


def check_cycle_cut(result: dict) -> list[Finding]:
    """Rule 6. Each cycle cut names the link it kept, or says none was kept.

    An empty ``link_cycles`` list means the cut was looked for and none was
    made. A missing key means nobody looked.
    """
    if not isinstance(result, dict) or "link_cycles" not in result:
        return [Finding(
            "6", "",
            "link_cycles is absent, so a cut was not read",
        )]
    cycles = result.get("link_cycles")
    if not isinstance(cycles, list):
        return [Finding("6", "", "link_cycles is not a list, so a cut was not read")]
    findings: list[Finding] = []
    for index, row in enumerate(cycles):
        if not isinstance(row, dict):
            findings.append(Finding("6", "", f"link_cycles[{index}] is not a cut report"))
            continue
        if _cut_names_kept(row):
            continue
        cut = row.get("cut") if isinstance(row.get("cut"), dict) else {}
        section = str(cut.get("section") or "")
        other = str(cut.get("depends_on") or "")
        findings.append(Finding(
            "6", section,
            f'cycle cut of "{section}" → "{other}" names no kept link '
            "and does not say none was kept",
        ))
    return findings


def check_own_acceptance(proposal: dict, body: str) -> list[Finding]:
    """Rule 7. Each bullet of the section's own acceptance list is one of its clauses.

    GRPH-2809. GRPH-P136's sections each end with a ``### Acceptance`` list.
    Decompose counted only the ``## Acceptance criteria`` clauses it routed to a
    section, so GitLab and Origin were sized at 0 clauses and a split was refused.

    A bullet is carried when a clause on ``acceptance`` has its words, or when a
    clause there restates it (the routed clause is kept and the bullet is not
    counted twice). On a split, a carried bullet is on a piece or listed in
    ``unplaced_clauses``. A section with no such list has nothing to check.
    """
    section = _section(proposal)
    bullets = own_acceptance_bullets(section_bodies(_without_rules_comment(body)).get(section, ""))
    if not bullets:
        return []
    clauses = _clauses(proposal)
    if clauses is None:
        return [_unread(section, "acceptance")]
    carried_as = {bullet: _carrier(bullet, clauses) for bullet in bullets}
    missing = [
        bullet for bullet in bullets
        if carried_as[bullet] is None and not restated_by(bullet, clauses)
    ]
    findings: list[Finding] = []
    if missing:
        findings.append(Finding(
            "7", section,
            f"its own acceptance list has {len(bullets)} bullet(s) and {len(missing)} "
            f"of them are not on acceptance, first: {_short(missing[0])}",
        ))
    pieces = [sub for sub in proposal.get("sub_items") or [] if isinstance(sub, dict)]
    if not pieces:
        return findings
    placed: set[str] = set()
    for sub in pieces:
        for key in ("acceptance", "clauses"):
            placed.update(c for c in sub.get(key) or [] if isinstance(c, str))
    placed.update(c for c in proposal.get("unplaced_clauses") or [] if isinstance(c, str))
    dropped = [
        bullet for bullet in bullets
        if carried_as[bullet] is not None and carried_as[bullet] not in placed
    ]
    if dropped:
        findings.append(Finding(
            "7", section,
            f"the split leaves {len(dropped)} bullet(s) of its own acceptance list on no "
            f"piece and not in unplaced_clauses, first: {_short(dropped[0])}",
        ))
    return findings


def own_acceptance_bullets(text: str) -> list[str]:
    """The list items under an acceptance sub-heading inside one section's text.

    The sub-heading is ``###`` to ``######`` with an acceptance title. The next
    heading of any level ends the list. Each list item is one bullet, nested or
    not, which is how an item's acceptance is read. A checkbox and a
    ``{needs: …}`` mark are not part of the words. Text in a code fence is
    neither a heading nor an item.
    """
    bullets: list[str] = []
    inside = False
    in_fence = False
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        heading = _HEADING_LINE.match(stripped)
        if heading:
            inside = (
                len(heading.group(1)) >= 3
                and _section_key(heading.group(2)) in _ACCEPTANCE_SECTION_KEYS
            )
            continue
        if not inside:
            continue
        item = _LIST_ITEM.match(stripped)
        if not item:
            continue
        words = _NEEDS_MARK.sub(" ", _CHECKBOX.sub("", item.group(1)))
        words = " ".join(words.split())
        if words:
            bullets.append(words)
    return bullets


def _carrier(bullet: str, clauses: list[str]) -> str | None:
    """The clause that has the bullet's words, compared with whitespace folded."""
    want = _folded(bullet)
    for clause in clauses:
        if want and want in _folded(clause):
            return clause
    return None


def _folded(text: str) -> str:
    return " ".join((text or "").split()).lower()


def _short(text: str, limit: int = 80) -> str:
    flat = " ".join((text or "").split())
    return f'"{flat}"' if len(flat) <= limit else f'"{flat[:limit - 1]}…"'


def _apply_exceptions(findings: list[Finding], exceptions: list[dict]) -> list[Finding]:
    covered = {(row["section"], row["rule"]) for row in exceptions}
    fired = {(f.section, f.rule) for f in findings if f.rule in RULE_NAMES}
    kept = [f for f in findings if (f.section, f.rule) not in covered]
    for row in exceptions:
        if (row["section"], row["rule"]) in fired:
            continue
        name = RULE_NAMES[row["rule"]]
        kept.append(Finding(
            "stale_exception", row["section"],
            f'listed exception for rule {row["rule"]} ({name}) no longer fires '
            f'({row["reason"]}); remove it',
        ))
    return kept


def _normalize_exceptions(exceptions: list[dict] | None) -> list[dict]:
    rows = []
    for index, row in enumerate(exceptions or []):
        if not isinstance(row, dict):
            raise ValueError(f"exceptions[{index}] must be an object")
        section = row.get("section")
        reason = row.get("reason")
        if not isinstance(section, str) or not section.strip():
            raise ValueError(f"exceptions[{index}] needs a section")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"exceptions[{index}] needs a reason")
        rows.append({
            "section": section.strip(),
            "rule": canonical_rule(row.get("rule")),
            "reason": reason.strip(),
        })
    return _dedupe(rows, ("section", "rule", "reason"))


def _normalize_links(links: list[dict] | None) -> list[dict]:
    rows = []
    for index, row in enumerate(links or []):
        if not isinstance(row, dict):
            raise ValueError(f"expected_links[{index}] must be an object")
        section = row.get("section")
        depends = row.get("depends_on")
        reason = row.get("reason") or ""
        if not isinstance(section, str) or not section.strip():
            raise ValueError(f"expected_links[{index}] needs a section")
        if not isinstance(depends, str) or not depends.strip():
            raise ValueError(f"expected_links[{index}] needs depends_on")
        if not isinstance(reason, str):
            raise ValueError(f"expected_links[{index}] reason must be a string")
        rows.append({
            "section": section.strip(),
            "depends_on": depends.strip(),
            "reason": reason.strip(),
        })
    return _dedupe(rows, ("section", "depends_on", "reason"))


def _parse_listed(payload, source: str) -> tuple[list[dict], list[dict]]:
    if not isinstance(payload, dict):
        raise ValueError(f"{source} must be a JSON object")
    exceptions = payload.get("exceptions", [])
    links = payload.get("expected_links", [])
    if not isinstance(exceptions, list):
        raise ValueError(f"{source} exceptions must be a list")
    if not isinstance(links, list):
        raise ValueError(f"{source} expected_links must be a list")
    return _normalize_exceptions(exceptions), _normalize_links(links)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not JSON: {exc}") from exc


def _comment_payloads(text: str) -> list[dict]:
    payloads = []
    for match in re.finditer(r"<!--\s*decompose-rules\b", text or ""):
        rest = text[match.end():]
        end = rest.find("-->")
        if end < 0:
            raise ValueError("decompose-rules comment is not closed")
        blob = rest[:end].strip()
        if not blob:
            raise ValueError("decompose-rules comment is empty")
        try:
            payload = json.loads(blob)
        except json.JSONDecodeError as exc:
            raise ValueError(f"decompose-rules comment is not JSON: {exc}") from exc
        payloads.append(payload)
    return payloads


def _dedupe(rows: list[dict], keys: tuple[str, ...]) -> list[dict]:
    seen: set[tuple] = set()
    out = []
    for row in rows:
        identity = tuple(row.get(key) for key in keys)
        if identity in seen:
            continue
        seen.add(identity)
        out.append(row)
    return out


def _section(proposal: dict) -> str:
    name = proposal.get("section") if isinstance(proposal, dict) else ""
    return name.strip() if isinstance(name, str) else ""


def _unread(section: str, field: str) -> Finding:
    return Finding("unread", section, f"{field} is absent, so this rule was not applied")


def _clauses(proposal: dict) -> list[str] | None:
    if "acceptance" not in proposal or not isinstance(proposal.get("acceptance"), list):
        return None
    return [c for c in proposal["acceptance"] if isinstance(c, str)]


def _all_frontend(clauses: list[str]) -> bool:
    if not clauses:
        return False
    if not all(_FRONTEND_PIN.search(c) for c in clauses):
        return False
    return not any(_BACKEND_PIN.search(c) for c in clauses)


def _paths(proposal: dict) -> list[str] | None:
    """Touchpoints the proposal would hand a builder, including a split's pieces.

    ``None`` when ``touchpoints`` is missing or not a list: that is unread, not
    an empty placement. A piece's paths count, so a section whose only ``web/``
    file sits on a sub-item still has one.
    """
    if "touchpoints" not in proposal or not isinstance(proposal.get("touchpoints"), list):
        return None
    paths: list[str] = []
    for raw in proposal["touchpoints"]:
        if isinstance(raw, str) and raw.strip():
            paths.append(raw.split("::", 1)[0].strip())
    for sub in proposal.get("sub_items") or []:
        if not isinstance(sub, dict):
            continue
        for raw in sub.get("touchpoints") or []:
            if isinstance(raw, str) and raw.strip():
                paths.append(raw.split("::", 1)[0].strip())
    return paths


def _under(paths: list[str], prefix: str) -> bool:
    return any(path.startswith(prefix) for path in paths)


def _ui_sections(result: dict) -> set[str]:
    found = set()
    for row in result.get("ui_items") or []:
        if isinstance(row, dict) and isinstance(row.get("section"), str):
            found.add(row["section"])
    return found


def _backend_triggers(clauses: list[str]) -> list[str]:
    text = "\n".join(clauses)
    named = []
    if _NAMES_API.search(text):
        named.append("an API")
    if _NAMES_STORED_FIELD.search(text):
        named.append("a stored field")
    if _NAMES_MIGRATION.search(text):
        named.append("a migration")
    return named


def _join_named(named: list[str]) -> str:
    if len(named) == 1:
        return named[0]
    if len(named) == 2:
        return f"{named[0]} and {named[1]}"
    return f"{', '.join(named[:-1])} and {named[-1]}"


def _cli_command(clauses: list[str]) -> str:
    for clause in clauses:
        body = _FENCED_BLOCK.sub(" ", clause)
        for span in _BACKTICK_SPAN.finditer(body):
            token = " ".join(span.group(1).split())
            if not token or "/" in token or "*" in token:
                continue
            if _CLI_COMMAND.match(token):
                return token
    return ""


def _without_rules_comment(body: str) -> str:
    return _RULES_COMMENT.sub("", body or "")


def _section_texts(body: str) -> dict[str, str]:
    """Section title → the text that can define or use a backticked name.

    Clauses under an acceptance sub-heading are that section's, not the
    acceptance section's. The acceptance section itself is not an owner: a
    definition written only as a grouped clause belongs to the group.
    """
    cleaned = _without_rules_comment(body or "")
    raw = section_bodies(cleaned)
    grouped: dict[str, list[str]] = {}
    for clause, group in acceptance_clauses(cleaned):
        if group:
            grouped.setdefault(group, []).append(clause)
    titles = [title for title in raw if _section_key(title) not in _ACCEPTANCE_SECTION_KEYS]
    for group in grouped:
        if group not in titles:
            titles.append(group)
    texts: dict[str, str] = {}
    for title in titles:
        parts = [raw.get(title, ""), *grouped.get(title, [])]
        texts[title] = "\n".join(part for part in parts if part)
    return texts


def _defined_tokens(text: str) -> list[tuple[str, str]]:
    """``(token, kind)`` states and records this text defines in backticks."""
    body = _FENCED_BLOCK.sub(" ", text or "")
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(token: str, kind: str) -> None:
        token = " ".join((token or "").split())
        # A two-word record (`import run`) matches the CLI-command shape. The
        # record pattern already required "is a record", so the command shape
        # is not a reason to drop it. A path never reaches here: the pattern
        # refuses a slash inside the backticks.
        if not token or "/" in token:
            return
        key = token.lower()
        if key in seen:
            return
        seen.add(key)
        found.append((token, kind))

    for match in _STATE_VALUE.finditer(body):
        add((match.group(1) or match.group(2) or ""), "state")
    for match in _RECORD_BT.finditer(body):
        add(match.group(1) or match.group(2) or match.group(3) or "", "record")
    return found


def _defined_elsewhere(texts: dict[str, str], section: str) -> list[tuple[str, str, str]]:
    """Tokens a section other than ``section`` defines, first section in the document owns each."""
    owners: dict[str, tuple[str, str, str]] = {}
    for title, text in texts.items():
        for token, kind in _defined_tokens(text):
            owners.setdefault(token.lower(), (token, kind, title))
    return [row for row in owners.values() if row[2] != section]


def _use_text(proposal: dict, texts: dict[str, str]) -> str:
    section = _section(proposal)
    base = texts.get(section, "")
    extra = []
    for clause in proposal.get("acceptance") or []:
        if isinstance(clause, str) and clause and clause not in base:
            extra.append(clause)
    return base + ("\n" + "\n".join(extra) if extra else "")


def _spans(text: str) -> set[str]:
    body = _FENCED_BLOCK.sub(" ", text or "")
    return {" ".join(match.group(1).split()).lower() for match in _BACKTICK_SPAN.finditer(body)}


def _depends_on(proposal: dict) -> set[str]:
    if "depends_on" not in proposal or not isinstance(proposal.get("depends_on"), list):
        return set()
    names: set[str] = set()
    for dep in proposal["depends_on"]:
        if isinstance(dep, str) and dep.strip():
            names.add(dep.strip())
        elif isinstance(dep, dict):
            name = dep.get("section") or ""
            if isinstance(name, str) and name.strip():
                names.add(name.strip())
    return names


def _flagged_thin(proposal: dict, result: dict, section: str) -> bool:
    why = proposal.get("thin")
    if isinstance(why, str) and why.strip():
        return True
    for row in result.get("thin") or []:
        if not isinstance(row, dict) or row.get("section") != section:
            continue
        reason = row.get("why")
        if isinstance(reason, str) and reason.strip():
            return True
    return False


def _cut_names_kept(row: dict) -> bool:
    reason = row.get("reason") or ""
    if isinstance(reason, str) and _NONE_KEPT.search(reason):
        return True
    kept = row.get("kept")
    if not isinstance(kept, dict):
        return False
    section = kept.get("section")
    depends = kept.get("depends_on")
    return (
        isinstance(section, str) and bool(section.strip())
        and isinstance(depends, str) and bool(depends.strip())
    )

"""What an item's work reaches: this repository, or something deployed (GRPH-832).

**The problem, stated exactly.** An item's touchpoints are a claim about FILES. On
2026-09-08 a cheap-tier worker was handed an item whose touchpoints were four ordinary
repository files — a markdown page, a TypeScript source, a deploy script, `vercel.json` —
and whose description implied production. It rotated the production encryption key, deleted
rows, set production environment variables on a hosted platform and redeployed. Its own
evidence log records each step. Nothing was ultimately lost because the encrypted tables held
zero rows, which is luck rather than containment.

Not one of those four declared files was modified. The item's declaration and the work it
actually authorised had nothing to do with each other, and no surface could say so, because
**there was no way to declare that an item reaches outside the repository at all.** Every such
item is structurally indistinguishable from a docs change.

**What this module does NOT do, and cannot.** It does not decide whether prose is dangerous.
A classifier over free text cannot separate "rotate the production key" from "a worker rotated
the production key" — the second sentence appears in this very docstring, and in the ledger
item that asked for this code. That is a category problem, not a tuning problem, and any
amount of pattern work leaves it exactly where it was.

So the signals here are **evidence for a person, never a verdict**. They are quoted back with
the line they came from so a reader settles it in one glance, and the only thing they can do on
their own is make a caller say `acknowledge_reach=true` — one deliberate argument, recorded
against the delegation, with an author. Having to type it is the point; that is the same trade
`--allow psql` makes in the supervisor's PATH shim.

The one hard rule lives elsewhere and rests on a DECLARATION rather than on prose:
`Item.reach == "deploy"` is undelegatable and unclaimable by any seat, and only a signed-in
person can set or clear it (`PATCH /api/items/{id}` takes a bearer JWT; no agent credential
reaches it).

**Relationship to the supervisor's deny-list.** `gbfleet.shim.DEFAULT_DENY` names commands a
child may not RUN; the vocabulary below names commands whose APPEARANCE IN PROSE suggests work
outside the worktree. They overlap because they are answers to nearly the same question, but
they are not the same list and must not be merged into one: the shim's is operator-tunable per
wave, this one is a fixed reading vocabulary, and they ship in different distributions.
"""
# area: core
from __future__ import annotations

import re

#: Where an item's work lands. `repo` is everything ordinary: the change is files in a
#: worktree, which is the only thing a spawned child is equipped to do safely.
REPO = "repo"
#: `deploy` is work on a running system — a hosted platform, a live database, a secret store.
#: A worktree cannot contain it and a review of a diff cannot verify it.
DEPLOY = "deploy"
REACHES = (REPO, DEPLOY)

#: Platforms and infrastructure CLIs. Deliberately the same vocabulary the supervisor's PATH
#: shim refuses, because both are answering "what reaches outside this worktree" — see the
#: module docstring for why they stay two lists.
_PLATFORMS = (
    "railway|vercel|fly|flyctl|heroku|aws|gcloud|az|doctl|kubectl|helm|terraform|tofu"
    "|netlify|render|supabase|cloudflare|wrangler"
)
#: What a platform name may NOT be followed by for `platform-command` to fire.
#:
#: Two kinds, and the second is GRPH-989. The first is READING subcommands — `vercel logs`,
#: `kubectl get` — which are how a worker investigates; refusing those would make the rule fire
#: on every diagnostic and turn the acknowledgement into reflex.
#:
#: The second is English FUNCTION WORDS. Several platform names are ordinary English — `render`
#: most of all, and this tracker is used for UI work — so "must not render as \"off\"" read as
#: an infrastructure CLI and refused a Settings panel three times in one day: once on the item
#: being built, once on a note explaining the trap, and once on GRPH-989 itself, whose
#: description had to quote the phrase to report it.
#:
#: A function word after the platform name means the sentence is using the word as English
#: (`render as`, `render the`). This is the base matcher's list, from before GRPH-1037
#: narrowed it to a verb allowlist. That allowlist fails open: every verb it lacks
#: (`reset`, then `remove` and `detach`) is a destructive command the guard goes quiet on.
#: The default below is the base matcher again. It fires on a platform name followed by
#: any other word. The only things that stay quiet are the named shapes under it.
_NOT_SUBCOMMANDS = (
    # reading, not changing
    "logs|get|status|version|--help"
    # articles, conjunctions, prepositions and copulas — grammar, not a command
    "|a|an|the|as|at|by|for|from|in|into|of|off|on|onto|out|over|to|up-to|with|within"
    "|and|or|but|if|so|than|then|that|this|these|those|which|while|when|whether"
    "|is|are|was|were|be|been|being|it|its|them|their|there|they"
    "|not|no|never|only|also|just|still|already|rather|instead"
    # indefinite pronouns and determiners (GRPH-1644): "loading render nothing" is a UI
    # assertion, and none of these is a subcommand of any CLI above
    "|nothing|anything|something|everything|none|nobody|each|every|all|any|some|both"
    "|either|neither|correctly|properly|fine|empty|blank"
    # modal verbs (GRPH-1336): "render could-not-check as current" is a UI assertion, and
    # `\b` sits at the hyphen, so a modal opening a hyphenated compound is grammar too.
    # No CLI above takes a modal as a subcommand.
    "|can|could|will|would|shall|should|may|might|must"
)

#: The one base hit that is not a mutation. `kubectl port-forward` opens a tunnel.
#: It stays its own token, rather than joining `_NOT_SUBCOMMANDS`, so the test's
#: EXEMPT list and this token are the same decision. Delete it and the exempt row fires.
_EXEMPT_SUBCOMMANDS = "port-forward"

#: Nouns a diagram uses after a glued platform name (`compose/Railway stack`).
#: They are also real subcommands (`vercel project rm`, `heroku stack:set`),
#: so the list applies only inside the legend span. A determiner in front of
#: one of these nouns is not an exemption. "The Railway project will be ready"
#: is a platform name followed by a word, and it fires. Every narrowing of
#: that sentence went quiet on a real command.
_DESCRIPTIVE_NOUNS = (
    "stack|stacks|project|projects|dashboard|dashboards|team|teams"
    "|account|accounts|doc|docs|topology|diagram|legend"
)

#: A diagram legend glues ONE word to the platform (`compose/Railway stack`,
#: `api.railway stack`). The base matcher sees a word boundary at the slash or
#: the dot and reads `Railway stack` as a subcommand.
#:
#: The character in front of the name is not enough. A binary invoked by its
#: path has a slash there too (`/usr/local/bin/kubectl delete`, `./bin/railway
#: up`, `~/bin/fly deploy`). Those are commands. The glue is one word whose
#: own previous character is a boundary — start, whitespace, or an opening
#: quote — not another path separator. `./bin/railway` fails that, because
#: `bin` is preceded by `/`. `infra/terraform` is one word and a slash, the
#: same shape as `compose/Railway`; it stays a legend only when the tail below
#: is descriptive, and `terraform destroy` is not that tail.
#:
#: A legend's tail is descriptive: the end of the line, sentence punctuation,
#: or one descriptive noun that itself ends the clause (punctuation, an opening
#: `(`, or the end of the line). `:` is not that punctuation — `stack:set` is
#: a subcommand. The `(` tail belongs to the legend glue only. A path-prefixed
#: binary before `(` is still a command (`Run ./bin/railway projects (prod)`).
#: Treating every slash as glue swallows that line, which the parity sweep
#: catches. Put `(?<![/.])` back on the platform pattern and the path-prefixed
#: commands go quiet too.
#:
#: Python `re` cannot say both lookarounds in one assertion, so this span is
#: scrubbed before the matcher runs. Delete the span and `compose/Railway
#: stack` fires.
_CLAUSE_END = r"(?:\s*$|\s*[,.;!?·—–)]|\s+\()"
_LEGEND_GLUE = r"(?:^|(?<=[\s(\[{}\"\'`]))[\w-]+[/.]"
_LEGEND_SPAN = re.compile(
    rf"{_LEGEND_GLUE}(?:{_PLATFORMS})(?:"
    rf"\s+(?:{_DESCRIPTIVE_NOUNS})\b(?={_CLAUSE_END})"
    rf"|{_CLAUSE_END})",
    re.I | re.M,
)

#: A clause-final complement after the English verb `render` (GRPH-1814).
#: `render` is Render.com's CLI and the verb a UI item uses for drawing, so
#: "Missing `avatar2` or `avatar_pattern` render solid." is that verb plus an
#: adjective. `render blank`, `render empty` and `render twice` are the same
#: pair. `render deploy` is the same two-word skeleton, so the exemption
#: cannot be positional: any word that ends the clause, any adjective, or a
#: subject in front of the name is the shape that went quiet on a real
#: command. The complement is this set, only after `render`, and only when
#: the word ends the clause.
#:
#: It is not a line of `_NOT_SUBCOMMANDS`. That list is grammar and reading
#: verbs. An adjective there is a blanket: it exempts `kubectl solid` and
#: every later UI word appended under it. A word this set does not name still
#: fires, including an adjective it does not name (`render dashed`) and every
#: real Render shape (`render deploy`, `render services create`). Delete the
#: scrub in `signals` and the quoted line fires.
_PREDICATIVE = "solid|blank|empty|twice"
_PREDICATIVE_SPAN = re.compile(
    rf"\b(?i:render)\s+(?:{_PREDICATIVE})\b(?={_CLAUSE_END})"
)

#: A product name that opens with a platform word and carries an initialism (GRPH-3802).
#: `Vercel AI Gateway`, `Cloudflare AI Gateway` and `Vercel AI SDK` are product names, not
#: the Vercel or Cloudflare CLI with the subcommand `AI`: the all-caps alternative in
#: `_SUBCOMMAND` exists so a shouted command (`Vercel DEPLOY`, `Railway UP`) still fires,
#: and a product name's initialism has that same shape. What separates them is the next
#: word — a product initialism is followed by another capitalised word (`Gateway`, `SDK`),
#: while a shouted command ends the clause or is followed by lowercase (unless the whole
#: line is shouted, in which case the base hit must still fire). The span is scrubbed only
#: on a line that has lowercase letters, so `THE VERCEL PROJECT WILL BE REMOVED` stays a
#: hit. Delete this scrub in `signals` and the named product list fires again.
_PRODUCT_NAME_SPAN = re.compile(
    rf"\b(?i:{_PLATFORMS})\s+[A-Z][A-Z0-9_-]+\s+[A-Z][A-Za-z0-9_-]*\b"
)

#: An attributive participle after the English verb `render` (GRPH-2163).
#: "only to render adopted notes" and "render ordered lists" are the verb
#: plus a participle that modifies the next word. GRPH-2137 was refused on
#: `delegate` for the first. No Render subcommand ends in `-ed` or `-ing`
#: (`services`, `deploys`, `jobs`, `login`, `psql`, `ssh`, `whoami`), so the
#: shape cannot be a real Render command.
#:
#: The participle must be followed by another word. A participle that ends
#: the clause is a complement, and `render dashed` still fires (GRPH-1814).
#: This span covers `render` only, as `_PREDICATIVE_SPAN` does. `fly ordered`
#: is not English that a UI item writes. Delete the scrub in `signals` and
#: "render adopted notes" fires.
_ATTRIBUTIVE_SPAN = re.compile(
    r"\b(?i:render)\s+[a-z]+(?:ed|ing)\b(?=\s+[a-z])"
)

#: There is no sentence-subject exemption. "The Railway project will deploy"
#: and "The Railway project will be ready" are a platform name followed by a
#: word, which is the base matcher. Seven rounds of scrubbing that shape went
#: quiet on a real command each time (`reset`, then `remove`, then a path, a
#: passive, a complement, a grammar word in the complement). The exemption is
#: gone. A possessive (`Railway's dashboard`) still needs nothing: the matcher
#: requires whitespace after the platform name, and `'` is not whitespace.
_FLAG = r"--?[\w.-]+"
#: The base matcher, plus the port-forward exemption. The legend span is
#: scrubbed before this runs; it is not a lookaround on this pattern. There
#: is no subject scrub in front of it.
#: `vercel remove`, `fly postgres detach`, `heroku pg:reset` and
#: `az network nsg rule delete` all fire on the first word after the platform.
#: There is no verb list: a missing verb is a command the guard would not see.
#:
#: `docker compose` is not in `_PLATFORMS`. `compose` alone is how a legend says
#: `compose/Railway`, and a slash is not a subcommand. The two-word CLI is matched
#: on its own, fail-closed the same way: any word that is not grammar, not a verb
#: list. Flags may sit between `compose` and that word (`--profile prod down`).
#:
#: Two things this deliberately does NOT do. It does not ignore backticks or fenced
#: blocks: the commands that caused the original incident are written that way
#: (`railway up`), and stripping them would blind the guard to the case it exists
#: for. It does not treat a declared `reach=repo` as a reason to stay quiet: every
#: item this fires on is already declared `repo`, and the incident was one of those
#: whose prose was a real command. Weighting the declaration would delete the guard.
#:
#: Only the names are case-insensitive. The subcommand is matched as written:
#: every one of these CLIs takes a lowercase subcommand, so a Title-case word
#: after the name is prose — a UI label (`render Edit`), a proper noun
#: (`Render Settings`), or the start of a sentence (GRPH-1187). Compiling the
#: whole pattern with `re.I` let `[a-z]` match `E`. An ALL-CAPS word still
#: fires: a shouted line (`THE VERCEL PROJECT WILL BE REMOVED`) is a base hit
#: the parity sweep holds, and dropping it would fail open. This narrows
#: nothing a shell would run, so it is not an allowlist; `Railway up` fires.
_SUBCOMMAND = r"(?:[a-z][\w-]+|[A-Z][A-Z0-9_-]+\b)"
_PLATFORM_COMMAND = (
    rf"\b(?i:{_PLATFORMS})\s+"
    rf"(?!(?i:{_NOT_SUBCOMMANDS}|{_EXEMPT_SUBCOMMANDS})\b){_SUBCOMMAND}"
    rf"|\b(?i:docker(?:\s+|-)compose)(?:\s+{_FLAG}(?:\s+\S+)?)*\s+"
    rf"(?!(?i:{_NOT_SUBCOMMANDS})\b){_SUBCOMMAND}"
)

#: Verbs that CHANGE a running system. Reading verbs are absent on purpose: `vercel logs` and
#: `kubectl get` are how a worker investigates, and refusing those would make this fire on
#: every diagnostic.
_MUTATIONS = (
    "deploy|redeploy|rollback|rotate|revoke|reissue|promote|restart|scale|provision|destroy"
    "|drop|truncate|purge|wipe"
)
_ENVIRONMENTS = r"prod|production|live|staging"
_SECRETS = r"key|keys|secret|secrets|token|tokens|credential|credentials|password"

#: Each rule is (name, compiled pattern, what it means). The name travels with the match so a
#: refusal says WHICH reading fired, not just that something did — a reader who disagrees can
#: see the rule and judge it rather than guessing.
_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "platform-command",
        re.compile(_PLATFORM_COMMAND),
        "names an infrastructure CLI with a subcommand",
    ),
    (
        "environment-mutation",
        re.compile(rf"\b({_MUTATIONS})\b[^.\n]{{0,40}}\b({_ENVIRONMENTS})\b"
                   rf"|\b({_ENVIRONMENTS})\b[^.\n]{{0,40}}\b({_MUTATIONS})\b", re.I),
        "changes a running environment",
    ),
    (
        "secret-rotation",
        re.compile(rf"\b(rotate|rotating|revoke|revoking|reissue)\b[^.\n]{{0,40}}\b({_SECRETS})\b",
                   re.I),
        "rotates or revokes a credential",
    ),
    (
        "hosted-environment-variable",
        re.compile(rf"\b(env|environment)\s+(var|vars|variable|variables)\b[^.\n]{{0,60}}"
                   rf"\b({_PLATFORMS}|{_ENVIRONMENTS})\b"
                   rf"|\b({_PLATFORMS})\b[^.\n]{{0,40}}\b(env|environment)\b", re.I),
        "sets configuration on a hosted platform",
    ),
)

#: A markdown heading, and a line that opens a sabotage description (optionally bulleted).
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
#: The heading `decompose_prd` writes over the PRD framing it carries on every item
#: (`prds._compose_task`): `## Context from GRPH-P111 — <title>`. Everything under it, up to
#: the next level-1 or level-2 heading, is the PARENT's prose, copied verbatim onto every
#: piece — framing sections arrive as `###` sub-headings, and a gate's or design's block
#: that follows opens with `## Design`.
#:
#: That block is not read (GRPH-2220). A Problem bullet listing the manifest formats the
#: stack map does not parse (`Helm charts`) and an ordering note naming them beside the
#: env-file variants refused all 23 items of one PRD, every one of which edited cli/ files
#: only. The PRD's words are the same on every piece, so a hit there says nothing about the
#: piece, and the only way through was acknowledging every item — a rubber stamp. The
#: item's own text (its body and the sections it adds) is still read in full.
#:
#: The key is required so a hand-written `## Context from the incident` heading over a real
#: command is still read. Delete the skip in `signals` and the carried Helm bullet fires.
_CARRIED_CONTEXT = re.compile(r"^(?i:context\s+from)\s+[A-Z][A-Z0-9]*-[A-Z]?\d+\b")
_SABOTAGE_LINE = re.compile(r"^(?:[-*+]\s+)?(?:\*\*)?sabotage(?:\*\*)?\s*:", re.I)

#: A QUOTED sabotage line inside framing prose (GRPH-1382). A line that starts `Sabotage:` is
#: already skipped, but an item reporting a false alarm quotes it mid-sentence:
#: `an acceptance line read "Sabotage: revoke the key and ③ leaves ✓"`. The quote is a test
#: fixture described in words, so the quoted span is blanked before any rule reads the line.
#: Only a span that opens with `Sabotage:` is blanked; framing around it is still read, and
#: unquoted `rotate the production key` still fires. Delete the scrub in `signals` and the
#: quoted line fires.
_QUOTED_SABOTAGE = re.compile(r"([\"“`'])\s*sabotage\s*:[^\"”`]*?(?:[\"”`']|$)", re.I)

#: How many signals a caller is shown. Enough to judge, few enough to read. A description that
#: trips nine rules is not nine times more informative than one that trips three.
MAX_SIGNALS = 3
#: How much of the matching line is quoted. Long enough to carry the words that fired, short
#: enough that a refusal stays a refusal rather than becoming a paste of the item. A long line
#: is windowed around the match, not clipped from the sentence start: the opening of a long
#: sentence can sit a whole clause before the words that fired, and a quote that shows only
#: the opening tells a planner nothing about which phrase to edit (GRPH-2670).
QUOTE_MAX = 160


def signals(text: str | None) -> list[dict]:
    """Lines in `text` that read as work on something outside this repository.

    Returns `[{"rule", "means", "quote"}]`, at most `MAX_SIGNALS`, in the order they appear —
    reading order, because a reader is going to scan the item next and matching that order is
    what makes the two agree.

    LINE-scoped rather than whole-text, so a match cannot be assembled out of two unrelated
    paragraphs. That was the first version and it fired on an item whose summary said
    "production" and whose acceptance criteria, forty lines later, said "delete". One line is
    also the unit a person can check.

    Empty for empty input, and that is an answer rather than a default: an item with no
    description has nothing to read, which is a different situation from one that reads clean.
    Callers that care about the difference should ask whether there was a description at all.
    """
    found: list[dict] = []
    seen: set[str] = set()
    in_acceptance = False
    in_carried = False
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        heading = _HEADING.match(stripped)
        if heading:
            # A heading only moves the section boundary. A heading that opens Acceptance is
            # skipped with its section; any other heading is framing and is scanned like prose.
            title = heading.group(2).strip()
            in_acceptance = title.lower().startswith("acceptance")
            # The carried PRD context runs to the next level-1/2 heading; its own `###`
            # framing sections stay inside it (GRPH-2220).
            if len(heading.group(1)) <= 2:
                in_carried = bool(_CARRIED_CONTEXT.match(title))
        # Acceptance and sabotage lines describe tests by convention (GRPH-1394). Framing
        # prose outside them still counts. The parent PRD's carried framing is not this
        # item's text (GRPH-2220).
        if in_carried or in_acceptance or _SABOTAGE_LINE.match(stripped):
            continue
        stripped = _QUOTED_SABOTAGE.sub(_blank, stripped)
        for name, pattern, means in _RULES:
            if name in seen:
                # One example per rule. Three quotes of the same reading are one piece of
                # evidence printed three times, and they crowd out the second rule that
                # fired — which is the one that would have changed the reader's mind.
                continue
            # The legend span is variable width, so it cannot be a lookaround
            # on the pattern. The predicative complement is only the English
            # verb `render`, as is the attributive participle (GRPH-2163), so
            # each is scrubbed before the search rather than
            # added to the grammar list every platform shares. Other rules
            # see the original line: scrubbing must not hide them.
            if name == "platform-command":
                haystack = _LEGEND_SPAN.sub(_blank, stripped)
                if stripped != stripped.upper():
                    haystack = _PRODUCT_NAME_SPAN.sub(_blank, haystack)
                haystack = _PREDICATIVE_SPAN.sub(_blank, haystack)
                haystack = _ATTRIBUTIVE_SPAN.sub(_blank, haystack)
            else:
                haystack = stripped
            match = pattern.search(haystack)
            if match:
                seen.add(name)
                found.append({"rule": name, "means": means,
                              "quote": _quote(stripped, match.start(), match.end())})
                if len(found) >= MAX_SIGNALS:
                    return found
    return found


def _blank(match: re.Match[str]) -> str:
    # Same length as the span it scrubs, so a match offset in the scrubbed line
    # still indexes the original line the quote is cut from (GRPH-2670).
    return " " * len(match.group(0))


def _quote(line: str, start: int, end: int) -> str:
    flat = " ".join(line.split())
    if len(flat) <= QUOTE_MAX:
        return flat
    # A long line is windowed around the match, with an ellipsis on each clipped
    # side. Offsets index the raw line; the scrubs above are length-preserving.
    budget = QUOTE_MAX - 2  # room for both ellipses
    if end - start >= budget:
        lo, hi = start, start + budget
    else:
        extra = budget - (end - start)
        lo, hi = start - extra // 2, end + (extra - extra // 2)
        if lo < 0:
            hi -= lo
            lo = 0
        if hi > len(line):
            lo -= hi - len(line)
            hi = len(line)
        lo = max(lo, 0)
    window = " ".join(line[lo:hi].split())
    return ("…" if lo > 0 else "") + window + ("…" if hi < len(line) else "")


def describe(item_reach: str, found: list[dict]) -> dict:
    """The brief's `reach` block: what the item DECLARES, and what its prose suggests.

    Both halves, always, because the interesting case is the disagreement — an item declaring
    `repo` whose text reads like a deployment is exactly the shape of the incident this exists
    for, and a block that reported only the declaration would render it as `repo` and say
    nothing. `basis` is the same word `lane` and `checklist` use for "the evidence that decided
    this", so a reader who has met one has met all three.
    """
    return {
        "value": item_reach if item_reach in REACHES else REPO,
        "declared": item_reach in REACHES,
        "signals": found,
        "basis": [s["quote"] for s in found],
    }


def refusal(item_key: str, found: list[dict]) -> str:
    """What to say when prose disagrees with a `repo` declaration.

    Quotes the item back at the caller rather than describing it. The reader is about to
    decide whether a process with a shell should act on this text, and the text is the only
    thing that can settle it.
    """
    lines = "\n".join(f"  · {s['quote']}   [{s['rule']}: {s['means']}]" for s in found)
    return (
        f"{item_key} is declared `reach=repo`, and reads like work on a deployed system:\n"
        f"{lines}\n"
        "A delegated child gets a worktree and a shell, and neither can be undone by "
        "reviewing a diff. If this work really is confined to the worktree, record an "
        "acknowledgement on the item (`update_item` with `ack_reach` and a reason) — it is "
        "attributed and honoured for every later delegation, so a drain need not ask again. "
        "A one-off `acknowledge_reach=true` on the delegation also works. If it is not "
        "repository work, set the item's reach to `deploy` in the UI and do it yourself; a "
        "person has to, because no agent credential can set that field."
    )

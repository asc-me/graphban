"""A split section's clauses go to the piece they are about, and its bodies stay whole.

GRPH-2121, found decomposing GRPH-P110 (dry run, 2026-12-02). Its "Failure modes"
section split into "Env file present but the database volume gone" and a remainder, and
that piece was given "Docker missing: exits non-zero before any download" and "A second
run changes no secret and keeps data" — neither is about a lost database volume. Its
"Install command" pieces lost the bold lead they were cut on, leaving bodies such as
"(owner, 2026-12-02): stop and explain.", and the numbered steps between pieces.
"""
import re

from app.services import prds as prd_svc

# GRPH-P110 v1.0 (body_hash c00e78b77fbf7d3d), verbatim.
_P110_BODY = """\
## Problem

Installing Graphban on your own computer today takes several separate tools and steps. You get the repo or the release tarball, run `start.sh` (Docker Compose), install `gban`, then run `gban setup`, `gban harness install` and `gban harness serve`. Each step has its own failure, and the order matters.

The 2026-12-02 owner walk of the New project wizard showed the cost. The wizard's Model step offered no local harness, because nothing had installed the bridge or reported it to the server (GRPH-2120). A user who installed Graphban, and has Claude Code on the same laptop, saw a product that looked as if it had no local harness feature.

## Goals

- A person installs `gban` (brew tap or `uv tool install`) and runs **one** command that leaves a running local Graphban server, signed-in tooling, and the local harness bridge installed, served and reported. The wizard's Model step then offers the harness with no further command.
- The installed server is the same shape the release packer and the box updater already use, so Settings → This box → Updates keeps working on it.
- The install never runs on default secrets.
- Running the command again is safe. It repairs or reports; it never duplicates or wipes data.
- `gban` can show the status of, stop, and uninstall what it installed.

## Non-goals

- Installing Docker. Docker is a prerequisite: `gban` detects it and stops with a clear message and a link when it is missing or not running.
- Remote installs. The command installs only on the computer it runs on. ubuntu-srv-style remote boxes stay as they are today.
- Changing P106 decision D1: a harness is offered only on the server's own host. This PRD makes that host the same computer by construction; it does not let a remote server use a laptop's harness.
- Hosted / cloud deployments.

## Install command

The command is `gban server install` (owner, 2026-12-02), with `gban server status / start / stop / uninstall` alongside it. It:
1. Checks for Docker and Compose, and that the chosen web and API ports are free. Stops with the reason if not.
2. Downloads the release asset `graphban-<version>.tar.gz` for the latest published product version, or a `--version` given, and verifies its published checksum before unpacking. It never installs from a git clone.
3. Unpacks into a `gban`-owned directory, laid out as the box updater expects.
4. Generates the deployment secrets: JWT secret, `SECRET_ENCRYPTION_KEY`, Postgres password. They are written to that directory's env file with owner-only permissions and are never printed.
   - **The env file is never rewritten once it exists** (owner, 2026-12-02). On a re-run, `gban` only adds a generated secret that is missing, and leaves every other line, including the person's own edits, exactly as it is.
   - `gban` passes the env file to Docker Compose itself (`--env-file`). The person never has to source it.
5. **Binds to this computer only** (owner, 2026-12-02). The web and API ports are published on `127.0.0.1`. `--lan` opts in to listening on all interfaces, and the summary says the server is then reachable from the local network. The harness bridge keeps its own bind rules (loopback plus the Docker gateway, as today).
6. Starts the stack and waits for `/health`.
7. **First account: opens the sign-up page** (owner, 2026-12-02). `gban` does not create an account in the terminal. It opens the web URL in the browser, and the person signs up there, which includes the P109 license and product-updates checkboxes. `gban` then waits for the browser pairing approval (the existing `gban` CLI pairing flow), so it holds a credential for that account.
8. Runs the existing `gban setup` against the new server as that account, so this machine's MCP config and keys point at it.
9. Runs the harness setup step below.
10. Prints the web URL and a summary: version, data directory, bind address, and the state of each harness.

A person who runs `gban` over SSH installs on the machine they are SSH'd into. Remote installs are a non-goal; the command never reaches another computer.

## Harness setup step

Part of the install, not a separate command the user must remember (owner, 2026-12-02: "the harness serve command should be rolled into that setup step so that if gban installs it also automatically serves the harness").
- For each supported harness CLI found signed in on this computer (Claude Code, Grok), it mints the bridge token, installs the user-level bridge service (launchd on macOS, systemd user unit on Linux, as `gban harness install` does today), starts it, and confirms `health`.
- It sends this machine's report to the new server immediately, with the bridge token (GRPH-2084), so the server's `/machines/harnesses` offers the harness before the user opens the wizard.
- No harness CLI found: the install still succeeds, and the summary says "No locally installed harness detected" with how to add one later. This is the same wording as the wizard row (GRPH-2120).
- A harness CLI that is installed but not signed in is listed in the summary with the command that fixes it. It is not an install failure.
- The plain `gban setup` path, against any server and not only one `gban` installed, also installs and serves the harness bridge when the server is on this computer, so the two paths do not drift.

## Lifecycle

- `gban server status`: stack containers, health, version, data directory, bridge service state.
- `gban server stop` / `start`.
- `gban server uninstall`: stops and removes the stack and the bridge service. It keeps the data volume unless `--delete-data` is given, and it asks first for that.
- Upgrades go through the existing box updater (Settings → This box → Updates). `gban server install` on an existing install reports the version and does not upgrade or reset it.

## start.sh

`start.sh` stays for people who clone the repo. It is not removed by this PRD.

## Failure modes

- Docker missing or stopped: stop before downloading anything, with the reason.
- Port taken: name the port and what holds it, and accept `--web-port` / `--api-port`.
- Checksum mismatch or download failure: stop, delete the partial download, install nothing.
- The stack does not become healthy within the timeout: leave it in place, print `gban server status` and the compose log command, and exit non-zero. Never report success.
- **Sign-up and pairing wait: 15 minutes** (owner, 2026-12-02). If the person closes the browser, never signs up, or the pairing approval does not arrive within 15 minutes, the server stays installed and running; `gban` exits non-zero with "server is up, this machine is not set up yet; re-run `gban server install` to continue", and a re-run resumes at the sign-up step.
- The harness step fails (bridge will not bind, report refused): the server install still counts as done, and the summary says exactly which harness step failed and the command to retry. The harness choice must not look available when it is not.
- **What counts as an existing install:** the `gban`-owned directory with its env file. On a re-run:
  - Containers stopped or missing: start them (repair).
  - **Env file present but the database volume gone** (owner, 2026-12-02): stop and explain. Exit non-zero, say the data is gone, and point to `gban server uninstall` then `gban server install` for a fresh start. It never silently creates an empty database over a lost one.
  - Otherwise: no new secrets, the env file is not rewritten (only a missing generated secret is added), no data change, no upgrade. It resumes any unfinished step (sign-up, setup, harness) and repairs a missing bridge service or report.

## Acceptance

Build items carry only pre-merge clauses; the real run on a laptop is a separate walk item.
- `gban server install` with Docker, the release download, the browser pairing and the harness probes faked: the stack is started with the generated env file, `/health` is awaited, the sign-up URL is opened, `gban setup` runs with the paired credential, and the bridge service is installed and reported for each signed-in harness (CLI test).
- The compose invocation publishes the web and API ports on `127.0.0.1` by default and on all interfaces only with `--lan` (test).
- The generated env file has owner-only permissions, contains no default secret value, and no secret appears in stdout or stderr (test captures output).
- A re-run with an edited env file leaves the file byte-identical, except for adding a generated secret that was missing (test).
- A checksum mismatch installs nothing (test).
- Docker missing: exits non-zero before any download (test).
- A second run changes no secret and keeps data (test).
- `gban server uninstall` keeps the data volume by default and removes it only with `--delete-data` after confirmation (test).
- With no harness CLI present, the install succeeds and prints "No locally installed harness detected" (test).
- Walk item (not build acceptance): one real `gban server install` on a clean laptop account reaches the New project wizard with the signed-in harness offered.
"""

_INSTALL = "Install command"
_FAILURES = "Failure modes"
_VOLUME_GONE = "Env file present but the database volume gone"
_EXISTING = "What counts as an existing install"


def _dry(client, auth, monkeypatch):
    # No embedder in the test: the semantic touchpoint tier proposes nothing.
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "P110", "body": _P110_BODY},
                      headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    return {p["section"]: p for p in dry["proposals"]}


def _starting(clauses, prefix):
    return [c for c in clauses if c.startswith(prefix)]


def test_p110_failure_modes_clauses_go_to_the_piece_they_are_about(client, auth, monkeypatch):
    """Neither the Docker clause nor the second-run clause is about a lost volume.

    Each clause sits in exactly one piece or the remainder, and a clause on a piece is
    never also listed in `unplaced_clauses`.
    """
    fm = _dry(client, auth, monkeypatch)[_FAILURES]
    subs = {s["heading"]: s for s in fm["sub_items"]}
    assert fm["sub_items"], fm["split_refused"]
    for heading, sub in subs.items():
        if heading == _VOLUME_GONE:
            assert not _starting(sub["clauses"], "Docker missing"), sub["clauses"]
            assert not _starting(sub["clauses"], "A second run"), sub["clauses"]
    # The unheaded bullets state the Docker and checksum behaviour, so those clauses are
    # the remainder's; the re-run bullet sits under "What counts as an existing install".
    rem = next(s for s in fm["sub_items"] if s.get("remainder"))
    assert len(_starting(rem["clauses"], "Docker missing")) == 1
    assert len(_starting(rem["clauses"], "A checksum mismatch")) == 1
    assert len(_starting(subs[_EXISTING]["clauses"], "A second run")) == 1
    offered = [c for s in fm["sub_items"] for c in s["clauses"]]
    assert len(offered) == len(set(offered)), "a clause sits on two pieces"
    assert sorted(offered) == sorted(fm["acceptance"])
    on_pieces = {c for s in fm["sub_items"] if not s.get("remainder") for c in s["clauses"]}
    assert not on_pieces & set(fm["unplaced_clauses"] or []), \
        "a clause is both placed and unplaced"


def test_p110_install_command_pieces_keep_their_lead_and_every_step(client, auth, monkeypatch):
    """Each piece's body has its bold lead verbatim; no numbered step is lost from all."""
    ic = _dry(client, auth, monkeypatch)[_INSTALL]
    assert ic["sub_items"], ic["split_refused"]
    pieces = [s for s in ic["sub_items"] if not s.get("remainder")]
    assert pieces
    for sub in pieces:
        assert f"**{sub['heading']}**" in sub["description"], sub["heading"]
    section_steps = re.findall(r"(?m)^\s*(\d+)\.\s", ic["description"])
    assert section_steps == [str(n) for n in range(1, 11)]
    for n in section_steps:
        step = re.compile(rf"(?m)^\s*{n}\.\s")
        assert any(step.search(s["description"]) for s in ic["sub_items"]), f"step {n} lost"



# GRPH-2317. The GRPH-P118 shape: each `## Acceptance` clause is led by the bold piece it
# tests, and two of those pieces ("Planner mark", "Claude effort") sit in sections whose
# titles share no word with them, while another section is dense in the clause's words.
_P118_SHAPE = """\
## Problem

Work runs on one model tier whatever its size.

## S tier

The S tier is the small tier. A tier cell names the tier, and the tier decides the model.
Every tier has a tier cell; the S tier is the cheapest tier and an item tagged for a tier
is claimed on that tier only.

**Server tier.** The server reads the tier from the item and records the tier it claimed on.

**Fleet tier.** The fleet seats a worker on the tier the item asks for.

## Routing to S

**Planner mark.** The planner marks an item for S with a tag the claim reads.

**Escalation.** A bounced S item is re-seated one tier up, once.

**Override.** A person may pin an item off S with a note.

## Effort on a tier cell

**Cell syntax.** A cell is written `model@effort`; a bare model keeps its default effort.

**Claude effort.** The Claude runner hands the effort through as its own flag.

## Codex adapter for Sol

The codex adapter passes the model and the effort to the codex command. The adapter
passes every cell field it is given, and an adapter that passes no effort uses the
command's default. Sol runs through this adapter.

## Acceptance

- Server tier: the server records the tier an item was claimed on (test).
- Fleet tier: the fleet seats a worker on the tier an item asks for (test).
- Planner mark: an item tagged for the S tier is claimed on the S tier only, and every tier is read from the tier tag (test).
- Escalation: a bounced S item is re-seated one tier up, once (test).
- Override: a pinned item is never routed to S (test).
- Cell syntax: `model@effort` parses, and a bare model keeps its default (test).
- Claude effort: the claude adapter passes the effort to the command it runs (test).
"""


def _dry_body(client, auth, monkeypatch, body):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "P118", "body": body},
                      headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    return {p["section"]: p for p in dry["proposals"]}


def test_p118_clause_led_by_a_piece_goes_to_the_section_holding_the_piece(
        client, auth, monkeypatch):
    """"Planner mark" is a piece of Routing to S and "Claude effort" one of Effort on a
    tier cell, though S tier and the codex adapter share more of their words."""
    by = _dry_body(client, auth, monkeypatch, _P118_SHAPE)
    owners = {lead: [s for s, p in by.items() if _starting(p["acceptance"], lead)]
              for lead in ("Server tier", "Fleet tier", "Planner mark", "Escalation",
                           "Override", "Cell syntax", "Claude effort")}
    assert owners["Planner mark"] == ["Routing to S"], owners
    assert owners["Claude effort"] == ["Effort on a tier cell"], owners
    assert owners["Server tier"] == ["S tier"], owners
    assert owners["Fleet tier"] == ["S tier"], owners
    assert owners["Escalation"] == ["Routing to S"], owners
    assert owners["Cell syntax"] == ["Effort on a tier cell"], owners
    assert len(by["Effort on a tier cell"]["acceptance"]) == 2
    assert not by["Codex adapter for Sol"]["acceptance"]


def test_p118_split_pieces_take_the_clauses_their_headings_lead(client, auth, monkeypatch):
    """Routing to S has three clauses and splits: each piece gets the clause its heading
    leads, and no other section makes a remainder out of one of them."""
    by = _dry_body(client, auth, monkeypatch, _P118_SHAPE)
    routing = by["Routing to S"]
    assert routing["sub_items"], routing["split_refused"]
    subs = {s["heading"]: s for s in routing["sub_items"]}
    for heading in ("Planner mark", "Escalation", "Override"):
        assert _starting(subs[heading]["clauses"], heading) == \
            _starting(routing["acceptance"], heading), (heading, subs[heading]["clauses"])
        assert len(_starting(subs[heading]["clauses"], heading)) == 1
    for section, proposal in by.items():
        for sub in proposal.get("sub_items") or []:
            if sub.get("remainder"):
                assert not _starting(sub["clauses"], "Planner mark"), (section, sub)
                assert not _starting(sub["clauses"], "Claude effort"), (section, sub)


# GRPH-2809. GRPH-P136's sections each end with a `### Acceptance` list of their own; the
# PRD's framing `## Acceptance criteria` routes only a few clauses to each. Decompose
# sized GitLab at 0 clauses and refused to split Origin ("only 0 of 2 pieces has a
# clause of its own"). Shaped like P136 (same structure and counts, trimmed wording).
_GITLAB = "GitLab"
_ORIGIN = "Origin"
_GITLAB_OWN = [
    "Connecting a GitLab project stores its token encrypted and never shows it again.",
    "A merge request opened in GitLab appears on the item it names within a minute.",
    "A pipeline that fails on a merge request marks the item's CI red.",
    "A pipeline that passes on a merge request marks the item's CI green.",
    "Merging the merge request moves the item to done with the merge commit as evidence.",
    "A GitLab webhook signed with the wrong secret is refused and logged.",
    "Disconnecting the project removes the webhook from GitLab.",
    "A self-managed GitLab host is accepted by its base URL.",
]
_ORIGIN_PARAS = [
    "Every item keeps an origin record: the system it was first written in, the address "
    "of that first copy, the person who wrote it there and the moment Graphban captured "
    "it. The origin record is written once, when the item is created, and it is stored "
    "beside the item rather than in its description, so editing the description can "
    "never lose it. An item typed into Graphban itself has the origin Graphban, with the "
    "person who typed it and no external address. The record is small on purpose: it "
    "says where the words came from, not what happened to them afterwards, which is the "
    "history's job. Nothing else in the product writes to it after creation.",
    "Importing from GitHub sets the origin from the issue. The imported item's origin "
    "system is GitHub, its address is the issue's web URL, its author is the GitHub login "
    "that opened the issue, and the capture time is the moment of the import, not the "
    "moment the issue was opened on GitHub. Re-importing the same GitHub issue finds the "
    "item by that recorded issue URL and updates the item; it never files a second item "
    "and it never rewrites the recorded origin of the first one. A GitHub issue "
    "transferred to another repository keeps the item it already has.",
    "Importing from Linear sets the origin from the Linear issue in the same way: system "
    "Linear, the Linear issue URL, the Linear member who created it, and the Linear "
    "identifier such as ENG-42 kept alongside so a person can search by it. A Linear "
    "issue that was itself synced from GitHub keeps Linear as its origin, because "
    "Linear is where the Graphban import read it, and its GitHub link is shown as a "
    "related link instead. Linear workspaces with several teams record the team key "
    "with the identifier.",
    "The item page shows the origin under the title as a small badge naming the system, "
    "with the address as a link that opens the first copy in a new tab. Hovering the "
    "origin badge shows the author and the capture time. An item whose origin is "
    "Graphban shows no badge at all, so the page stays quiet for the common case. The "
    "badge is read-only on the item page; there is no control anywhere that edits an "
    "origin, and the item page's edit form does not list it among the fields.",
    "The REST API returns the origin on every item as an object with system, url, author "
    "and captured_at fields, null for url when there is none. The CSV export writes the "
    "same four values as four columns at the end of each row, so a spreadsheet can sort "
    "and filter by where work came from. The MCP get_item_details reply carries the "
    "origin object too. Filtering the backlog by origin system is supported on the API "
    "with an origin query parameter that accepts one system name.",
    "Moving an item to another project keeps its origin record exactly as it was. "
    "Splitting an item gives each new piece the origin of the item it was split from, "
    "because the words still came from there. Merging two duplicate items keeps the "
    "origin of the one that survives and records the other's origin in the merge note. "
    "Restoring an archived item restores its origin with it.",
]
_ORIGIN_OWN = [
    "A new item typed into Graphban records the origin Graphban, its author and the capture time.",
    "Editing an item's description leaves its origin record unchanged.",
    "Importing a GitHub issue records origin GitHub, the issue URL and the opening login.",
    "Re-importing the same GitHub issue updates the item and files no second item.",
    "Importing a Linear issue records origin Linear, its URL and the ENG-42 style identifier.",
    "A Linear issue synced from GitHub records Linear as origin and shows the GitHub link as related.",
    "The item page shows an origin badge linking to the first copy, with author and capture time on hover.",
    "An item whose origin is Graphban shows no origin badge on the item page.",
    "The REST API returns origin with system, url, author and captured_at fields on every item.",
    "The CSV export writes the four origin columns at the end of each row.",
    "Moving an item to another project keeps its origin record exactly as it was.",
]


def _bullets(clauses):
    return "".join(f"- {c}\n" for c in clauses)


_P136_SHAPE = (
    "# Connectors on the record\n\n"
    "## Problem\n\nWork arrives from other systems and loses where it came from.\n\n"
    f"## {_GITLAB}\n\n"
    "The GitLab connector reads merge requests and pipelines from a GitLab project and "
    "writes what it sees onto the items they name, as the GitHub connector does.\n\n"
    f"### Acceptance\n\n{_bullets(_GITLAB_OWN)}\n"
    f"## {_ORIGIN}\n\n" + "\n\n".join(_ORIGIN_PARAS) + "\n\n"
    f"### Acceptance\n\n{_bullets(_ORIGIN_OWN)}\n"
    "## Acceptance criteria\n\n"
    "- Billing invoices are unaffected by any connector.\n"
)


def test_a_sections_own_acceptance_list_counts_as_its_clauses(client, auth, monkeypatch):
    """GitLab's own eight bullets are its clauses: sized at 8, not 0, and every one is on
    the proposal's `acceptance`."""
    by = _dry_body(client, auth, monkeypatch, _P136_SHAPE)
    gitlab = by[_GITLAB]
    size = {s["signal"]: s["value"] for s in gitlab["size"]}
    assert size["acceptance_clauses"] == 8
    assert gitlab["acceptance"] == _GITLAB_OWN


def test_an_oversized_section_whose_only_acceptance_is_its_own_list_splits(
        client, auth, monkeypatch):
    """Origin (11 own bullets, over the body limit) is offered pieces, not refused; each
    bullet is on exactly one piece or listed unplaced, and no piece carries the list whole."""
    by = _dry_body(client, auth, monkeypatch, _P136_SHAPE)
    origin = by[_ORIGIN]
    size = {s["signal"]: s["value"] for s in origin["size"]}
    assert size["acceptance_clauses"] == 11
    assert size["body_chars"] > 3000
    assert origin["split_refused"] == ""
    assert origin["oversized"] is True
    pieces = origin["sub_items"]
    assert len(pieces) >= 2
    unplaced = origin["unplaced_clauses"] or []
    for clause in _ORIGIN_OWN:
        holders = [s["heading"] for s in pieces if clause in s["acceptance"]]
        assert len(holders) + unplaced.count(clause) == 1, (clause, holders)
    for piece in pieces:
        # The section's list is not copied into every piece's text.
        assert len([c for c in _ORIGIN_OWN if c in piece["description"]]) < len(_ORIGIN_OWN)


def test_a_routed_clause_the_own_list_restates_is_carried_and_counted_once(
        client, auth, monkeypatch):
    routed = _GITLAB_OWN[2]
    body = _P136_SHAPE.replace(
        "- Billing invoices are unaffected by any connector.\n",
        f"- Billing invoices are unaffected by any connector.\n- {_GITLAB}: {routed}\n")
    gitlab = _dry_body(client, auth, monkeypatch, body)[_GITLAB]
    size = {s["signal"]: s["value"] for s in gitlab["size"]}
    assert size["acceptance_clauses"] == 8
    assert len(gitlab["acceptance"]) == 8
    assert any(routed in c for c in gitlab["acceptance"])
    assert gitlab["description"].count(routed) >= 1


def test_a_section_with_no_list_and_no_routed_clause_is_still_no_acceptance(
        client, auth, monkeypatch):
    body = _P136_SHAPE.replace(
        "## Acceptance criteria",
        "## Webhooks\n\nWebhooks are received on one endpoint per connector.\n\n"
        "## Acceptance criteria")
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "P136", "body": body},
                      headers=auth).json()
    dry = client.post(f"/api/prds/{prd['id']}/decompose", headers=auth).json()
    assert "Webhooks" in dry["no_acceptance"]
    assert _GITLAB not in dry["no_acceptance"] and _ORIGIN not in dry["no_acceptance"]


def test_own_acceptance_split_keeps_bold_bullets_and_ends_at_the_next_heading():
    body = ("Lead text.\n\n### Acceptance\n\n- **Sabotage:** break it and a test fails.\n"
            "- second clause\n\n```\n### Acceptance\n- not a clause\n```\n\n"
            "### Notes\n\nmore prose\n")
    clauses, rest = prd_svc.own_acceptance_split(body)
    assert clauses == ["**Sabotage:** break it and a test fails.", "second clause"]
    assert "### Notes" in rest and "second clause" not in rest
    assert prd_svc.own_acceptance_split("no list here") == ([], "no list here")

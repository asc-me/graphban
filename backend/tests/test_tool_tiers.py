"""Tiered tool exposure (GRPH-571).

Three things have to hold, and only one of them is the saving.

1. **A tool absent from the manifest still dispatches.** This is the guard the item names,
   and it is the reason to be careful rather than pleased: a manifest optimisation that
   quietly became an authorisation change would be a much worse defect than the token cost it
   set out to fix. Tested by calling a tool that is NOT in the manifest and checking the work
   actually happened, not merely that no error came back.

2. **An agent can find out what it is missing.** GRPH-580 was a scope that existed, worked,
   and could not be created, so the gate depending on it ran permanently on its weak path
   while looking correct. A `prd` tier nobody is told about is the same defect wearing
   different clothes.

3. The manifest is smaller, per tier, pinned.

The completeness guard is the one that keeps this true in a year: every tool must be
classified core or tiered, so tool 56 forces the question instead of landing in core by being
unlisted. `fleet.OPEN_TOOLS` exists because `TOOL_ROLES` had no such guard and "forty tools
reached that default without anyone arguing for it".
"""
import json

import pytest

from app.config import settings
from app.mcp_server import TOOLS, _READ_ONLY
from app.services import fleet as fleet_svc
from app.services import tool_tiers as tt

ALL_TIERS = list(tt.TIERS)


def _mint(client, auth, scopes=("read", "write"), tiers=None):
    body = {"name": "tiers", "scopes": list(scopes)}
    if tiers is not None:
        body["tool_tiers"] = list(tiers)
    return client.post("/api/api-keys", json=body, headers=auth).json()


def _rpc(client, key, method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/api/mcp", json=body, headers={"X-API-Key": key}).json()


def _list(client, key):
    return [t["name"] for t in _rpc(client, key, "tools/list")["result"]["tools"]]


def _call(client, key, tool, arguments):
    return _rpc(client, key, "tools/call", {"name": tool, "arguments": arguments})["result"]


def _tokens(names):
    return len(json.dumps([t for t in TOOLS if t["name"] in names])) // 4


# ---- the completeness guard ------------------------------------------------------------

def test_every_tool_is_classified_exactly_once():
    """A tool in neither map lands in core by accident; a tool in both is ambiguous.

    Directional on purpose: the failure mode this defends is core growing back to the full
    manifest one unclassified tool at a time, which is invisible — everything works, the
    number just creeps.
    """
    names = {t["name"] for t in TOOLS}
    classified = set(tt.TOOL_TIERS) | set(tt.CORE_TOOLS)

    assert not (names - classified), (
        f"unclassified: {sorted(names - classified)} — put each in CORE_TOOLS with a reason, "
        "or in TOOL_TIERS"
    )
    assert not (classified - names), f"classified but not a tool: {sorted(classified - names)}"
    both = set(tt.TOOL_TIERS) & set(tt.CORE_TOOLS)
    assert not both, f"in both maps: {sorted(both)}"


def test_every_tier_named_in_the_map_exists():
    assert set(tt.TOOL_TIERS.values()) <= set(tt.TIERS)
    assert set(tt.TIER_PURPOSE) == set(tt.TIERS), "a tier with no stated purpose cannot be advertised"


def test_every_core_tool_states_why():
    """The reasons are the point of the map. A blank one is an unargued default with a
    comment character in front of it.

    Catches EMPTY and catches a reason that only restates the tool's own name. It cannot
    catch a weak argument, and a longer threshold does not either — the first version of this
    test required 20 characters and flagged nine entries whose reasons are fine
    ("finding the work", "as search_code"), which is a length check pretending to be a
    quality one.
    """
    for name, why in tt.CORE_TOOLS.items():
        assert why.strip(), f"{name} is core with no reason"
        assert why.strip().strip(".").replace("_", " ") != name.replace("_", " "), (
            f"{name}'s reason only restates its name"
        )


# ---- the guard that matters most -------------------------------------------------------

def test_a_tool_absent_from_the_manifest_still_dispatches(client, auth):
    """THE ONE THAT MATTERS. Tiering is a token optimisation and must never become an
    authorisation change.

    Asserts the WORK HAPPENED, not merely that no error came back: a call that no-ops
    silently would satisfy a check for `isError is False` and leave the tool unusable.
    """
    key = _mint(client, auth)["plaintext"]
    assert "create_prd" not in _list(client, key), "premise wrong — create_prd is not tiered"

    res = _call(client, key, "create_prd", {"title": "made by an untiered key"})

    assert not res.get("isError"), f"a tiered-out tool was refused: {res}"
    prd_id = res["structuredContent"]["id"]
    got = client.get(f"/api/prds/{prd_id}", headers=auth).json()
    assert got["title"] == "made by an untiered key", "the call returned ok and did nothing"


def test_the_scope_gate_still_refuses_what_it_always_did(client, auth):
    """The control for the test above. If tiering-does-not-refuse were implemented as
    "nothing refuses", that test would pass on a server with no authorisation at all."""
    key = _mint(client, auth, scopes=["read"])["plaintext"]

    res = _call(client, key, "create_item", {"title": "x"})

    assert res["isError"] is True
    assert "write" in json.dumps(res["structuredContent"])


# ---- the affordance --------------------------------------------------------------------

def test_get_context_names_the_tiers_this_key_lacks(client, auth):
    key = _mint(client, auth)["plaintext"]

    ctx = _call(client, key, "get_context", {})["structuredContent"]

    assert {m["tier"] for m in ctx["missing_tiers"]} == set(tt.TIERS)
    for m in ctx["missing_tiers"]:
        assert m["purpose"], f"{m['tier']} is advertised with no purpose"
        assert m["tools"], f"{m['tier']} is advertised with no tools"


def test_the_hint_says_the_tools_are_absent_rather_than_forbidden(client, auth):
    """The distinction an agent has to be told, because guessing wrong is expensive in both
    directions: an agent that reads 'missing' as 'forbidden' will not call a tool it is
    perfectly entitled to call, and will report itself blocked instead."""
    key = _mint(client, auth)["plaintext"]

    hint = _call(client, key, "get_context", {})["structuredContent"]["widen_hint"]

    assert "not forbidden" in hint.lower()
    assert "still works" in hint.lower()


def test_a_fully_tiered_key_is_told_nothing_is_missing(client, auth):
    """Absent rather than empty: a key holding everything should not pay for a field whose
    only possible value is 'nothing'."""
    key = _mint(client, auth, tiers=ALL_TIERS)["plaintext"]

    ctx = _call(client, key, "get_context", {})["structuredContent"]

    assert "missing_tiers" not in ctx
    assert "widen_hint" not in ctx


def test_the_advertised_tools_are_the_ones_the_tier_actually_grants(client, auth):
    """An advertisement that names the wrong tools is worse than none — the agent asks for a
    tier and does not get what it was promised."""
    plain = _mint(client, auth)["plaintext"]
    advertised = {m["tier"]: set(m["tools"])
                  for m in _call(client, plain, "get_context", {})["structuredContent"]["missing_tiers"]}
    base = set(_list(client, plain))

    for tier in tt.TIERS:
        widened = set(_list(client, _mint(client, auth, tiers=[tier])["plaintext"]))
        assert widened - base == advertised[tier], (
            f"{tier} advertises {sorted(advertised[tier])} and grants {sorted(widened - base)}"
        )


# ---- what each key actually receives ---------------------------------------------------

def test_the_default_manifest_is_core_only(client, auth):
    names = set(_list(client, _mint(client, auth)["plaintext"]))
    assert names == set(tt.CORE_TOOLS)


def test_a_tier_adds_exactly_its_own_tools(client, auth):
    base = set(_list(client, _mint(client, auth)["plaintext"]))
    names = set(_list(client, _mint(client, auth, tiers=["prd"])["plaintext"]))

    assert names - base == {n for n, tier in tt.TOOL_TIERS.items() if tier == "prd"}
    assert not base - names, "granting a tier removed something"


def test_all_tiers_is_the_untiered_manifest(client, auth):
    """The worst case is unchanged, which is what makes this safe to deploy: nobody who asks
    for everything is worse off than before."""
    names = set(_list(client, _mint(client, auth, tiers=ALL_TIERS)["plaintext"]))
    assert names == {t["name"] for t in TOOLS}


def test_the_scope_gate_still_runs_first(client, auth):
    """Tiering composes with scope rather than replacing it — a read-only key with every tier
    still sees no write tools."""
    names = set(_list(client, _mint(client, auth, scopes=["read"], tiers=ALL_TIERS)["plaintext"]))
    assert names <= set(_READ_ONLY)
    assert "create_item" not in names


def test_an_unknown_tier_is_refused_at_mint(client, auth):
    """For the reason an unknown scope is: a key that mints fine and never widens fails much
    later, as a tool the agent cannot see and cannot explain."""
    res = client.post("/api/api-keys",
                      json={"name": "bad", "tool_tiers": ["prds"]}, headers=auth)
    assert res.status_code == 422
    assert "prds" in res.text and "allowed" in res.text


# ---- the operator's undo ----------------------------------------------------------------

def test_the_default_setting_restores_the_old_manifest(client, auth, monkeypatch):
    """An existing key's manifest shrinks the moment 0093 deploys. This is how an operator
    puts it back without a code change while they work out which keys need what."""
    monkeypatch.setattr(settings, "mcp_default_tool_tiers", ",".join(ALL_TIERS))

    names = set(_list(client, _mint(client, auth)["plaintext"]))

    assert names == {t["name"] for t in TOOLS}


def test_the_setting_only_ever_widens(client, auth, monkeypatch):
    """Additive, so an operator setting it cannot take a tier off a key that was minted with
    one — a config value that silently narrowed a credential would be the same class of
    surprise the posture field exists to prevent."""
    monkeypatch.setattr(settings, "mcp_default_tool_tiers", "misc")

    names = set(_list(client, _mint(client, auth, tiers=["prd"])["plaintext"]))

    assert {n for n, t in tt.TOOL_TIERS.items() if t == "prd"} <= names
    assert {n for n, t in tt.TOOL_TIERS.items() if t == "misc"} <= names
    assert not any(tt.TOOL_TIERS.get(n) == "fleet" for n in names)


# ---- fleet credentials get what they need ------------------------------------------------

@pytest.mark.parametrize("role", ["planner"])
def test_a_fleet_credential_is_minted_with_the_tier_it_needs(client, auth, role):
    """A planner without `assign_role` cannot allocate. It would not error — the tool would
    simply not be in the manifest, which reads as it not existing.

    The reviewer was here and was REMOVED, which is the more interesting half. Granting a
    reviewer its tools at fleet-mint works for a Fleet-view credential and silently does not
    for an ENROLLED one, because a seat is taken on a hand-minted key that has no tiers — the
    same agent, two ways in, two different manifests. `review_recommendation` is core instead;
    `test_an_enrolled_worker_is_shipped_the_read_its_review_job_needs` is the guard.
    """
    proj = client.post("/api/projects", json={"name": f"Tier{role}"}, headers=auth).json()["id"]
    key = client.post("/api/fleet/keys",
                      json={"project_id": proj, "role": role, "wave": "w1"},
                      headers=auth).json()

    # Asserted on the MANIFEST rather than on the response field. The field being set and the
    # filter not consulting it look identical from outside, and the field is not the claim —
    # what the credential is shipped is.
    names = set(_list(client, key["plaintext"]))
    granted = {n for n, t in tt.TOOL_TIERS.items() if t == "fleet"}
    # Intersected with the ROLE gate, which runs first and legitimately removes the other
    # roles' tools: a reviewer never sees `assign_role` however its tiers read.
    assert names & granted, f"a {role} was shipped none of the fleet tier: {sorted(granted)}"


#: The verbs `fleet.TOOL_ROLES` reserves to the planner — "PRD authorship is the planner's".
PLANNER_AUTHORSHIP = ("create_prd", "update_prd", "grill_prd", "answer_grill", "decompose_prd")


@pytest.mark.parametrize("role", ["planner", fleet_svc.ALL_IN_ONE])
def test_the_authority_the_role_grants_the_credential_must_show(client, auth, role):
    """The dead reservation GRPH-571 shipped with.

    Authorship is planner-ONLY by role and `prd`-gated by tier, and `fleet.mint` granted
    only `fleet` — so two ceilings that never mention each other composed into "no fleet
    credential may author", and the role gate's careful reservation became dead code the
    day it landed. The absence was invisible from either file alone; only the shipped
    manifest can see it.

    Asserted PER TOOL, not as a non-empty intersection: `names & granted` being truthy is
    exactly how the test above could pass while this capability was missing from every
    planner credential in the product.
    """
    proj = client.post("/api/projects", json={"name": f"Author{role}"}, headers=auth).json()["id"]
    key = client.post("/api/fleet/keys",
                      json={"project_id": proj, "role": role, "wave": "w1"},
                      headers=auth).json()

    names = set(_list(client, key["plaintext"]))
    for needed in PLANNER_AUTHORSHIP:
        assert needed in names, f"a {role} was shipped no {needed}"


def test_an_enrolled_worker_is_shipped_the_read_its_review_job_needs(client, auth):
    """The path that made `review_recommendation` core.

    PRD-19's recommended setup is one hand-minted credential per agent with the role granted
    per session — so anything a reviewer needs that lives in a tier is a tool it will never
    be shipped, however carefully `fleet.mint` grants tiers.
    """
    proj = client.post("/api/projects", json={"name": "TierEnrol"}, headers=auth).json()["id"]
    plaintext = client.post("/api/api-keys",
                            json={"name": "enrol", "project_id": proj},
                            headers=auth).json()["plaintext"]
    seat = client.post("/api/fleet/seats",
                       json={"project_id": proj, "roles": ["worker"], "wave": "w1"},  # the reviewer's verbs are the worker's since PRD-39 S3
                       headers=auth).json()["seats"][0]["code"]
    sid = client.post("/api/mcp",
                      json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                      headers={"X-API-Key": plaintext}).headers["mcp-session-id"]
    client.post("/api/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                      "params": {"name": "register_agent",
                                 "arguments": {"label": "R", "enrolment_code": seat}}},
                headers={"X-API-Key": plaintext, "Mcp-Session-Id": sid})
    names = {t["name"] for t in client.post(
        "/api/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        headers={"X-API-Key": plaintext, "Mcp-Session-Id": sid},
    ).json()["result"]["tools"]}

    for needed in ("claim_review", "sign_off", "bounce", "review_recommendation"):
        assert needed in names, f"an enrolled (reviewing) worker was not shipped {needed}"


def test_a_worker_credential_runs_on_core(client, auth):
    """The control: if every fleet role got the tier, granting it would prove nothing. A
    worker claims, works and hands back — none of that is fleet administration."""
    proj = client.post("/api/projects", json={"name": "TierWorker"}, headers=auth).json()["id"]
    key = client.post("/api/fleet/keys",
                      json={"project_id": proj, "role": "worker", "wave": "w1"},
                      headers=auth).json()

    assert not (key.get("tool_tiers") or [])
    names = set(_list(client, key["plaintext"]))
    assert not (names & set(tt.TOOL_TIERS)), "a worker was shipped tiered tools"


# ---- the sizes, pinned ------------------------------------------------------------------

#: What core measures TODAY. A literal somebody typed, for the reason `MEASURED_TOKENS` is
#: one: a figure derived the same way on both sides agrees by construction and can never
#: fail. This one disagrees the moment core moves, which forces whoever moved it to re-run
#: the arithmetic — and moving core is the thing worth noticing, since core is what every
#: key pays.
CORE_TOKENS = 9883  # GRPH-3562: `test_command` stays on the get_context reply and off its output schema, so core does not pay the +11; was 9894. GRPH-3485: +5, the item `kind` enum gains `performance` (+8), partly paid by a shorter update_item description; was 9878.  GRPH-3345: -11, create_item gains issue + recommended + recommended_text + recommended_reason, paid by trimming get_context and the claim lease/wait descriptions; was 9889. GRPH-3263: +55, get_prd gains `specs` (one outputSchema field and one clause) — the exact spec versions a PRD's approvals relied on and produced, which every builder handed an item reads; was 9834. GRPH-3113: -5, search_items also matches a question subject; its description trimmed; was 9839. GRPH-3108: -6, create_item question_kind + subject paid by trimming setup_project and a touchpoints example; was 9845. GRPH-2372: +5, `fixes` in the link_items type enum; was 9840. GRPH-1996: +657, the five PRD-link tools (P104 S3) — core, because the link directive reaches every agent working a PRD and must be answerable; was 9183. GRPH-1955: +22, list_projects include_archived and an `archived` flag; was 9161. GRPH-1799: -17, get_backlog description trimmed to pay for line_id; was 9178. GRPH-1695: +26, distinct_from/found_during on create_item; was 9152. GRPH-1683: +41, fix-filing fields on create_item/update_item; was 9111. GRPH-1652: +20, claim_review `withheld`; was 9091. P75 S1: +answer_wait (+170); was 8921, GRPH-1358: GRPH-1358: +kind on the item writes, -6 net (see test_mcp_footprint)
# 8920 -> 8927 (GRPH-1271): update_item evidence carries the `test` run fields
# build.engine_evidence reads, net of shorter update_item descriptions.
# 8919 -> 8918 (GRPH-893): create_item/update_item `description` carries the ## Acceptance
# convention planners never saw. Paid inside the same two tools (trimming prose on their
# own descriptions, touchpoints, blocker, fidelity, prd_*), so core shrank by one.
# 8923 -> 8919 (GRPH-1055): `claim_review` names a clause that needs `gh` or
# `human-only` and says not to bounce it. Core by nature — every reviewer holds
# it — and the new sentence is shorter than the one it replaced, so core shrank.
# 8897 -> 8923 (GRPH-991): `release_item` gains `reason` and stops describing itself as
# "moves it back to `next` by default", which was true of a build claim and false of a review
# claim. Core by nature — every reviewer holds it on a core key, so there is no tier to put
# the correction in. It buys back a wrong instruction rather than a new capability: the clause
# it removes is what sent a reviewer with an unfetchable branch to `bounce`, the one verb the
# manifest advertised for handing review work back, and a bounce is charged to the builder's
# vendor/model. Description trimmed first, per GRPH-988 (236 chars -> 163).
# 8887 -> 8897 (GRPH-839): `update_item` declares `evidence_intake`, so the reply says how
# many receipts the server took. Core by nature — `update_item` is how every agent records
# proof, and this is the tool that was discarding it in silence. Ten tokens is the whole
# reason it is one opaque object and not the three properties the finding proposed.
# 8892 -> 8887 (GRPH-719): register_agent's `project_id` output, minus two core description trims.
# 8891 -> 8892 (PRD-36): `assigned` on register_agent's output, `code_neighbors` trimmed.
# 9076 -> 8891 (PRD-35). `brief` on get_item_details adds ~10; the trims that paid for the
# `delegate` tool in the full manifest (see test_mcp_footprint.MEASURED_TOKENS) landed
# mostly on core descriptions, so core SHRANK. Same meaning, fewer words; nothing dropped.
# 9064 -> 9076 (PRD-34 D5). `heartbeat` gains `status` and `files`, the reported half of the
# Live feed. Core by nature — every agent reports what it is doing — and paid for by trimming
# heartbeat's own descriptions; the full manifest stays under its ceiling at 14199.
# 9066 -> 9064 (GRPH-652). `prd_coverage` names empty_sections vs gaps; shorter than
# the gaps-only sentence, so core shrank two tokens.

#: Per tier, so a tier cannot quietly grow back to the untiered weight — the item's
#: acceptance, in a form that fails when it stops being true.
# fleet 1055 → 1046: `reviewer` left the role enums (PRD-39 S3).
# fleet 1051 → 1100: `mint_enrolment` gains `review_only` (GRPH-988), a seat that may review
# and may never take build work. The whole bill is in this tier and CORE_TOKENS does not move,
# which is the argument for not funding it out of prose every key pays for.
# GRPH-1089: bound_only is fleet-only args, not base TOOLS, so fleet stays 1100.
# codegraph 1791 → 1790: record_scan refuses an unknown scanner with no category (GRPH-1108).
# GRPH-1125: `result` is fleet-only on record_scan; base prose trimmed, tier unchanged.
# codegraph 1790 → 1789: GRPH-1125 met GRPH-1128's "keeps prior rows" on main.
# codegraph 1789 → 1794: scans_due output names empty_reason (GRPH-1126).
# GRPH-1127: record_scan's finding grain is a fleet-only findings description; codegraph stays 1794.
# codegraph 1794 -> 1795 (GRPH-1129): write key suffices, planners refused; findings' repeat cut.
# GRPH-1248: fleet 1100 -> 1413, `list_entitlements` + `set_entitlement` (PRD-62 S2). The whole
# bill is in this tier; CORE_TOKENS does not move.
# GRPH-1262: misc 1238 -> 1346, `get_rule_toggles` (PRD-P63 S2a). CORE_TOKENS does not move.
# prd 1998 -> 2397 (GRPH-1275): put_document + get_document + search_docs, tiered with the spec tools.
# prd 3100 -> 3986 (GRPH-1280): the six review-loop tools. 3986 -> 3993: `accepted_by` required.
# prd 2396 -> 3100 (GRPH-1279): the five design-set tools, tiered with the spec tools.
# prd 3993 -> 4125 (GRPH-1304): `accept_set_constraints`. The whole bill is this tier;
# CORE_TOKENS does not move.
# prd 4143 -> 4143 (GRPH-1305): `canvas_check` on file_finding, paid by shorter descriptions.
# prd 4140 -> 3731 (GRPH-1368): the three accept tools are removed.
# fleet 1559 -> 1733 (GRPH-1480): report_utilization in the fleet tier.
# prd 3731 -> 3750 (GRPH-1495): reference documents on put_document and search_docs.
# prd 3848 -> 3864 (GRPH-1691): `decompose_prd` gains `splits` (+16). The whole bill is
# this tier; CORE_TOKENS does not move. Same delta as MEASURED_TOKENS 18021 -> 18037.
# prd 3864 -> 3863 (GRPH-1690): `depends_on`, `drop_links` and `add_links`, paid by
# dropping the touchpoints and splits property descriptions. CORE_TOKENS does not move.
# misc 1586 -> 1585 (GRPH-1746): `create_project` gains `accent2` and `pattern`, paid by
# shorter `create_project` and `publish_memory` descriptions. This tier's //4 drops one.
# CORE_TOKENS and MEASURED_TOKENS do not move.
# codegraph 1795 -> 1808 (GRPH-1819): describe_code gains `stale` and the omitted-summary rule.
# Same +13 as MEASURED_TOKENS 18141 -> 18154; CORE_TOKENS does not move.
# codegraph 1808 -> 1811 (GRPH-1845): describe_code gains `producer`; its description is trimmed.
# codegraph 1811 -> 1819 (GRPH-3159): record_scan category enum gains four compliance categories; its description is trimmed.
# fleet 1733 -> 1877 (GRPH-1856, P98 S3): `bench`. The whole bill is this tier.
# fleet 1877 -> 1881 (GRPH-1857, P98 S4): `bench` suite actions.
# prd 3863 -> 3864 (GRPH-1895): `decompose_prd` names `split_refused`. The whole bill is
# this tier; CORE_TOKENS does not move. MEASURED_TOKENS 18305 -> 18307 with it.
# fleet 1881 -> 2023 (GRPH-2314, P117): `tier_savings`, the savings rollup a planner quotes.
# The whole bill is this tier; CORE_TOKENS does not move. MEASURED_TOKENS 19006 -> 19148.
# fleet 2023 -> 2024 (GRPH-2337, P118): `delegate` and `bounce.needs_tier` gain the `s` tier.
# fleet 2024 -> 2302 (GRPH-2394, P122): `add_to_drain` and `remove_from_drain`, planner-only.
# The whole bill is this tier; CORE_TOKENS does not move. MEASURED_TOKENS 19153 -> 19431.
# prd 3864 -> 3876 (GRPH-2407, landing GRPH-1308): `file_finding` gains `cites_file` and
# `cites_symbol`; its description is trimmed to pay part of it. MEASURED_TOKENS 19431 -> 19444.
# misc 1606 -> 1846 (GRPH-2575): `create_project_link`. The whole bill is this tier;
# CORE_TOKENS does not move. MEASURED_TOKENS 19444 -> 19683 with it.
# misc 1846 -> 2331 (GRPH-2576): `remove_project_link` and `list_project_links`, and
# `create_project_link` names the removal fields. The whole bill is this tier.
# CORE_TOKENS does not move. MEASURED_TOKENS 19683 -> 20169 with it.
# GRPH-2577: `create_item` gains `waiting_item_id`. Paid by dropping the period on
# that tool's touchpoints description, so CORE_TOKENS stays 9845, MEASURED_TOKENS
# stays 20169, and no tier moves.
# GRPH-2578: `update_item` gains `withdraw` (boolean). Paid by shortening that
# tool's own prose, so CORE_TOKENS stays 9845 and MEASURED_TOKENS stays 20169.
# misc 2331 -> 2789 (GRPH-2580): `put_contract` and `get_contract`. The whole bill
# is this tier; CORE_TOKENS does not move. MEASURED_TOKENS 20169 -> 20628 with it.
# misc 2789 -> 2975 (GRPH-2986): `get_flow`, the Flow page's read. The whole bill is this
# tier; CORE_TOKENS does not move. MEASURED_TOKENS 20635 -> 20821 with it.
# misc 3317 -> 3327 (GRPH-3123): `report_graphban_issue` gains `component`. The whole bill
# is this tier; CORE_TOKENS does not move. MEASURED_TOKENS 21163 -> 21173 with it.
# misc 3327 -> 3329 (GRPH-3156): `recommend_ruling` gains `purpose_conflict`, partly paid by
# trimming its own description. CORE_TOKENS does not move. MEASURED_TOKENS 21168 -> 21169.
# prd 3890 -> 3889 (GRPH-3189): `decompose_prd` states the piece `touchpoints` key form,
# paid for by trimming the rest of its description. MEASURED_TOKENS does not grow.
# prd 3889 -> 3883 (GRPH-3257): `put_document` gains `system_spec` and `slug`, paid by
# trimming its description. CORE_TOKENS does not move.
# prd 3883 -> 3885 (GRPH-3280): `get_document` gains `slug` for the generated Stack map.
# prd 3885 -> 3890 (GRPH-3261): `put_document` gains `base` and says the system-spec
# lifecycle (idea, draft, stale-base refusal). CORE_TOKENS does not move.
# prd 3890 -> 3907 (GRPH-3293): `put_document` gains `unlink` and `body` leaves `required`
# (an unlink carries no body). The whole bill is this tier; CORE_TOKENS does not move.
# MEASURED_TOKENS 21178 -> 21195 with it.
# prd 3907 -> 3919 (GRPH-3299): `put_document` says a save needs a body, names the no-edit
# link path (send the current text) and that unlink takes no body; paid by trimming its own
# description. The whole bill is this tier; CORE_TOKENS does not move.
# MEASURED_TOKENS 21195 -> 21206 with it.
# prd 3919 -> 3959 (GRPH-3269, merged onto GRPH-3299): `put_document` gains `accept`,
# `accepted_by` and `commit` (accepting an idea as built). The whole bill is this tier;
# CORE_TOKENS does not move. MEASURED_TOKENS 21206 -> 21247 with it.
# prd 3959 -> 3961 (GRPH-3274): `get_document` description names spec slug[@1.0].
# prd 3961 -> 3894 and misc 3541 -> 3594 (GRPH-3475): `record_spec_review` gains `prd_id`,
# `verdicts` and `tests_passed` for the reviewer's final check, paid by trimming close_prd,
# create_prd and request_rebaseline. CORE_TOKENS does not move.
TIER_TOKENS = {"prd": 3894, "codegraph": 1819, "fleet": 2304, "misc": 3594}
# misc 3328 -> 3541 (GRPH-3467): `record_spec_review`, the spec reviewer's recording.
# fleet 2309 -> 2305 (GRPH-3535): `report_utilization` says a PRD-limited key must
# pass `wave`, paid by trimming its own description. 2302 -> 2309 was `wave` on the schema.
# misc 3329 -> 3328: `propose_rule` says a `change` may loosen, paid inside its description.
# misc 3113 -> 3317 (GRPH-3107): `recommend_ruling`, the arbiter's recommendation.
# misc 2975 -> 3114 (GRPH-3048): `request_review`. 3114 -> 3113 (GRPH-3049): `summary`, a
# shorter description.
# prd 3876 -> 3884 (GRPH-2914): `update_prd` takes `withdraw`.
# prd 3884 -> 3890 (GRPH-3000): `search_docs` takes `kinds` and `status`.
# misc 1585 -> 1606 (GRPH-1952, P92 D4): `propose_rule` takes `import_run`.
# misc 1577 -> 1586 (GRPH-1780, P91 S8): `propose_rule` names the guidance draft.
# misc 1463 -> 1577 (GRPH-1775, P91 S3): `propose_rule`. The whole bill is this tier.
# codegraph 1786 -> 1788 (GRPH-1061): record_scan's category enum gains `tests`.
# codegraph 1786 -> 1789 (GRPH-1060): record_scan's category enum gains "deadcode".
# codegraph -> 1791 with both: measured when GRPH-1060 and GRPH-1061 met on main.
# codegraph 1009 -> 1786 (GRPH-1035): record_scan + scan_status + scans_due. Descriptions
# trimmed; the two reads were unclassified and leaked into core manifests — tiering them
# here is the bounce fix. CORE_TOKENS unchanged.
# PRD-36: fleet +`seat`/`wave` on delegate and its `enrolment_code`; misc trims (learning_loop,
# publish_memory, reject_memory); codegraph and prd moved by the shared-description trims.
# PRD-35: fleet 799 -> 1008 (`delegate`, ~209 after its own trim). prd 2002 -> 1998,
# codegraph 1030 -> 1009, misc 1288 -> 1274: the description trims that paid for it
# (update_prd, describe_code/link_code, report_graphban_issue, and the shared
# `project_id` property description every tiered tool carries).
# prd 2001 -> 2002 (GRPH-654). `decompose_prd` names the approved gate.
# fleet 1046 -> 1051. `delegate` declares `withdrew` and `enrolment_code` nullable, which
# is what they have always returned; the old declaration broke every first delegation.


def test_the_core_manifest_is_the_size_recorded():
    measured = _tokens(set(tt.CORE_TOOLS))
    assert measured == CORE_TOKENS, (
        f"core is {measured} tokens, recorded as {CORE_TOKENS}. Every key pays this. If a "
        "tool moved into core, argue for it in CORE_TOOLS and update the number; if one grew, "
        "that is the growth this exists to make visible."
    )


@pytest.mark.parametrize("tier", ALL_TIERS)
def test_each_tier_is_the_size_recorded(tier):
    measured = _tokens({n for n, t in tt.TOOL_TIERS.items() if t == tier})
    assert measured == TIER_TOKENS[tier], (
        f"{tier} is {measured} tokens, recorded as {TIER_TOKENS[tier]}"
    )


def test_the_default_manifest_is_much_smaller_than_the_untiered_one():
    """The acceptance, as a floor rather than an exact ratio so it does not fail for the
    wrong reason every time a tool lands.

    **The threshold is 0.7 and it started at 0.6, which is the honest history.** The first
    split measured core at 52% off the untiered manifest. Four existing guards then proved
    four separate tools had to be core after all — `test_mcp_annotations` on `get_prd`
    ("absent from a manifest looks like a tool that does not exist"), `test_setup_project` on
    the bootstrap `get_context` points at, and the role-manifest suite on the worker's cluster
    verbs and the shared fleet reads. Each correction moved a tool from a tier into core and
    the saving fell to 38%.

    That is the number, and it is the one worth having: a 52% saving that costs a solo agent
    the ability to read the spec it is working to is not a saving. Raised deliberately rather
    than by reflex when it went red — the same discipline the ceiling in
    `test_mcp_footprint.py` demands of itself.
    """
    full = len(json.dumps({"tools": TOOLS})) // 4
    core = _tokens(set(tt.CORE_TOOLS))
    assert core < full * 0.7, f"core {core} vs full {full} — tiering is not paying for itself"
    # ~5,100 tokens per agent per turn, which is what this is actually worth.
    assert full - core > 4000, f"only {full - core} tokens saved"


# ---- the registry shows the number the key actually gets --------------------------------

def test_the_registry_reports_the_manifest_size_each_key_actually_gets(client, auth):
    """The API keys page shows a tool count beside each agent key. A key minted "with
    everything" that still showed 34 tools was undiagnosable from a registry that listed
    nothing — the operator's only instrument was wiring the key into an agent and counting.

    The count must be THAT key's `tools/list` length: not the server-wide total, and not a
    client-side sum over tier labels (a second copy of `TOOL_TIERS` waiting to drift). So it
    is asserted against the manifest the MCP endpoint ships the same key, per key.
    """
    core = _mint(client, auth)
    tiered = _mint(client, auth, tiers=ALL_TIERS)
    by_id = {k["id"]: k for k in client.get("/api/api-keys", headers=auth).json()}

    assert by_id[core["id"]]["tool_count"] == len(_list(client, core["plaintext"]))
    assert by_id[tiered["id"]]["tool_count"] == len(_list(client, tiered["plaintext"]))
    # And the two differ, so equality above cannot be satisfied by a constant.
    assert by_id[core["id"]]["tool_count"] == len(tt.CORE_TOOLS)
    assert by_id[tiered["id"]]["tool_count"] == len(TOOLS)
    # The mint response carries it too, so the one-time banner can say it.
    assert core["tool_count"] == by_id[core["id"]]["tool_count"]


def test_a_sync_credential_reports_no_tool_count_rather_than_zero(client, auth):
    """A link key never calls MCP. `None` there is "not applicable"; `0` would read as a
    broken key — the absence-reads-as-something defect pointing the other way."""
    r = client.post("/api/api-keys", headers=auth,
                    json={"name": "laptop", "scopes": ["sync"], "project_id": "core"})
    assert r.status_code == 201, r.text
    assert r.json()["tool_count"] is None
    listed = {k["id"]: k for k in client.get("/api/api-keys", headers=auth).json()}
    assert listed[r.json()["id"]]["tool_count"] is None

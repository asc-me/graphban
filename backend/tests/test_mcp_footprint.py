"""AL-78: keep the MCP surface cheap for the agents that carry it.

Two costs an agent pays: the tool manifest shipped on every `tools/list`, and the
payload of every read. These tests pin the wins — a scope-gated manifest and lean
list rows — so they can't silently regress.
"""
import json

from app.mcp_server import TOOLS, _READ_ONLY
from app.services import tool_tiers

# The ceiling, and what the manifest actually costs against it TODAY (GRPH-547).
#
# `MEASURED_TOKENS` is a literal somebody typed, never a computed value — that is the whole
# point. A figure derived the same way on both sides of an assertion agrees by construction
# and can never fail; this one disagrees the moment the manifest moves, which forces whoever
# moved it to re-run the arithmetic and write down the new number.
#
# That habit is what has never formed. This file's docstring below complains that tools were
# "added without anyone re-running the arithmetic, three times now" — and then it happened
# again: the prose recorded ~201 tokens of headroom while the real figure had fallen to ~21,
# so the one place an author would look to decide "do I have room?" read ten times too
# generous for months. The complaint was accurate and could not enforce itself.
#
# Raising CEILING is a decision, not a fix. The history below is a series of raises that the
# docstring itself argues should have been trims.
CEILING = 21515
# 13592 -> 13595 (GRPH-146). `get_code_map` gained `limit`/`offset` so a bounded read is
# possible at all, and that two-property addition did NOT fit: it cost ~73 tokens against 8 of
# headroom. It was paid for inside the manifest rather than by raising the ceiling — four
# pieces of prose that restated their own machine-readable schema were removed (`fidelity`'s
# "`low` or `high`" beside its enum, in two tools; `kind` "optionally filter by" beside its
# enum; and one sentence of flavour) and the new output fields were left undeclared.
#
# Recorded because the arithmetic is the finding: adding two integer parameters to one tool
# required trimming four unrelated places to fit. There is no room for the next one, which
# makes GRPH-146's OTHER half — tiered exposure — a prerequisite for new MCP surface rather
# than an optimisation.
#
# 13595 -> 13619 (GRPH-571), and **THE NUMBER THIS FILE DEFENDS HAS MOVED.** Read this before
# treating the raise below as a sixth capitulation.
#
# Every bump since GRPH-254 ended with some version of "the next one should be the real fix",
# and named it: progressive disclosure / tiered exposure (GRPH-48, GRPH-146). The note above
# is blunt about what that was worth — "this guard cannot force that work, only make its
# absence visible — and it has, five times now." It has now shipped. A key is minted with tool
# TIERS; the default manifest is core only, and `prd`, `codegraph`, `fleet` and `misc` are
# opt-in.
#
# So this figure stopped being what an agent pays. **Nobody receives the full manifest** unless
# they ask for all four tiers. What every key pays is CORE, and that is pinned in
# `test_tool_tiers.py` by EXACT EQUALITY (`CORE_TOKENS`), as is each tier (`TIER_TOKENS`) —
# strictly tighter than the ceiling they replace, because a ceiling permits silent growth up to
# it and an equality permits none at all. A new tool now trips whichever pin it lands in, and
# which pin it lands in says who pays for it.
#
# The +24 is this change's own cost, and it is worth naming rather than hiding in the total:
# `get_context` gained `missing_tiers` and `widen_hint`, which is how an agent learns the tiers
# exist. Tiering without that advertisement would be GRPH-580 one layer along — a capability
# that works and cannot be discovered — so it is the last thing that should have been trimmed
# to make the number fit.
#
# The ceiling is 14200 rather than 13650 because this number now bounds TOTAL SURFACE
# rather than per-agent cost, and total surface is allowed to grow — that is the point of
# having tiers to put it in. It is not slack for core. Core cannot move by a single token
# without `CORE_TOKENS` failing.
#
# 14000 -> 14200 (`get_lessons` CORE). The tool is ~458 tokens after slimming nested
# outputSchema enums. MEASURED 14079 cannot fit in 14000. Slack shrank (381 → 121). The
# third-state sentences in the description are load-bearing (score null is not a high
# score; eligibility unverifiable until attributed and scanned) — trimming them would
# not claw back 80+ tokens. CORE_TOKENS 8497 → 8956 is the bill every key pays; this
# raise is not a licence to grow core without that equality.
# 14199 -> 14184 (PRD-35). `delegate` (fleet tier, ~215) and `brief` on get_item_details
# (~10) cost ~225; paid by trimming thirteen descriptions to the same meaning in fewer
# words (delegate itself, get_context, add_memory, claim_cluster, graph_query,
# register_agent, sign_off, claim_next, link_code, update_prd, suggest_next,
# search_memory, mint_enrolment, get_lessons, describe_code, propose_allocation,
# retire_wave, report_graphban_issue) and the shared `project_id` / `wait_seconds` /
# `fields` property descriptions. Every third-state sentence survived. Headroom 16.
# 14184 -> 14197 (PRD-36). `delegate` gains `seat` and `wave` and returns `enrolment_code`;
# `register_agent` returns `assigned`. Paid by trimming learning_loop, publish_memory,
# reject_memory, code_neighbors and fleet_status to the same meaning in fewer words.
# 14197 -> 14192 (GRPH-719). `register_agent` returns `project_id` (+~6); paid by trimming
# suggest_next and unlink_items. Headroom 8.
# 14192 → 14183 with S3 of PRD-39: `reviewer` left the role enums, nine tokens on every
# manifest. Recorded in docs/prd-39-fleet-two-axes.md §7.11.
# 14183 → 14188. `delegate`'s `withdrew` and `enrolment_code` are declared nullable, and
# `["string", "null"]` costs more than `"string"`. Not paid for by a trim: the previous
# declaration made every FIRST delegation unusable by a validating client, so these five
# tokens buy back a broken tool rather than a new one. Headroom 12.
# 14188 → 14198 (GRPH-839). `update_item` declares `evidence_intake`, so a caller is told how
# many of its receipts the server actually took — a string receipt used to be dropped in
# silence while the call reported success and the status moved. Ten of the twelve remaining
# tokens, and NOT paid for by a trim, for the same reason as the line above: it buys back a
# tool that could report a completion whose proof it had discarded. Declared as one opaque
# object rather than three properties precisely because of this number — spelling out
# {sent, added, dropped} costs 36 and would have needed a raise. Headroom 2.
# 14198 -> 14247 (GRPH-988), and CEILING 14200 -> 14250 with it. `mint_enrolment` gains
# `review_only`: a seat kind that may review and may never TAKE build work. Without it a
# supervisor started with `--max-workers 0` — which does pin its own `need` at zero — still
# minted its reviewer children plain worker seats, and one claimed GRPH-965 and built it while
# the child actually assigned to that item produced nothing. The sign-off that was supposed to
# be cross-vendor came from the vendor that built the work.
#
# Trimmed before raising, per the procedure: the description started at ~113 tokens naming
# every tool that refuses and arguing why a seat kind is not a role, and was cut to ~49 saying
# only what a caller has to know. The remaining 47-over was NOT paid by trimming unrelated
# descriptions, and the reason is who pays: this lands entirely in the opt-in `fleet` tier, so
# TIER_TOKENS["fleet"] 1051 -> 1100 is the whole bill and CORE_TOKENS does not move by a
# token. Funding it out of core or read-tool prose would move the cost onto keys that cannot
# use the flag at all. Headroom 3.
# 14247 -> 14273, and CEILING 14250 -> 14280 with it (GRPH-991). `release_item` gains
# `reason`, and its description stops saying "moves it back to `next` by default" — true of a
# BUILD claim, false of a REVIEW one, which stays in `review`. That one clause is why a
# reviewer holding an item whose branch it cannot fetch reached for `bounce`: it was the only
# verb the manifest advertised for handing review work back, and it writes
# `outcome="bounced"` into the builder's cell of the preference matrix, so a supervisor that
# had not published the branch yet was charged to the vendor that built the work. GRPH-987
# tells reviewers NOT_YET instead, but a sentence in a prompt is not a control when the
# manifest points the other way.
#
# Trimmed before raising, per the procedure above: the description started at 236 chars
# arguing the unfetchable-revision case and was cut to 163 saying only what a caller cannot
# get from the schema. The remaining 23-over is NOT funded out of unrelated core or read-tool
# prose, which is GRPH-988's own argument turned the other way: that change landed entirely in
# the opt-in `fleet` tier, so the tier paid and core did not move. This one lands in core and
# cannot be tiered, because every reviewer holds `release_item` on a core key — the shape
# `heartbeat`'s `status`/`files` set. Headroom 7.
# 14273 -> 15050, and CEILING 14280 -> 15060 with it (GRPH-1035). Three scan tools
# (record_scan, scan_status, scans_due). Bounce: scan_status/scans_due were unclassified and
# leaked into every default manifest; both now sit in the opt-in `codegraph` tier next to
# record_scan. Descriptions and outputSchemas trimmed first. The remaining over is NOT funded
# out of core prose — CORE_TOKENS stays 8923; TIER_TOKENS["codegraph"] 1009 -> 1786 is the
# whole bill. Same argument as GRPH-988: opt-in tier pays. Headroom 10.
# 15050 -> 15046 (GRPH-1055). `claim_review` says a clause that needs `gh` or
# `human-only` is not offered, and not to bounce it. Paid by trimming that
# tool's own description (the sentence is shorter than the one it replaced);
# core 8923 -> 8919. Ceiling unchanged. Headroom 14.
# 15046 -> 15049 (GRPH-1060). `record_scan`'s category enum gains "deadcode"; the enum is
# the contract an agent reads, so leaving it out would make the schema lie. Billed to the
# opt-in codegraph tier (1786 -> 1789); core unchanged. Headroom 11.
# 15046 -> 15049 (GRPH-1061). `record_scan`'s category enum gains `tests`; the enum is
# CATEGORIES itself, so the name cannot be left out. The `tests` counts property rides in
# `_FLEET_ONLY_ARGS` (record_scan is a worker tool) and costs the base manifest nothing.
# Opt-in codegraph tier pays (1786 -> 1788); core unchanged. Headroom 11.
# 15049 -> 15052 when GRPH-1060 and GRPH-1061 met on main: each enum entry is billed on
# its own (both branches said 15049 from the same base). Measured, not summed. Headroom 8.
# 15052 -> 15050 (GRPH-893). create_item/update_item `description` names the ## Acceptance
# convention `sign_off` parses — the planner writing a description is the one who needs it.
# Paid inside the same two tools' own prose; core 8919 -> 8918. Headroom 10.
# GRPH-1089: `bound_only` rides `_FLEET_ONLY_ARGS` on delegate and mint_enrolment, so
# MEASURED_TOKENS stays 15050, CORE_TOKENS 8918, and TIER_TOKENS fleet 1100.
# 15050 -> 15049 (GRPH-1108). record_scan's "First category: security (...)" becomes the
# refusal of an unknown scanner_id with no category; codegraph 1791 -> 1790. Headroom 11.
# 15049 -> 15048 (GRPH-1125). `result` is fleet-only on record_scan; base prose trimmed.
# 15048 -> 15053 (GRPH-1126). scans_due gains empty_reason in its output schema.
# GRPH-1127: record_scan's finding grain (advisory_id, kind, count, …) is named in a fleet-only
# findings description, so MEASURED_TOKENS stays 15053.
# GRPH-1129: record_scan says a write key suffices and planners are refused; paid by dropping
# the base findings description's repeat of "clean with result=complete", so it stays 15053.
# 15053 -> 15056 (GRPH-1137). `create_item` gains `question` and `options`, the only way an agent
# can file a structured decision wait. Paid by shortening `_EFFORT_DESC` (three tools), the
# `fidelity` default and one `touchpoints` sentence, which keeps the ceiling and the worker
# key's >10% saving (test_mcp_role_manifest) intact. core 8918 -> 8920. Headroom 4.
# 15056 -> 15369, and CEILING 15060 -> 15380 with it (GRPH-1248, PRD-62 S2). Two tools,
# `list_entitlements` and `set_entitlement`: the org's capacity-routing registry. Two names
# rather than one with a mode because the read is open and the write is planner-gated, and
# one tool cannot carry both gates. Trimmed first — descriptions cut to the credential rule and
# the trust caveat, the `project_id` descriptions dropped — and `register_agent`'s new
# `entitlements` rides `_FLEET_ONLY_ARGS`. The rest is NOT funded out of core: both tools are
# in the opt-in `fleet` tier (and premium, D8), so TIER_TOKENS["fleet"] 1100 -> 1413 is the
# whole bill and CORE_TOKENS does not move. Same argument as GRPH-988 and GRPH-1035.
# Headroom 11.
# 15369 -> 15515, and CEILING 15380 -> 15530 with it (GRPH-1249, PRD-62 S3). One tool,
# `report_entitlement_event`: the runner's ledger report and the spawn admission check. One
# name with an `event` enum rather than five, since five tools cost five descriptions. The
# description is cut to one sentence; the rest is in opt-in `fleet` tier (premium, D8), so
# TIER_TOKENS["fleet"] 1413 -> 1559 is the whole bill and CORE_TOKENS does not move. Headroom 15.
# 15515 -> 15623, and CEILING 15530 -> 15640 with it (GRPH-1262, PRD-P63 S2a). One tool,
# `get_rule_toggles`: the library rules' resolved toggles. A read only — there is no MCP write,
# because D10 keeps setting a toggle a person's request — so one tool, not two. Description cut
# to one sentence and the output schema to its one array. Opt-in `misc` tier, so
# TIER_TOKENS["misc"] 1238 -> 1346 is the whole bill and CORE_TOKENS does not move. Headroom 17.
# 15515 -> 15914, and CEILING 15530 -> 15930 with it (GRPH-1275). put_document, get_document and
# search_docs: three new tools, each carrying the shared project_id property and an output
# schema. Descriptions are one line each; the rest is the fixed per-tool wrapper. Tiered `prd`,
# so TIER_TOKENS["prd"] 1998 -> 2397 is the whole bill and a default key does not pay it.
# Headroom 16.
# 15914 -> 16021, and CEILING 15930 -> 16040 with it: GRPH-1262's `get_rule_toggles` (+108, misc
# tier, above) merged onto GRPH-1275's three document tools. The two raises add; neither tool
# set moves CORE_TOKENS. Headroom 19.
# 16021 -> 16020 (GRPH-1277): search_docs `limit` -> `top_k` and a shorter description.
# 16020 -> 16724 (GRPH-1279): open_design, put_preamble, put_set_constraints, confirm_tier and
# get_design_set, all in the `prd` tier (+704 there); CORE_TOKENS does not move. CEILING 16040 -> 16743.
# 16724 -> 17610 (GRPH-1280): compile_prompts, accept_prompt, put_canvas, file_finding,
# resolve_finding and accept_design, all in the `prd` tier (+886 there); CORE_TOKENS does not
# move. CEILING 16743 -> 17629.
# 17610 -> 17618 (GRPH-1280 bounce): `accepted_by` is required on accept_prompt and accept_design,
# since a bare credential is a relay and never the person. CEILING does not move.
# 17618 -> 17624 (GRPH-1271): update_item's evidence items carry the `test` run fields
# (engine, scope, passed, failed, skipped) build.engine_evidence reads; paid for by shorter
# update_item descriptions. CEILING does not move.
# 17624 -> 17756, and CEILING 17629 -> 17775 with it (GRPH-1304). One tool,
# `accept_set_constraints`: a person accepts the constraints hash `put_set_constraints` stores.
# The description is one sentence. It stays on the opt-in `prd` tier beside `accept_prompt`,
# because the planner who relays that accept is the one `compile_prompts` refuses until this
# hash is accepted. Hiding it from that manifest would leave the refusal with no tool to name.
# TIER_TOKENS["prd"] pays the bill; CORE_TOKENS does not move. Headroom 19.
# 17774 -> 17774 (GRPH-1305): file_finding gains a bare `canvas_check` object, paid for by
# shorter file_finding and resolve_finding descriptions. Its shape ({must_contain,
# must_not_contain, member?}) lives in docs/mcp.md and the validation hint, not the manifest.
# CEILING does not move. Headroom 1.
# 17771 -> 17765 (GRPH-1358): `kind` on create_item/update_item (an enum with no `type`, the
# shape `scope` already uses), paid for by dropping create_item's prose that restated its own
# fields (`status` "Defaults to backlog.", `prd_id`, `prd_section`). CEILING does not move.
# Headroom 10.
# 17765 -> 17356 (GRPH-1368): accept_set_constraints, accept_prompt and accept_design are removed.
# 17356 -> 17530 (GRPH-1480): report_utilization lands in the fleet tier. Headroom 245.
# 17530 -> 17550 (GRPH-1495): put_document gains `reference` and `item_id`, search_docs gains
# `include_reference`; paid partly by a shorter put_document description. Headroom 225.
# 17720 -> 17739 (GRPH-1652): claim_review names what it withheld (`withheld` in its output
# schema, one clause in its description). CEILING does not move. Headroom 36.
# 17739 -> 17852, and CEILING 17775 -> 17865 with it (GRPH-1681). One tool, `create_line`, on
# the opt-in `prd` tier beside create_prd (planner-only). TIER_TOKENS["prd"] pays the bill;
# CORE_TOKENS does not move. Headroom 13.
# 17852 -> 17893, and CEILING 17865 -> 17905 with it (GRPH-1683). `line_id`, `blocks` and
# `severity` on create_item (core), `line_id` and `severity` on update_item. Headroom 12.
# 17893 -> 18010, and CEILING 17905 -> 18022 with it (GRPH-1686). One read tool, `unscoped_fixes`,
# on the opt-in `misc` tier (TIER_TOKENS["misc"] 1346 -> 1463); CORE_TOKENS does not move. Headroom 12.
# 17893 -> 17919, and CEILING 17905 -> 17935 with it (GRPH-1695). `distinct_from` and
# `found_during` on create_item (core) and the `found_during` link type. Headroom 16.
# Merged (GRPH-1686 + GRPH-1695): 18036, CEILING 18048. Headroom 12.
# 18021 -> 18037 (GRPH-1691). `decompose_prd` gains `splits`. Paid by trimming that
# tool's description and the touchpoints hint. CEILING stays 18048. Headroom 11.
# 18037 -> 18036 (GRPH-1690). `decompose_prd` gains `depends_on`, `drop_links` and
# `add_links`. Paid by dropping the touchpoints and splits property descriptions and
# shortening the tool description. CEILING stays 18048. Headroom 12.
# 18036 -> 18150 (GRPH-1775, P91 S3): `propose_rule` in the misc tier, +114, and CEILING
# 18048 -> 18160 with it. Headroom 10. One-line description; args folded into `draft`.
# 18158 -> 18141 (GRPH-1799). `get_backlog` gains `line_id` and its description is shorter.
# CEILING stays 18160. Headroom 19.
# 18157 -> 18301 (GRPH-1856, P98 S3): `bench`, one tool with an `action` argument, in the fleet
# tier and planner-only. CEILING 18160 -> 18310 with it. Headroom 9.
# 18305 -> 18307 (GRPH-1895): `decompose_prd` names `split_refused`, the refusal an
# oversized section with no piece to split on returns. CEILING stays 18310. Headroom 3.
# Naming it costs 12; paying inside the same description ("Missing acceptance or" ->
# "No acceptance/", "linked, then backlog" -> "linked, backlog") took the bill to +2.
# 18307 -> 18329 (GRPH-1955): `list_projects` gains `include_archived` and its rows an
# `archived` flag, so an agent can see a project was put away rather than vanished. The
# description was shortened to pay part of it (-6). CEILING 18310 -> 18360. Headroom 31.
# 18329 -> 18350 (GRPH-1952, P92 D4): `propose_rule` takes `import_run`, so the customer's
# agent files its prose findings onto the run the CLI opened. Every harness's agent needs it,
# so it cannot be gated to a fleet key.
# 18350 -> 19007, and CEILING 18360 -> 19020 with it (GRPH-1996, P104 S3): five PRD-link tools
# (`request_prd_link`, `decide_prd_link`, `post_comment`, `list_threads`, `file_suggested_item`),
# +657, every one in core and open to every role. Not gated, and that is the decision: a link
# request or thread message is DELIVERED as a directive on heartbeat to whoever works the PRD,
# whatever its role, and a directive the agent has no verb to answer is the person-relay the
# PRD exists to remove. A tier would not have helped this number (CEILING measures every tier).
# Already at the bone: one-line descriptions, three to six properties, a two-field outputSchema.
# 19006 -> 19148, and CEILING 19020 -> 19160 with it (GRPH-2314, P117): one read tool,
# `tier_savings`, on the opt-in `fleet` tier (TIER_TOKENS["fleet"] 1881 -> 2023). CORE_TOKENS
# does not move. The PRD asks that a planner can quote the savings figures, and the
# below_floor sentence is load-bearing (a figure under the floor is never a saving), so it
# stays. One-line description, one property, a two-field outputSchema. Headroom 12.
# 19148 -> 19149 (GRPH-2337, P118): `delegate.tier` names `s`; the fleet tier carries the
# same +1 (TIER_TOKENS["fleet"] 2023 -> 2024). CEILING does not move. Headroom 11.
# 19149 -> 19153 (GRPH-2372, P121): `link_items.type` names `fixes`. CEILING does not move.
# Headroom 7.
# 19153 -> 19431, and CEILING 19160 -> 19445 with it (GRPH-2394, P122 "Drain record"): two
# tools, `add_to_drain` and `remove_from_drain`, which the PRD names as the MCP surface. Both
# on the opt-in `fleet` tier and planner-only (TIER_TOKENS["fleet"] 2024 -> 2302), so CORE_TOKENS
# does not move. One-line descriptions, three and two properties, a one-field outputSchema;
# the refusal list stays in the description because it is what a planner branches on. Headroom 14.
# 19431 -> 19444 (GRPH-2407, landing GRPH-1308): `file_finding` gains `cites_file` and
# `cites_symbol` so a correction can cite code and go stale when it changes. On the opt-in `prd`
# tier (TIER_TOKENS["prd"] 3864 -> 3876); CORE_TOKENS does not move. Paid in part by trimming
# file_finding's own description; CEILING does not move. Headroom 1.
# 19444 -> 19683, and CEILING 19445 -> 19698 with it (GRPH-2575): one tool,
# `create_project_link`, on the opt-in `misc` tier (TIER_TOKENS["misc"] 1606 -> 1846).
# CORE_TOKENS does not move. One-line description, one property, the output names both
# projects, the three creator ids and the two spec lists. Subtracting the tool leaves
# 19444, under the old ceiling: the raise is the new tool, which this guard permits.
# Headroom 15.
# 19683 -> 20169, and CEILING 19698 -> 20184 with it (GRPH-2576): `remove_project_link`
# and `list_project_links`, plus `create_project_link` naming `removed_at`, who removed
# it, and `filing`. Both new tools are on the opt-in `misc` tier (TIER_TOKENS["misc"]
# 1846 -> 2331). CORE_TOKENS does not move. One-line descriptions. Without the two new
# tools the manifest is 19740: the 42 over the old ceiling are those removal fields on
# the existing tool, not an unrelated growth. Headroom 15.
# 20169 -> 20628, and CEILING 20184 -> 20643 with it (GRPH-2580): `put_contract` and
# `get_contract`, both on the opt-in `misc` tier (TIER_TOKENS["misc"] 2331 -> 2789).
# CORE_TOKENS does not move. One-line descriptions. The owning side writes a version;
# the linking side files the change. Headroom 15.
# 20628 -> 20636 (GRPH-2914): `update_prd` gains `withdraw`, a bare boolean, for the PRD a
# project filed on another through a link. CEILING does not move. Headroom 7.
# 20636 -> 20635 (GRPH-2964): `related_work` says which rows are full items. Headroom 8.
# 20635 -> 20821, and CEILING 20643 -> 20836 with it (GRPH-2986, P146 "Agent and command line
# access"): one read tool, `get_flow`, on the opt-in `misc` tier (TIER_TOKENS["misc"]
# 2789 -> 2975). CORE_TOKENS does not move. One-line description, seven string properties,
# a one-field outputSchema. Subtracting the tool leaves 20635, under the old ceiling: the
# raise is the new tool, which this guard permits. Headroom 15.
# 20821 -> 20826 (GRPH-3000): `search_docs` takes `kinds` and `status`, two bare strings, paid
# partly by a shorter description. On the opt-in `prd` tier (TIER_TOKENS["prd"] 3884 -> 3890);
# CORE_TOKENS and CEILING do not move. Headroom 10.
# 20826 -> 20966, and CEILING 20836 -> 20976 with it (GRPH-3048): one tool, `request_review`, on
# the opt-in `misc` tier (TIER_TOKENS["misc"] 2975 -> 3114). One-line description, three
# properties, a one-field outputSchema. CORE_TOKENS does not move. Headroom 10.
# 20966 -> 20965 (GRPH-3049): `request_review` takes `summary`, paid by a shorter description
# and `acceptance` leaving `required` (the handler refuses it, showing the shape). misc
# 3114 -> 3113. Headroom 11.
# 20965 -> 21168, and CEILING 20976 -> 21179 with it (GRPH-3107, P153 "Recommendation record"):
# one tool, `recommend_ruling`, on the opt-in `misc` tier (TIER_TOKENS["misc"] 3113 -> 3317).
# CORE_TOKENS does not move. Three-line description, nine properties, a one-field
# outputSchema. Subtracting the tool leaves 20965, under the old ceiling: the raise is the
# new tool, which this guard permits. Headroom 11.
# 21178 -> 21195, and CEILING 21179 -> 21207 with it (GRPH-3293): `put_document` gains
# `unlink` (one boolean and one clause) and `body` leaves `required`, because an unlink
# carries no body. The refusals told readers to unlink a spec with no call that did it;
# this is that call, on the existing document tool rather than a new one. The description
# was already one line, so there was nothing left to trim there without losing the
# lifecycle contract; the whole bill lands in the opt-in `prd` tier
# (TIER_TOKENS["prd"] 3890 -> 3907) and CORE_TOKENS does not move. Headroom 12.
# 21195 -> 21236 on the first cut, and CEILING 21207 -> 21248 with it (GRPH-3269); merged
# onto GRPH-3299's 21206 the same bill measures 21247. `put_document` gains `accept`,
# `accepted_by` and `commit` — accepting a system-spec idea as built, a person's act an
# agent may relay only with a named person. Three properties and one clause are the whole
# bill: removing them measures 21206 again, under the old ceiling, so the raise is the
# CONTRACT (an agent cannot pass what it cannot see), not verbosity. The description was
# already one line; the clause is as short as the act. The whole bill lands in the opt-in
# `prd` tier (TIER_TOKENS["prd"] 3919 -> 3959) and CORE_TOKENS does not move. Headroom 1 —
# the same headroom GRPH-3299 itself landed with on main; the next addition does the arithmetic.
# 21247 -> 21301, and CEILING 21248 -> 21302 with it (GRPH-3263, P156 "Exact versions"):
# `get_prd` gains `specs` — one outputSchema field and one clause naming the exact spec
# versions a PRD's approvals relied on and produced, the live version and how many majors
# behind. Removing the field and the clause measures 21247 again, under the old ceiling,
# so the raise is the CONTRACT (a builder cannot rely on a version it cannot read), not
# verbosity. `get_prd` is core — every key working a PRD reads it — so CORE_TOKENS moves
# 9834 -> 9889 with it; no tier moves. Headroom 1; the next addition does the arithmetic.
MEASURED_TOKENS = 21492  # GRPH-3674: -7, put_contract proposes into the negotiation and its description is shorter; was 21499. GRPH-3475: record_spec_review gains `prd_id`, `verdicts` and `tests_passed` for the reviewer's final check (+53, misc tier), paid by trimming close_prd, create_prd and request_rebaseline (-67, prd tier); close_prd takes no rule decision, a person decides those; was 21513. Headroom 16. GRPH-3696: bench gains add_study, get_study, list_studies; paid by trimming bench and retire_wave descriptions; was 21514. GRPH-3467: +213, `record_spec_review`, the spec reviewer's one write (misc tier, so CORE_TOKENS does not move); was 21301. Headroom 1. GRPH-3485: +5, the item `kind` enum gains `performance` (+7), partly paid by a shorter update_item description; was 21296. GRPH-3535: +3, report_utilization says a PRD-limited key must pass `wave`, paid by trimming its description; was 21293. GRPH-3276: get_document names stack@1.0, paid by trimming its description; was 21291. GRPH-3345: -10, create_item issue + recommended fields, paid by trimmed descriptions; was 21301. GRPH-3263: +54, get_prd gains `specs` (output field and one clause); was 21247. GRPH-3269: +41, put_document gains `accept`, `accepted_by` and `commit`; was 21206. GRPH-3299: +11, put_document says body is required, the no-edit link path (send current text) and that unlink takes no body, paid by trimming its own description; was 21195. GRPH-3293: +17, put_document gains `unlink` and `body` leaves required; was 21178. GRPH-3261: +6, put_document gains `base` (schema and prose) and the system-spec lifecycle description; was 21172. GRPH-3280: get_document gains slug stack, paid by trimming its description; was 21171. GRPH-3257: put_document gains system_spec and slug, paid by trimming its description; was 21177. GRPH-3159: +8, record_scan category enum gains secrets/inventory/config/branch_protection, paid partly by trimming its description; was 21169. GRPH-3156: +1, recommend_ruling gains `purpose_conflict`, paid by trimming its own description; was 21168. GRPH-3113: -5, search_items also matches a question subject; its description trimmed; was 21173. GRPH-3123: +10, report_graphban_issue gains `component` (grph/gbc/gbr) paid partly by trimming its own description and `detail`; was 21163. GRPH-3108: -5, create_item question_kind + subject paid by trimming setup_project; was 21168. P75 S1: +170 for answer_wait (ceiling 17775). GRPH-1650's
# create_item `agent_id` is fleet-only (_FLEET_ONLY_ARGS), so it costs this manifest nothing.
# 14187 -> 14199. `heartbeat` gains `status` and `files` (PRD-34 D5) — every agent reports what
# it is doing, so this is core by nature and cannot be gated to a key class. Paid by trimming
# heartbeat's own descriptions to the bone; caps live in `fleet.report_status`, not the schema.
# 14185 -> 14187. `decompose_prd` names the approved gate (GRPH-654); paid inside the
# sentence, not by raising the ceiling.


def _mint(client, auth, scopes):
    return client.post(
        "/api/api-keys", json={"name": "fp", "scopes": scopes}, headers=auth
    ).json()["plaintext"]


def _rpc(client, key, method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/api/mcp", json=body, headers={"X-API-Key": key}).json()


def _list(client, key):
    return [t["name"] for t in _rpc(client, key, "tools/list")["result"]["tools"]]


def _call(client, key, tool, arguments):
    return _rpc(client, key, "tools/call",
               {"name": tool, "arguments": arguments})["result"]["structuredContent"]


# ---- Win #1: scope-gated manifest --------------------------------------------
def test_read_only_key_sees_only_read_tools(client, auth):
    """A key without the `write` scope can't call a mutation, so it shouldn't be
    shipped 16 write-tool schemas it would only get Forbidden on.

    A SUBSET rather than equality since GRPH-571: tiering runs after the scope gate, so a
    plain read-only key also loses the read tools that live in a tier (`get_prd`,
    `prd_coverage`, `learning_loop`, `setup_project`, `generate_digest`, `list_projects`).
    The claim that matters is unchanged and is the second half — no write tool is shipped to
    a key that cannot call one. `test_tool_tiers.test_the_scope_gate_still_runs_first` pins
    the composition from the other direction: every tier granted, still no write tools.
    """
    names = _list(client, _mint(client, auth, ["read"]))
    assert set(names) <= set(_READ_ONLY)
    assert names, "the scope gate cannot be shipping an empty manifest"
    for write_tool in ("create_item", "update_item", "add_memory", "describe_code"):
        assert write_tool not in names


def test_a_write_key_with_every_tier_sees_the_full_manifest(client, auth):
    """The worst case is unchanged by tiering, which is what makes it safe to deploy: a key
    that asks for everything gets exactly what it got before."""
    key = client.post("/api/api-keys",
                      json={"name": "fp", "scopes": ["read", "write"],
                            "tool_tiers": list(tool_tiers.TIERS)},
                      headers=auth).json()["plaintext"]
    names = _list(client, key)
    assert set(names) == {t["name"] for t in TOOLS}
    assert len(names) == len(TOOLS)


def test_a_write_key_without_tiers_sees_core(client, auth):
    """And the DEFAULT case is the one that changed. Pinned here as well as in
    `test_tool_tiers.py` because this is the file an author reads to answer "what does a
    normal key cost", and the answer moved."""
    names = _list(client, _mint(client, auth, ["read", "write"]))
    assert set(names) == set(tool_tiers.CORE_TOOLS)
    assert len(names) < len(TOOLS)


def test_get_context_tool_count_matches_the_scoped_manifest(client, auth):
    """The count get_context reports is what THIS key can call — not the server total —
    so it agrees with the manifest the agent actually received."""
    read_key = _mint(client, auth, ["read"])
    assert (_call(client, read_key, "get_context", {})["tool_count"]
            == len(_list(client, read_key)))
    write_key = _mint(client, auth, ["read", "write"])
    assert (_call(client, write_key, "get_context", {})["tool_count"]
            == len(_list(client, write_key)))
    # Compared against the manifest the key was actually SENT rather than against a constant.
    # Before GRPH-571 the two happened to coincide for a write key; asserting `len(TOOLS)`
    # would now pass only by accident of the default tier set, and would go on passing if
    # `tool_count` stopped consulting the tier filter at all.
    assert len(_list(client, write_key)) < len(TOOLS), "premise: a plain key is tiered down"


# ---- Win #2: lean list rows, opt-in verbosity --------------------------------
def _seed_item(client, key):
    return _call(client, key, "create_item", {
        "title": "footprint fixture item",
        "touchpoints": ["backend/app/mcp_server.py"],
        "tags": ["footprint"],
        "effort": 3,
    })["id"]


def test_search_items_is_lean_by_default(client, auth):
    key = _mint(client, auth, ["read", "write"])
    _seed_item(client, key)
    page = _call(client, key, "search_items", {"query": "footprint fixture"})
    assert page["results"], "fixture item should be found"
    row = page["results"][0]
    assert set(row) == {"id", "title", "status", "version"}
    # the fat fields are absent by default
    for fat in ("touchpoints", "assignee", "claimed_by", "prd_id", "fidelity", "effort"):
        assert fat not in row


def test_search_items_full_opts_back_in(client, auth):
    key = _mint(client, auth, ["read", "write"])
    _seed_item(client, key)
    page = _call(client, key, "search_items", {"query": "footprint fixture", "fields": "full"})
    row = page["results"][0]
    assert row["touchpoints"] == ["backend/app/mcp_server.py"]
    assert "fidelity" in row and "effort" in row


def test_get_backlog_lean_keeps_the_ranking_signal(client, auth):
    """The prioritization fields are the reason to call get_backlog, so lean drops the
    fat item fields but never ready/score."""
    key = _mint(client, auth, ["read", "write"])
    _seed_item(client, key)
    page = _call(client, key, "get_backlog", {})
    assert page["results"], "backlog should not be empty after seeding"
    row = page["results"][0]
    assert {"id", "title", "status", "ready", "score"} <= set(row)
    assert "touchpoints" not in row  # fat field stays opt-in
    full = _call(client, key, "get_backlog", {"fields": "full"})["results"][0]
    assert "touchpoints" in full and "score" in full


def test_bad_fields_value_is_a_validation_error(client, auth):
    key = _mint(client, auth, ["read"])
    res = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "search_items", "arguments": {"fields": "verbose"}}},
        headers={"X-API-Key": key},
    ).json()["result"]
    assert res["isError"] is True
    assert res["structuredContent"]["error"]["code"] == "validation"


# ---- regression guard: the manifest can't quietly bloat again ----------------
def test_manifest_stays_within_token_budget():
    """A ceiling, not an exact size — new tools are fine, unbounded prose is not.
    Measured ~7.4k tokens for the full manifest at the time of AL-78.

    Raised 9000 -> 9500 in AL-299, deliberately and with the numbers checked rather than
    as a reflex when it went red. PRD-14/15 added four tools (publish_memory,
    reject_memory, create_project, answer_grill) totalling ~3.7k chars; without them the
    manifest measures ~8.1k tokens, comfortably under the old ceiling. So the growth is
    tool COUNT, which this guard explicitly permits, not the verbosity it exists to
    catch.

    Prose was addressed first: ~740 chars came out of the four new descriptions and the
    shared effort/touchpoint strings before the ceiling moved at all. If this fires
    again, trim before raising — and check the same way, by subtracting whatever tools
    are new since the last bump.

    Raised 9500 -> 10500 in GRPH-254, by that same procedure. PRD-12's agent surface adds
    four tools (prd_acceptance, request_rebaseline, submit_verdict, close_prd) totalling
    ~3.9k chars; subtract them and the manifest measures ~9.0k tokens, comfortably under
    the old ceiling. They average 987 chars against 1001 for the existing 36, so this is
    tool COUNT again rather than the verbosity the guard exists to catch — and the count
    was already held down deliberately, since the eight acceptance READS share one tool
    behind a `view` argument instead of claiming eight names.

    ~1.0k chars came out of those four descriptions before the ceiling moved. The new
    headroom (~476 tokens) is the same slack the 9500 ceiling had before this change, so
    the guard stays as tight as it was rather than being loosened.

    Raised 10500 -> 11500 in GRPH-332, by the same procedure. PRD-17 D1 adds two tools
    (register_agent, fleet_status); subtract them and the manifest measures ~10474 tokens.
    Prose came out first and the numbers say it worked: the two started at 1240 chars each
    against a 995 average and were cut to 891, so they are now LEANER than the mean and the
    growth is tool COUNT, which this guard permits, rather than the verbosity it exists to
    catch.

    Worth recording what the measurement also showed: at the 10500 ceiling the surface had
    only ~26 tokens of headroom left, so tools had been added since GRPH-254 without anyone
    re-running this arithmetic. The new ~579 tokens restores roughly the slack the previous
    two bumps left, rather than buying room for another unchecked run of growth.

    Raised 11500 -> 12500 in GRPH-334, same procedure: D3 adds three tools (claim_review,
    sign_off, bounce); without them the manifest measures ~10921 tokens. Prose came out first
    and they now average 965 chars against 990 for the existing 44, so once again the growth
    is COUNT.

    **But this is the second raise for one PRD, and that is the interesting number.** PRD-17
    adds five tools in total and has moved this ceiling twice. The guard is doing its job by
    making that visible: the manifest is approaching the size where trimming it per ACTIVE
    ROLE stops being the "later nicety" PRD-17 D-b calls it. A worker never needs the three
    reviewer tools in its manifest, and a reviewer never needs `claim_next` — that is roughly
    a third of the fleet surface each agent is paying for and cannot use.

    So if this fires a third time, the answer is probably not a fourth raise. It is the
    role-gated manifest, which needs SSE on /api/mcp first (PRD-17 lists that as a non-goal
    precisely because it is a transport change, not a tweak).

    **Built in GRPH-337 follow-up, and the SSE caveat turned out to be half right.** Trimming
    per ACTIVE role does need a push channel — a role changes under a live connection and
    `tools/list` was fetched once at connect. But trimming per the KEY's eligible roles is
    static: a credential's ceiling is fixed at mint, so the manifest it is shipped can never
    go stale. That is also what D-b literally prescribes. A single-role fleet key now sees
    16-19% fewer tokens (see `test_mcp_role_manifest.py`), which is the whole fleet case since
    every key the Fleet view mints is single-role.

    This ceiling is unchanged and still measures the FULL manifest, deliberately: it is the
    worst case an unrestricted key pays, and role gating must not become an excuse to let that
    grow unwatched.

    Raised 12500 -> 12600 in GRPH-369, by the same procedure and for a smaller reason than any
    previous bump: PRD-19 adds NO tool, only `enrolment_code` on `register_agent` — 137 chars,
    which is ~34 tokens and exactly the overshoot. Prose was trimmed twice first (the tool
    description and the parameter text) before the ceiling moved, and the remainder cannot come
    out without losing what an agent needs to know. Minimal on purpose: E7 adds
    `mint_enrolment` and should have to justify its own raise rather than spend headroom voted
    for something else.

    **PRD-19 undermines the optimisation this guard was pointing at, and that is worth stating
    here rather than discovering later.** The role-gated manifest trims per the KEY's eligible
    roles — which works because the Fleet view mints single-role credentials. Under enrolment
    the recommended setup is ONE UNRESTRICTED credential for every agent, with the role granted
    per session; so the key's ceiling is `all three`, nothing trims, and every agent pays this
    full manifest again. Trimming per enrolment would work but the enrolment is not known until
    `register_agent` has run, which is the SSE problem D-b called a non-goal. So the next time
    this fires, the honest options are a real prose pass or that transport change — not another
    raise.

    Raised 12600 -> 12800 in GRPH-374, and this one IS the case the guard permits. PRD-19 E7
    adds `mint_enrolment` — one tool, ~211 tokens after trimming its description and dropping a
    redundant parameter doc. Subtract it and the manifest measures ~12534, under the previous
    ceiling: the growth is tool COUNT, which this test explicitly allows, not the verbosity it
    exists to catch. Checked by the same subtraction every earlier bump used.

    The note above still stands and is now the live problem rather than a warning: under
    enrolment every agent holds an UNRESTRICTED credential, so the role-gated manifest trims
    nothing and this full number is what everyone pays. The next raise should be argued
    against a real prose pass or per-enrolment trimming, not granted.

    Raised 12800 -> 13100 in GRPH-391, and the paragraph above said not to. Here is the
    argument, since it is owed.

    PRD-20 D8 adds `graph_query` — one tool, ~291 tokens after two trims (the description lost
    a third of its words, and every parameter doc that only restated its own name was dropped).
    Subtract it and the manifest measures ~12793: under the previous ceiling, so by the same
    subtraction every earlier bump used, this is growth in tool COUNT, which this guard
    explicitly permits.

    **The prose pass was attempted first and is the wrong instrument here, which is the
    finding.** Freeing 1164 chars from existing entries means the two largest, `update_item`
    (2594 chars) and `create_item` (2106) — and NEITHER is verbose prose. Their descriptions are
    77 and 76 chars; the bulk is per-parameter documentation on the two tools every agent uses
    most. Cutting a quarter of that buys ~290 tokens by making the most-used write surface
    harder to call correctly. That is not the bloat this guard exists to catch, and trading
    agent correctness for manifest size is a bad trade at any exchange rate.

    **The ceiling is set to 13100 deliberately: ~16 tokens of headroom.** The 12800 ceiling had
    7, which is how a tool got added without anyone re-running this arithmetic. Leaving it
    equally tight means the next tool argues its own case rather than spending slack voted for
    something else — the discipline GRPH-369 applied.

    The structural fix is filed rather than restated: progressive disclosure / tiered tool
    exposure (GRPH-48, GRPH-146) is what makes this number stop mattering. Every bump since
    GRPH-254 has said some version of "the next one should be the real fix"; the honest reading
    is that this guard cannot force that work, only make its absence visible — and it has,
    five times now.

Raised 12800 -> 13100 in GRPH-398, and PER-ENROLMENT TRIMMING IS THE ARGUMENT the note
    above demanded — it shipped rather than being deferred again. E9a/E9b bind the MCP session
    to the agent and narrow `tools/list` to its role afterwards: a worker carries 43 tools, a
    reviewer 42, against 52 here. This number is now the CONNECT-TIME worst case rather than
    what every agent pays on every turn.

    Two caveats kept deliberately, because they are the ones that would make this raise a
    mistake:

    - **The saving only lands if the client re-fetches after registering.** ANSWERED on
      2026-08-20: Grok Build shell does, within 20 seconds, unprompted. Cursor cannot — it
      multiplexes every agent onto one connection, so nothing narrows there and this full
      number is what each of its agents pays per turn.
    - What this raise buys is ~40 tokens of `register_agent` description naming
      `tools_off_limits`. That exists so an agent learns its boundary by being TOLD rather
      than by being refused three times, which is how `quarantine` decides an agent has
      stopped listening. Cutting it to save 40 tokens would trade a wave's worth of agent
      for a rounding error.

    The probe that settled this has been RETIRED — it had one question and got an answer, and
    an instrument left running past its question is just a cost. The ceiling stands on the
    measurement rather than on the instrument.

    **MEASURED 2026-08-20: the probe is not empty, and the ceiling stands.** Grok Build shell
    re-fetched `tools/list` within 20 seconds of registering, unprompted, and took the narrowed
    manifest — 43 tools for the worker, 42 for the reviewer, against the number below. The
    saving is collected, so the raise was not granted on a promise.

    Collected for ONE-CONNECTION-PER-AGENT clients only. Cursor multiplexes every agent over a
    single connection — three agents on one session id on the first wave — so a `tools/list`
    there cannot be attributed to an agent and is answered with this full number. For those
    clients this ceiling is what every agent pays PER TURN, which is the argument for keeping it
    tight rather than treating the slack as headroom to spend.

    **Both of the paragraphs above raised 12800 -> 13100, independently, and neither could see
    the other.** GRPH-391 (PRD-20's `graph_query`) and GRPH-398 (PRD-19's session-scoped
    manifest) were in flight on separate branches, each ran this arithmetic correctly for its
    own change, and each picked the same number. Merged, the manifest measures ~13118 — over
    the ceiling both of them set.

    Raised 13100 -> 13150 on the merge, and the number is the least interesting part of this
    entry. The interesting part is that **a ceiling cannot serialise two branches**. Each raise
    was individually justified by the procedure this docstring prescribes; the procedure has no
    step for "someone else is also spending this". That is not a reason to distrust the guard —
    it caught the collision at merge time, which is when it could still be fixed cheaply — but
    it is the clearest argument yet that the ceiling is the wrong instrument for a repo with
    concurrent fleets, and that GRPH-48 / GRPH-146 (progressive disclosure, tiered exposure) is
    the fix rather than a sixth raise.

    Kept at ~32 tokens of headroom, in line with the ~7 and ~16 the last two left, so the next
    tool argues its own case rather than spending slack voted for something else.

    Raised 13150 -> 13410 in GRPH-460, and this is the sixth. The paragraph above asked for
    it not to be granted, so here is the argument, and the parts of it that are weak.

    PRD-22 §6: a planner can mint a seat and cannot retire it — "it fails in the direction
    that costs money: a fleet that can grow and not shrink". The service layer shipped and
    was tested in GRPH-451; only the agent-facing surface was missing, so nothing could
    reach it. Deferring it once was deliberate (GRPH-460 was filed blocked); shipping it
    now was an explicit decision after the alternatives were costed.

    The growth is 239 tokens in two parts, and they are not the same kind:

    - `retire_wave`, one new tool, 214 tokens. This is the growth in tool COUNT the guard
      explicitly permits. Subtract it and the manifest is 13164.
    - 24 tokens on `fleet_status`: one input property, one output field, and eight words.
      That is a new CAPABILITY folded into an existing tool rather than given its own —
      chosen precisely because it is cheaper than a `list_enrolments` tool would have been
      (~250 tokens), and because the roster's second question has always been "what became
      of the one I sent". It is not prose.

    **The 24 is why the subtraction argument does not clear on its own**, and pretending
    otherwise would be the dishonest version of this bump. 13164 is 14 over the old ceiling.

    A prose pass was attempted first and there is nothing left: a scan for parameter
    descriptions whose content words are a subset of their own field name returns ZERO
    across all 54 tools. The easy slack the earlier passes are described as harvesting was
    genuinely harvested. What remains is the structural duplication measured in GRPH-451 —
    outputSchema is 26% of the manifest and six tools carry an identical 654-char item
    shape, already minimal, with nowhere in a flat `tools` list to share a definition.

    **Who pays, measured rather than assumed** (the docstring above was stale about this;
    E9b's session-role narrowing changed it):

        full (unregistered / all-in-one)   13399   55 tools
        session role = planner             11563   48 tools   retire_wave visible
        session role = worker              10757   44 tools   not visible
        session role = reviewer            10852   44 tools   not visible

    `retire_wave` is planner-gated, so a worker or reviewer in a fleet pays 24 tokens of
    this, not 239. The full number is what an all-in-one agent pays — the solo-developer
    default — which is the awkward part of the trade and is stated rather than buried.

    The structural fix is still GRPH-48/146 and this raise does not substitute for it.

    LOWERED 14000 -> 13600 on 2026-08-26 (GRPH-48) — the raise directly above is GIVEN BACK.
    That is the direction this number is supposed to move and, across five arguments, never
    once had.

    The slack came from somewhere the ceiling had never looked. This docstring says a prose
    pass "was attempted first and there is nothing left", and that was true — but it then
    reaches straight for outputSchema (26%) and skips annotations (11%). ~394 tokens were
    hints repeating a value the MCP spec already defines as the default, and the spec is
    explicit that an ABSENT field means exactly that default. So those bytes told every
    client something it already knew, once per tool, 55 times.

    The arithmetic against the raise above, which is why it is written here rather than in a
    commit message. `get_prd` costs 163; the trim returns 394. Measured with both landed:
    **13399 across 55 tools**, where that same manifest untrimmed would be ~13793 — 193 over
    the old 13600, which is precisely why GRPH-519 had to raise at all. The read that makes
    `update_prd` survivable is paid for, and 13600 still leaves ~201 of headroom, near the
    ~218 that raise was aiming at.

    (That last sentence was true when written and stopped being true without anyone
    noticing — the headroom was ~21 by the time GRPH-541 measured it. It is kept as the
    dated claim it was, and `MEASURED_TOKENS` at the top of this file now carries the
    current one, because a number in prose cannot fail.)

    Not taken: the spec also says `destructiveHint` and `idempotentHint` are meaningful
    only when `readOnlyHint == false`, worth another ~238 tokens across the read-only tools.
    That trim is lossless only for a client that honours the conditional, and 238 tokens do
    not buy a behaviour that depends on how carefully somebody else read the spec.

    What this does NOT fix is the pattern the raise above names — tools added without anyone
    re-running the arithmetic, three times now. A one-off 394 buys time, not a habit. And
    GRPH-48's own finding is that no structural fix is available on this side: MCP requires
    `inputSchema` on every `tools/list` entry, has no detail level and no lazy schema, and
    explicitly assigns progressive discovery to the CLIENT. Scope and role gating are the
    only real levers, and the table below is what they buy.

    RAISED 13410 -> 13600 on 2026-08-22 (GRPH-474), and the reason matters more than the
    number. This is not prose creep, which is what the ceiling exists to catch — it is 178
    tokens of CONTRACT: eight tools that read the dispatcher's resolved project while
    advertising no `project_id`, so an agent could not pass what it could not see. A ceiling
    that blocks a schema from telling the truth is measuring the wrong thing.

    Measured per role, because the full manifest is a worst case nobody in a fleet receives:
    worker 44 tools / ~10.8k, reviewer 44 / ~10.9k, planner 48 / ~11.6k. 13.4k is what an
    all-in-one or an unregistered session pays — still the worst case nobody in a fleet
    receives, and still the solo-developer default, which is the awkward part of the trade
    and is stated rather than buried.

    RAISED 13600 -> 14000 on 2026-08-26 (GRPH-519), and the first thing to record is that the
    "43 of headroom" above had become ONE. Measured on `main` immediately before this change:
    13599 against a 13600 ceiling. Tools were added after GRPH-474 without anyone re-running
    the arithmetic — the third time this docstring has had to say that about itself, and the
    reason the number is written down here each time rather than only in a commit message.

    A ceiling with one token of slack is not a budget, it is a tripwire that fires on whoever
    happens to add the next tool regardless of what it costs. It caught `get_prd` at 163
    tokens; it would equally have caught a four-token one.

    What the 163 buys: an agent could not READ a PRD body. `update_prd` replaces the body
    whole, so the only route to absorbing a grill's own answers was to rewrite the document
    from memory — the GRPH-515 defect with no guard in front of it. A ceiling that blocks the
    read which makes an existing write survivable is measuring the wrong thing, the same
    argument GRPH-474 made about schemas that could not tell the truth.

    `get_prd` is UNGATED, so every role pays the 163 — that is the honest worst case and it is
    stated rather than buried. 14000 leaves ~218 of headroom, roughly what the previous raise
    intended before it eroded. The structural fix is still GRPH-48/146.

    (Superseded hours later by GRPH-48, which found the 394 that pays for this tool and put
    the ceiling back to 13600. The reasoning above is kept rather than rewritten: the raise
    was correct when it was made — a ceiling that blocks the read which makes an existing
    write survivable is measuring the wrong thing — and that does not stop being true
    because the money later turned up elsewhere.)"""
    full_chars = len(json.dumps({"tools": TOOLS}))
    read_chars = len(json.dumps({"tools": [t for t in TOOLS if t["name"] in _READ_ONLY]}))
    assert full_chars // 4 < CEILING, f"full manifest ~{full_chars // 4} tokens — trim descriptions"
    # scope-gating must keep buying its ~half-off for read keys
    assert read_chars < full_chars * 0.55


def test_the_recorded_manifest_size_is_the_real_one():
    """The stated headroom has to be true, not merely once-true (GRPH-547).

    The ceiling test above answers "is there still room" and nothing answers "how much" —
    so the figure an author reads to plan by lived only in prose, and drifted ~180 tokens
    without anything noticing. A ceiling with 8 tokens left and a note claiming 201 is worse
    than no note: it invites exactly the change that will fail.

    Failing here is not a problem to work around. It means the manifest moved, and the
    correct response is to read the number in the message, decide whether the cost is worth
    it, and record it. That IS the arithmetic being re-run.
    """
    measured = len(json.dumps({"tools": TOOLS})) // 4

    room = CEILING - measured
    where = (f"that leaves {room} of headroom under the {CEILING} ceiling" if room > 0
             else f"that is {abs(room)} tokens OVER the {CEILING} ceiling")
    assert measured == MEASURED_TOKENS, (
        f"the manifest is {measured} tokens; MEASURED_TOKENS says {MEASURED_TOKENS}. "
        f"Set it to {measured} — {where}"
        + ("." if room >= 50 else
           ". There is effectively no room left, so what you are adding should probably be "
           "gated to the keys that can use it rather than carried by every agent — "
           "`_with_attestation` in mcp_server is the shape, and it is why GRPH-541 added "
           "three fields for nothing.")
    )


def _session_manifest(client, auth, role):
    """(full, narrowed) manifests for a fresh core-tier key: the credential's own, and the
    same connection's after registering on a seat of `role`."""
    proj = client.post("/api/projects", json={"name": f"FootprintSession-{role}"},
                       headers=auth).json()["id"]
    plaintext = client.post("/api/api-keys", json={"name": "fleet", "project_id": proj},
                            headers=auth).json()["plaintext"]
    seat = client.post("/api/fleet/seats",
                       json={"project_id": proj, "roles": [role], "wave": "w1"},
                       headers=auth).json()["seats"][0]["code"]
    sid = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                        "params": {}},
                      headers={"X-API-Key": plaintext}).headers["mcp-session-id"]
    full = _rpc(client, plaintext, "tools/list")["result"]["tools"]
    client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                  "params": {"name": "register_agent",
                                             "arguments": {"label": "R",
                                                           "enrolment_code": seat}}},
                headers={"X-API-Key": plaintext, "Mcp-Session-Id": sid})
    narrowed = client.post("/api/mcp",
                           json={"jsonrpc": "2.0", "id": 3, "method": "tools/list",
                                 "params": {}},
                           headers={"X-API-Key": plaintext, "Mcp-Session-Id": sid},
                           ).json()["result"]["tools"]
    return full, narrowed


def test_a_worker_session_narrows_nothing_a_core_key_had_not_already(client, auth):
    """PRD-39 §8 predicted this and S3 made it true: role narrowing removes only role-GATED
    tools, and on a core-tier key the planner's are already tiered away, so the only gated
    tools left were the worker's and the reviewer's — which are all the worker's now. A
    registered worker's session manifest is therefore its credential's manifest, exactly.

    Asserted as `== 0` on purpose. Before S3 this test measured "a registered REVIEWER
    carries less", and the number it produced was the three worker-only claim tools it did
    not carry. That saving is gone because the role is gone, and a test that quietly
    accepted `>= 0` would be reporting the mechanism as intact when it is idle.
    """
    full, narrowed = _session_manifest(client, auth, "worker")
    saved = len(json.dumps(full)) - len(json.dumps(narrowed))
    assert saved == 0, (
        f"a worker session saved {saved} chars on a core-tier key — some tool is gated to "
        f"a role other than worker/planner, and PRD-39 S3 says there is no such role")


def test_a_planner_session_still_narrows(client, auth):
    """The E9 mechanism is not gone with the reviewer: a planner never claims and never
    signs off, so its session drops those worker-gated tools. GRPH-1472 gives it
    `bounce`, so a red review can go back to its author without a reviewer. Floor, not
    a figure — the manifest grows."""
    full, narrowed = _session_manifest(client, auth, "planner")
    saved = len(json.dumps(full)) - len(json.dumps(narrowed))
    assert saved > 0, "a planner session narrowed nothing — the E9 mechanism is idle"
    assert len(json.dumps(narrowed)) < len(json.dumps(full))
    names = {t["name"] for t in narrowed}
    assert "bounce" in names
    assert not names & {"claim_next", "claim_cluster", "next_cluster", "claim_review",
                        "sign_off"}, names

def _dispatch_blocks() -> dict[str, str]:
    """Each tool's handler, from its `def tool_x(` to the end of that function."""
    import pathlib
    import re

    src = (pathlib.Path(__file__).resolve().parent.parent
           / "app" / "mcp_server.py").read_text(encoding="utf-8")
    blocks = {m.group(1): m.group(0)
              for m in re.finditer(r"^def tool_(\w+)\(.*\n(?:(?:[ \t].*)?\n)*", src, re.M)}
    from app import mcp_server as m

    assert set(blocks) == set(m.TOOL_HANDLERS), "a handler this test cannot read"
    return blocks


def test_a_tool_that_reads_the_resolved_project_declares_it():
    """The manifest IS the contract: `tools/list` is the only thing an agent can read.

    Eight tools used the dispatcher's `pid` while advertising no `project_id`, because the
    manifest was driven by `_PROJECT_SCOPED` — a set that answers a DIFFERENT question
    ("cannot run without a project") and was doing double duty (GRPH-474). Seven of them
    choose what to act on by project, so an agent on a multi-project key silently got
    `allowed[0]`.

    Derived from the SOURCE rather than from a list, so the next tool to start reading `pid`
    fails here instead of shipping undiscoverable. A list would have to be updated by the
    same person who forgot to declare the parameter.
    """
    import re

    blocks = _dispatch_blocks()
    from app import mcp_server as m

    offenders = []
    for tool in m.TOOLS:
        name = tool["name"]
        body = blocks.get(name, "")
        if not re.search(r"\bpid\b", body):
            continue
        if "project_id" not in tool["inputSchema"].get("properties", {}):
            offenders.append(name)

    assert not offenders, (
        f"{offenders} read the resolved project but do not advertise `project_id`. An agent "
        "cannot pass what the manifest does not declare, so these silently act on the key's "
        "default project. Add them to `_TAKES_PROJECT`."
    )


def test_the_two_project_sets_are_not_the_same_question():
    """`_PROJECT_SCOPED` (dispatch refuses without a project) is a subset of `_TAKES_PROJECT`
    (manifest advertises one). Collapsing them back into one name is what caused this."""
    from app import mcp_server as m

    assert m._PROJECT_SCOPED <= m._TAKES_PROJECT
    assert m._TAKES_PROJECT - m._PROJECT_SCOPED, (
        "the sets are identical again — the distinction that fixed GRPH-474 has been lost"
    )

# Graphban Cursor hooks (AL-214 / PRD-11 §D3)

`.cursor/hooks.json` wires Cursor's agent lifecycle to the Graphban loop — MCP
exposes the tools, hooks supply the *when*. All handlers are stdlib Python (no `jq`),
read the event JSON on stdin, and write a JSON decision on stdout.

| Hook | Handler | Effect |
| --- | --- | --- |
| `sessionStart`  | `gb_session_start.py`  | Injects the operating-loop primer as `additional_context` (+ a live `get_context` snapshot when `GRAPHBAN_MCP_URL`/`GRAPHBAN_API_KEY` are set). |
| `afterFileEdit` | `gb_after_file_edit.py`| **Warns** when an edited file is outside the claimed item's touchpoints. |
| `stop`          | `gb_stop.py`           | Best-effort `followup_message` nudging `update_item(review)` + `extract_lessons`. |
| `afterMCPExecution`, `postToolUseFailure` | `gb_stop.py` | Records a failed **Graphban** tool call for this turn. The next `stop` names the `graphban-report` skill and says the hook filed nothing. A failed command or test in the project being built, or another MCP server's tool, records nothing. The hook never posts. |

## Honest limits (why these hooks and not others)

- **`afterFileEdit` can't block.** It fires *after* the edit and Cursor exposes no
  `beforeFileEdit`, so lease enforcement here is a **warning**, not prevention. A
  blocking version needs either a future pre-edit hook or gating writes at
  `beforeMCPExecution`.
- **`stop` is unreliable in cloud.** As of v3.11 `stop`/`afterAgentResponse` may not
  fire in cloud agents. The durable loop driver is the `sessionStart` primer plus the
  sub-agent prompts in [`../agents/`](../agents/README.md) — the `stop` hook is a bonus.
- **Context injection lives at `sessionStart`, not `beforeSubmitPrompt`.**
  `beforeSubmitPrompt` can only allow/block; only `sessionStart` returns
  `additional_context`.

## The report pointer (GRPH-P87)

`gb_stop.py` keeps a small marker per conversation in the temp dir (override with
`GRAPHBAN_TOOL_FAILURE_FILE`) when a Graphban tool call failed. Every stop clears it; a marker
from an earlier turn (another `generation_id`) is dropped unread. The message only points at
the skill: the agent files with `graphban-report`, or not at all. The hook does not read what
the user wrote. Grok runs the same script on `PostToolUse` (matcher `graphban|agentledger`)
and `Stop`, where it answers `{"decision": "block", "reason": ...}` and stays quiet when
`stop_hook_active` is set. gbagent has no stop event, so `orient.py` appends the same message
to a failed Graphban call's result. Best-effort, like the rest of this hook.

It is fail-open in all three harnesses. A hook that raises (even an interrupt or an exit), or
gets input it cannot read — not JSON, not UTF-8, fields of the wrong shape — prints `{}` and
exits 0, so the turn goes on; a closed stdout is ignored. In gbagent a hook that raises or
cannot be loaded adds no note and the failed result reads as it would without the hook.

## The claim manifest

`gb_after_file_edit.py` reads the current claim from `GRAPHBAN_CLAIM_FILE`
(default `.cursor/graphban-claim.json`, git-ignored). Shape — see
[`../graphban-claim.example.json`](../graphban-claim.example.json):

```json
{ "item_id": "AL-123", "agent_id": "al-implementer", "touchpoints": ["backend/app/services/*"] }
```

No manifest, or no `touchpoints`, ⇒ the hook stays silent (fail-open). Writing this
file when an agent claims an item is the loop's job (a follow-up can have `claim_next`
emit it, or read the live claim over MCP).

## Environment

| Var | Used by | Purpose |
| --- | --- | --- |
| `GRAPHBAN_MCP_URL` + `GRAPHBAN_API_KEY` | `gb_session_start.py` | Optional live `get_context` enrichment (fail-open). |
| `GRAPHBAN_CLAIM_FILE` | `gb_after_file_edit.py` | Override the claim-manifest path. |

Handlers are covered by `backend/tests/test_cursor_hooks.py` (config validity, wiring,
and each handler's decision), so CI's backend job catches drift.

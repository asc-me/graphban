#!/usr/bin/env python3
"""Cursor `stop` hook — nudge the agent to close the Graphban loop, and point it at the
`graphban-report` skill after a Graphban tool call failed in the turn.

Two jobs, one script:

* **Record** (`afterMCPExecution` / `postToolUseFailure` in Cursor, `PostToolUse` in Grok):
  when a call to a *Graphban* tool failed, write a small marker for this conversation. A
  failed command or test in the project being built is not a Graphban tool and records
  nothing; a tool from another MCP server records nothing.
* **Stop** (`stop` in Cursor, `Stop` in Grok): when the marker names this turn, say that the
  `graphban-report` skill files Graphban bugs and feature requests and that this hook filed
  nothing. The marker is cleared at every stop. The hook never posts anything and never
  judges what the user wrote — a user describing a defect is the skill's business.

On Cursor's `completed` stop it also reminds the agent to move its claimed item to review.
`loop_limit` in hooks.json (and `stop_hook_active` in Grok) stops it from re-firing.

CAVEAT: `stop` / `afterAgentResponse` may not fire reliably in Cursor CLOUD agents as
of v3.11 — treat this as a best-effort nudge, not a guarantee. A harness that skips it still
files when the agent follows the skill. Fail-open: never raises, always prints JSON.

I/O: reads the event JSON on stdin; writes `{}`, `{"followup_message": "..."}` (Cursor) or
`{"decision": "block", "reason": "..."}` (Grok `Stop`).
"""
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

SKILL = "graphban-report"
SERVER_MARKS = ("graphban", "agentledger")
RECORD_EVENTS = ("aftermcpexecution", "posttoolusefailure", "posttooluse")
FAILURE_EVENTS = ("posttoolusefailure",)
REVIEW_NUDGE = ("If you completed a claimed item: update_item(status=\"review\") and run "
                "extract_lessons, then get_backlog for the next ready item.")


def report_message(tool=""):
    """The one message: it names the skill and says the hook filed nothing."""
    which = f" ({tool})" if tool else ""
    return (f"A Graphban tool call failed this turn{which}. This hook filed nothing. If "
            f"Graphban itself misbehaved or lacks something, use the {SKILL} skill to file a "
            "bug or feature request upstream; an error in the project you are building stays "
            "on that project's board.")


def _conversation(event):
    for key in ("conversation_id", "session_id"):
        if event.get(key):
            return str(event[key])
    return ""


def _turn(event):
    return str(event.get("generation_id") or "")


def marker_path(event):
    env = os.environ.get("GRAPHBAN_TOOL_FAILURE_FILE")
    if env:
        return Path(env)
    roots = event.get("workspace_roots") or []
    root = roots[0] if roots else (event.get("cwd") or os.getcwd())
    key = hashlib.sha256(f"{root}\0{_conversation(event)}".encode()).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"graphban-tool-failure-{key}.json"


def _marked(text):
    return any(mark in str(text or "").lower() for mark in SERVER_MARKS)


def is_graphban_tool(event):
    """True only when the tool or its server names Graphban — never for a shell command."""
    if _marked(event.get("tool_name")):
        return True
    for key in ("server", "server_name", "mcp_server", "url", "command"):
        if _marked(event.get(key)):
            return True
    url = os.environ.get("GRAPHBAN_MCP_URL") or os.environ.get("AGENTLEDGER_MCP_URL")
    return bool(url) and str(event.get("url") or "").rstrip("/") == url.rstrip("/")


def _parse(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return None
    return value if isinstance(value, dict) else None


def _is_error(result):
    result = _parse(result)
    if result is None:
        return False
    if result.get("isError") is True or result.get("is_error") is True or result.get("error"):
        return True
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and structured.get("error"):
        return True
    content = result.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
        inner = _parse(content[0].get("text"))
        return bool(inner and inner.get("error"))
    return False


def tool_failed(event):
    name = str(event.get("hook_event_name") or "").lower()
    if name in FAILURE_EVENTS or event.get("error_message"):
        return True
    for key in ("result_json", "tool_response", "tool_output"):
        if key in event and _is_error(event[key]):
            return True
    return False


def record(event):
    if is_graphban_tool(event) and tool_failed(event):
        marker = {"tool": str(event.get("tool_name") or ""), "turn": _turn(event)}
        marker_path(event).write_text(json.dumps(marker))
    return {}


def _take_marker(event):
    """Read and clear this conversation's marker; None unless it names this turn."""
    path = marker_path(event)
    try:
        marker = json.loads(path.read_text())
    except Exception:
        return None
    finally:
        try:
            path.unlink()
        except Exception:
            pass
    if not isinstance(marker, dict):
        return None
    turn = _turn(event)
    if turn and marker.get("turn") and marker["turn"] != turn:
        return None  # a failure from an earlier turn whose stop never fired
    return marker


def stop(event):
    marker = _take_marker(event)
    if str(event.get("hook_event_name") or "") == "Stop":  # Grok / Claude-style
        if event.get("stop_hook_active") or marker is None:
            return {}
        return {"decision": "block", "reason": report_message(marker.get("tool", ""))}
    status = event.get("status")
    if status == "aborted":
        return {}
    parts = []
    if marker is not None:
        parts.append(report_message(marker.get("tool", "")))
    if status == "completed":
        parts.append(REVIEW_NUDGE)
    return {"followup_message": "\n\n".join(parts)} if parts else {}


def handle(event):
    name = str(event.get("hook_event_name") or "").lower()
    if name in RECORD_EVENTS or (not name and "tool_name" in event):
        return record(event)
    return stop(event)


def main():
    """Fail-open: whatever the input or the handler does, print JSON and exit 0.

    A hook that raises (or is interrupted) or gets input it cannot read — not JSON, not
    UTF-8, not an object — answers `{}` so the turn goes on; a closed stdout is ignored.
    """
    try:
        event = json.loads(sys.stdin.read() or "{}")
        out = handle(event if isinstance(event, dict) else {})
        text = json.dumps(out)
    except BaseException:  # noqa: BLE001 — a nudge must never stop the turn
        text = "{}"
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except BaseException:  # noqa: BLE001 — nobody is reading; do not fail at shutdown either
        try:
            sys.stdout = open(os.devnull, "w")
        except BaseException:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

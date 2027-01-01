"""The one list of harnesses this fleet can start (GRPH-2760).

gbfleet owns it. `gban` reads `gbfleet harnesses --json` and ships a copy only for a
machine where gbfleet is not installed — and when the two disagree, this list wins,
because it is what starts the children. Each entry is one adapter: the name `resolve`
knows, the binary it looks up, the display name and vendor line a person reads, and
the commands they run to install it and sign in. A new adapter is on the machine
report once it is in this tuple. Nothing scans PATH for a binary the roster does not
name.

`vendor` here is the line on the card, not `Adapter.vendor`. That field is the company
spelling the ledger stores (`anthropic`, `xai`); this one is what the card prints
(`Anthropic`, `xAI`).

Install and sign-in are the vendor's command for macOS and Linux, the hosts the
adapters were measured on. Windows installers differ and are named in
`docs/fleet-adapters.md`. A harness with no vendor account says so in `sign_in`: an
empty string would read as a command nobody wrote down.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from . import __version__


@dataclass(frozen=True)
class Entry:
    name: str
    binary: str
    display_name: str
    vendor: str
    install: str
    sign_in: str


#: Adapter order is the adapter name, which is also the order `ADAPTERS` is built in.
#: `tests/test_harnesses.py` fails when a fleet adapter is missing from this tuple, or
#: when `cli/src/gban/harness_roster.json` is not this same list.
ROSTER: tuple[Entry, ...] = (
    Entry(
        "agy", "agy", "Antigravity", "Google",
        "curl -fsSL https://antigravity.google/cli/install.sh | bash",
        "agy",
    ),
    Entry(
        "claude", "claude", "Claude Code", "Anthropic",
        "curl -fsSL https://claude.ai/install.sh | bash",
        "run `claude` and type `/login`",
    ),
    Entry(
        "codex", "codex", "Codex", "OpenAI",
        "curl -fsSL https://chatgpt.com/codex/install.sh | sh",
        "codex login",
    ),
    Entry(
        "cursor-agent", "cursor-agent", "Cursor Agent", "Cursor",
        "curl https://cursor.com/install -fsS | bash",
        "cursor-agent login",
    ),
    Entry(
        "dsh", "dsh", "DeepSeek Harness", "DeepSeek",
        "npm install -g @deepseek-ai/dsh",
        "sign in with the DeepSeek Harness desktop app — this adapter uses that login",
    ),
    Entry(
        "gbagent", "gbagent", "gbagent", "Graphban",
        "uv tool install graphban-fleet",
        "none — local; a fleet seat is its credential",
    ),
    Entry(
        "grok", "grok", "Grok", "xAI",
        "curl -fsSL https://x.ai/cli/install.sh | bash",
        "grok login",
    ),
    Entry(
        "opencode", "opencode", "OpenCode", "OpenCode",
        "curl -fsSL https://opencode.ai/install | bash",
        "opencode auth login",
    ),
    Entry(
        "qwen-code", "qwen", "Qwen Code", "Alibaba",
        "curl -fsSL https://qwen-code-assets.oss-cn-hangzhou.aliyuncs.com/installation/install-qwen-standalone.sh | bash",
        "run `qwen`, then `/auth`",
    ),
)


def entries() -> list[dict]:
    """The roster as plain dicts, in roster order. The JSON command prints this."""
    return [asdict(e) for e in ROSTER]


def document() -> dict:
    """What `gbfleet harnesses --json` prints. `version` is this install's, so a report
    can say which gbfleet the list came from without a second `--version` call."""
    return {"source": "gbfleet", "version": __version__, "harnesses": entries()}


def render(*, as_json: bool) -> str:
    if as_json:
        return json.dumps(document(), indent=2)
    return "\n".join(
        f"{e.name}\t{e.binary}\t{e.display_name}\t{e.vendor}\t{e.install}\t{e.sign_in}"
        for e in ROSTER
    )

"""The PRD framing decompose carries onto an item is not the item's own text (GRPH-2220).

The fixture is GRPH-2185's description as decompose wrote it: a piece that edits cli/ files
only, followed by the `## Context from GRPH-P111` block. Two lines of that block refused all
23 items of the PRD — the Problem bullet naming the manifest formats the stack map does not
parse, and the Ecosystem order note naming them beside the env-file variants.
"""
from app.services import reach as reach_svc

PIECE = """\
Extend `cli/src/gban/scan.py` and `cli/tests/test_scan.py`. Fixture: `cli/tests/fixtures/yarn/`. \
Dependency audit is `osv-scanner` over yarn.lock. Workspaces declared in package.json are \
planned as components in the same way pnpm workspaces are. Dead code and complexity use the \
existing JS tools.

## Acceptance
- `gban scan --dry-run` on the `cli/tests/fixtures/yarn/` fixture plans osv-scanner, semgrep and \
lizard for its component, and names every category with no tool as not covered.
- With semgrep absent, static security for that component records `tool_missing`, not clean.
"""

PROBLEM_BULLET = (
    "- `gban stack map` does not read pom.xml, build.gradle, composer.json, *.csproj, "
    "Kubernetes manifests, Helm charts, Terraform, Procfile or serverless.yml."
)
ORDER_LINE = (
    "yarn, Go and Rust first; then Java and Kotlin; then Ruby, PHP and .NET. Stack-map infra "
    "(Kubernetes, Helm, Terraform, Procfile, serverless, uv workspaces, env example variants) "
    "does not wait on any ecosystem. Java and Kotlin are one tier: the JVM pieces share one "
    "priority. The order is set as item priority when the pieces are filed."
)

CONTEXT = f"""\
---

## Context from GRPH-P111 — Scan, stack map and code map cover the languages our users build in

Carried with the task on purpose: an item that has to fetch its parent to be actionable is the \
gap this fills. Framing sections only — the other implementable sections are their own items.

*Copied from GRPH-P111 at v1.1. A snapshot: if this item shows an intent hold, or the PRD has \
moved since, these are the old rules and the PRD is the source.*

### Problem

`gban scan`, `gban stack map` and `gban code map` were built around Graphban's own repo.

{PROBLEM_BULLET}

### Ecosystem order

<!-- framing -->

{ORDER_LINE}
"""


def test_the_carried_lines_fire_on_their_own():
    # The fixture is live: outside the carried block both lines are still read, so the
    # test below passes because of the skip, not because the rules went quiet.
    rules = {s["rule"] for s in reach_svc.signals(f"{PROBLEM_BULLET}\n{ORDER_LINE}\n")}
    assert rules == {"platform-command", "hosted-environment-variable"}


def test_carried_prd_context_does_not_refuse_a_cli_only_piece():
    assert reach_svc.signals(f"{PIECE}\n{CONTEXT}") == []


def test_own_text_telling_the_worker_to_apply_manifests_still_fires():
    own = "Apply the manifests with `kubectl apply -f deploy/` once the chart builds.\n"
    found = reach_svc.signals(f"{own}\n{PIECE}\n{CONTEXT}")
    assert [s["rule"] for s in found] == ["platform-command"]
    assert "kubectl apply" in found[0]["quote"]


def test_own_text_setting_a_hosted_variable_still_fires():
    own = "Set the environment variable SCAN_TOKEN on Railway before merging.\n"
    found = reach_svc.signals(f"{own}\n{PIECE}\n{CONTEXT}")
    assert "hosted-environment-variable" in {s["rule"] for s in found}
    assert all(s["quote"] == own.strip() for s in found)


def test_a_section_after_the_carried_block_is_read_again():
    # A gate's or design's block follows the context as its own `##` section.
    tail = "## Design\n\nThen run `vercel deploy --prod` to publish the preview.\n"
    found = reach_svc.signals(f"{PIECE}\n{CONTEXT}\n---\n\n{tail}")
    assert [s["rule"] for s in found][:1] == ["platform-command"]
    assert "vercel deploy" in found[0]["quote"]


def test_a_context_heading_without_a_prd_key_is_still_read():
    # Only the heading decompose writes opens the carried block; a hand-written one does not.
    text = f"## Context from the incident\n\n{PROBLEM_BULLET}\n"
    assert [s["rule"] for s in reach_svc.signals(text)] == ["platform-command"]

"""`gban flow`: where a project's build time went, for a period (GRPH-2986, P146).

It reads `GET /api/flow`, the route the Flow page reads, which calls the same service
(`flow.page`) as the MCP tool `get_flow`. Nothing is computed here: the numbers printed are
the server's, so the page, the tool and this verb cannot disagree. `--json` prints the
payload the tool returns — the page's, without the per-item `merged` table.

A value the server could not measure comes back null and is printed as "not measured",
never as 0.
"""
from __future__ import annotations

from urllib.parse import urlencode

#: Left out of the page's payload, as the MCP tool leaves it out (`mcp_server.FLOW_OMITTED`).
OMITTED = ("merged",)

#: The query parameters `GET /api/flow` takes besides `project_id`, in argparse dest order.
PARAMS = ("start", "end", "compare", "at", "label", "prd", "line", "kind")

NOT_MEASURED = "not measured"


def path(project: str, **params: str | None) -> str:
    """The `/api/flow` request for `project`; an empty or None parameter is not sent."""
    query = {"project_id": project}
    query.update({k: v for k, v in params.items() if k in PARAMS and v})
    return "/api/flow?" + urlencode(query)


def view(page: dict) -> dict:
    """The payload `--json` prints: the same keys the MCP tool returns."""
    return {k: v for k, v in page.items() if k not in OMITTED}


def _hours(value) -> str:
    return NOT_MEASURED if value is None else f"{value:g} h"


def _share(value) -> str:
    return NOT_MEASURED if value is None else f"{round(value * 100):d}%"


def _signed(value) -> str:
    return "n/a" if value is None else f"{value:+g}"


def render(page: dict, prog: str = "gban") -> str:
    """The human form. Every number is a field of `page`, printed as the server sent it."""
    head = page.get("headline") or {}
    lines = [f"{prog}: flow for {page.get('project_id')}, {page.get('start')} to {page.get('end')}"]
    filters = {k: v for k, v in (page.get("filters") or {}).items() if v}
    if filters:
        lines.append("     filtered by " + ", ".join(f"{k} {v}" for k, v in filters.items()))
    coverage = page.get("coverage") or {}
    if coverage and not coverage.get("measured", True):
        lines.append(f"     coverage: only measured from {coverage.get('measured_from')} "
                     f"({coverage.get('reason') or 'no record before'})")
    lines.append(f"     items merged {head.get('items_merged', 0)}  "
                 f"median {_hours(head.get('median_hours'))}  "
                 f"p90 {_hours(head.get('p90_hours'))}  "
                 f"never bounced {_share(head.get('no_bounce_share'))}")
    bar = page.get("stage_bar") or {}
    lines.append(f"     stages ({page.get('item_count', 0)} items, "
                 f"{_hours(bar.get('total_hours'))} in all):")
    for stage in sorted(bar.get("stages") or [], key=lambda s: -(s.get("hours") or 0)):
        lines.append(f"       {stage['stage'].replace('_', ' '):<20} {_hours(stage.get('hours')):>10}"
                     f"  {_share(stage.get('share')):>5}")
    ci = page.get("ci") or {}
    if ci:
        if ci.get("measured"):
            lines.append(f"     CI: {ci.get('runs', 0)} runs; {ci.get('label') or ''}".rstrip("; "))
        else:
            lines.append(f"     CI: {NOT_MEASURED}"
                         + (f" ({ci['reason']})" if ci.get("reason") else ""))
    findings = page.get("findings")
    if findings is None:
        held = page.get("findings_held") or {}
        lines.append(f"     findings: {held.get('reason') or NOT_MEASURED}")
    elif not findings:
        lines.append("     findings: none")
    else:
        lines.append("     findings:")
        for f in findings:
            items = f.get("items") or []
            lines.append(f"       {f.get('title')} — {_hours(f.get('hours'))}, "
                         f"{_share(f.get('share'))}")
            if items:
                lines.append(f"         items: {', '.join(items[:10])}"
                             + (f" and {len(items) - 10} more" if len(items) > 10 else ""))
            if f.get("try"):
                lines.append(f"         try: {f['try']}")
            if f.get("skill"):
                lines.append(f"         skill: {f['skill']}")
    slowest = page.get("slowest") or []
    if slowest:
        lines.append("     slowest:")
        for row in slowest:
            lines.append(f"       {row.get('item'):<12} {_hours(row.get('hours'))}")
    comparison = page.get("comparison")
    if comparison:
        base = comparison.get("baseline") or {}
        name = comparison.get("label") or comparison.get("mode")
        lines.append(f"     compared with {name}: {base.get('start')} to {base.get('end')}")
        for key, v in (comparison.get("values") or {}).items():
            cur = NOT_MEASURED if v.get("current") is None else f"{v['current']:g}"
            was = NOT_MEASURED if v.get("baseline") is None else f"{v['baseline']:g}"
            lines.append(f"       {key.replace('_', ' '):<16} {was:>12} -> {cur:<12} "
                         f"({_signed(v.get('difference'))})")
    return "\n".join(lines)

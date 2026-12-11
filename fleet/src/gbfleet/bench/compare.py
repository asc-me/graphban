"""Side-by-side comparison of two baseline runs (GRPH-P98 section 7). Pure: no I/O."""

from __future__ import annotations


class CompareRefused(Exception):
    """The two runs are not comparable."""


def find_run(results: list[dict], ref: str) -> dict:
    """The baseline record whose `run_id` or `id` is `ref`."""
    for r in results:
        if ref in (r.get("run_id"), r.get("id")):
            return r
    raise CompareRefused(f"no baseline run {ref!r}")


def suite_label(suite_id: object, suite_version: object) -> str:
    """`<suite_id> v<version>` (GRPH-2258). The box stores `suite_version` as
    `<suite id>@<version>`; that prefix is dropped and one `v` added, never `vv`."""
    parts = []
    for part in str(suite_version if suite_version is not None else "-").split("+"):
        ver = part.split("@", 1)[1] if "@" in part else part
        parts.append(ver[1:] if ver[:1] in ("v", "V") and ver[1:2].isdigit() else ver)
    return f"{suite_id} v{'+'.join(parts)}"


def _label(r: dict) -> str:
    return f"{r.get('vendor')}:{r.get('model')}@{r.get('binary_version') or '-'}"


def _status(r: dict) -> str:
    return r.get("status") or "full"


def _describe(r: dict) -> str:
    ref = r.get("run_id") or r.get("id")
    if _status(r) == "quick":
        return f"{ref} is a quick baseline"
    return f"{ref} is partial ({r.get('label') or 'incomplete'})"


def refuse_incomplete(results: list[dict], a: dict, b: dict) -> None:
    """Compare only complete full baselines (GRPH-2250). Read-only: names, never writes."""
    bad = [r for r in (a, b) if _status(r) != "full"]
    if not bad:
        return
    msg = "; ".join(_describe(r) for r in bad) + ": the results are incomplete, not a full baseline"
    pair = {(r.get("vendor"), r.get("model")) for r in bad}
    full = [r for r in results if _status(r) == "full" and (r.get("vendor"), r.get("model")) in pair]
    if full:
        msg += "; complete full baseline: " + ", ".join(str(r.get("run_id") or r.get("id")) for r in full)
    else:
        msg += "; no full baseline exists for this pair"
    raise CompareRefused(msg)


def compare(a: dict, b: dict) -> list[str]:
    """Lines comparing `a` with `b`, per task and per capability.

    Refuses when the suite id or suite version differ, naming both.
    """
    if (a.get("suite_id"), a.get("suite_version")) != (b.get("suite_id"), b.get("suite_version")):
        raise CompareRefused(
            f"suites differ: {suite_label(a.get('suite_id'), a.get('suite_version'))} vs "
            f"{suite_label(b.get('suite_id'), b.get('suite_version'))}; runs are comparable only on the "
            "same suite id and version")
    out = [f"suite {suite_label(a['suite_id'], a['suite_version'])}", f"A {_label(a)}", f"B {_label(b)}",
           "", "per task"]
    ta = {o["task_id"]: o["outcome"] for o in a.get("outcomes") or []}
    tb = {o["task_id"]: o["outcome"] for o in b.get("outcomes") or []}
    for tid in sorted(set(ta) | set(tb)):
        x, y = ta.get(tid, "-"), tb.get(tid, "-")
        out.append(f"  {tid}: {x} | {y}" + ("" if x == y else "  *"))
    out += ["", "per capability"]
    ra, rb = a.get("rollups") or {}, b.get("rollups") or {}

    def fmt(r: dict | None) -> str:
        return f"{r['green']}/{r['n']}" if r else "-"
    for cap in sorted(set(ra) | set(rb)):
        out.append(f"  {cap}: {fmt(ra.get(cap))} | {fmt(rb.get(cap))}")
    return out

"""The tier table: what `cheap` and `frontier` mean on THIS machine (PRD-36 D6, D16).

A parent that typed `tier: cheap` on a delegation cannot say which binary runs it — the
adapter is a property of the machine the supervisor runs on, not of the ledger. So the
operator names the mapping at launch, `--tier cheap=gbagent:qwen3.6:35b-a3b-coding-mtp-det
--tier frontier=claude:opus`, and `spawn(tier=...)` is `spawn(adapter, model)` looked up
here. The supervisor still chooses nothing: it carries what the operator named.

Immutable for the life of the process (D16). Changing a model is a restart, and every spawn
reply names the adapter and model that actually ran, so a stale table is visible on the
first child rather than discovered from a bill.
"""
from __future__ import annotations

from dataclasses import dataclass, field


class UnknownTier(ValueError):
    """`spawn(tier=...)` named a tier the operator did not map at launch."""


@dataclass(frozen=True)
class TierLane:
    adapter: str
    model: str = ""
    #: GRPH-2338: `--tier s=claude:fable@high`. Reaches the adapter as `Tuning.effort`.
    effort: str = ""

    def launch_kwargs(self) -> dict:
        """What `launch_for(adapter, model, **...)` takes so the effort is actually passed."""
        from .matrix import cell_launch
        return cell_launch(self.effort)


@dataclass(frozen=True)
class TierTable:
    lanes: dict[str, TierLane] = field(default_factory=dict)

    @classmethod
    def parse(cls, specs: list[str] | None) -> "TierTable":
        """`name=adapter[:model][@effort]`, one per `--tier`. The model may itself contain
        colons (`qwen3.6:35b-a3b-coding-mtp-det`), so the split is on the FIRST colon only.

        The cell is parsed and its effort checked by `matrix.parse_cell` / `check_cells` —
        the same check a matrix row's `effort` gets (GRPH-2338) — so an effort the adapter
        cannot run refuses here, at startup, naming the cell, before any child spawns.
        """
        from .matrix import MatrixError, check_cells, parse_cell
        lanes: dict[str, TierLane] = {}
        for spec in specs or []:
            if "=" not in spec:
                raise ValueError(f"--tier {spec!r}: expected name=adapter[:model][@effort]")
            name, lane = spec.split("=", 1)
            name = name.strip()
            try:
                cell = parse_cell(lane)
            except MatrixError:
                raise ValueError(f"--tier {spec!r}: expected name=adapter[:model][@effort]") from None
            if not name:
                raise ValueError(f"--tier {spec!r}: expected name=adapter[:model][@effort]")
            lanes[name] = TierLane(adapter=cell.adapter, model=cell.model, effort=cell.effort)
        check_cells(lanes)
        return cls(lanes=lanes)

    def resolve(self, tier: str) -> TierLane:
        lane = self.lanes.get(tier)
        if lane is None:
            known = ", ".join(sorted(self.lanes)) or "none"
            raise UnknownTier(
                f"tier {tier!r} is not mapped on this supervisor (mapped: {known}); "
                f"start it with --tier {tier}=<adapter>[:<model>]"
            )
        return lane

    def describe(self) -> dict[str, dict[str, str]]:
        return {name: {"adapter": lane.adapter, "model": lane.model,
                       **({"effort": lane.effort} if lane.effort else {})}
                for name, lane in sorted(self.lanes.items())}


#: The tiers a lane preference may name. The same set `--request` and a delegation accept.
LANE_TIER_NAMES = ("cheap", "frontier", "s")
#: The lanes a brief can name (the server's `delegation.LANES`). A preference for any other
#: name would match no item, so it is refused at startup instead of taken and never applied.
LANE_NAMES = ("frontend", "backend", "mixed")


@dataclass(frozen=True)
class LaneTiers:
    """Per-lane tier preferences for one drain (GRPH-2913): `--lane-tier frontend=frontier`.

    `--request` applies to every delegation the drain writes and `--tier` maps a tier name
    to a model for every lane, so neither lets an operator say "frontend work is frontier,
    the rest follows the brief". A lane named here is requested at its tier; every other
    lane keeps `--request`, else the brief's suggestion. A bounce that NAMED the tier the
    work needs (GRPH-933) and a block parent (GRPH-2837) still outrank it, as they outrank
    `--request`. Immutable for the life of the process, like the tier table.
    """
    lanes: dict[str, str] = field(default_factory=dict)

    @classmethod
    def parse(cls, specs: list[str] | None) -> "LaneTiers":
        """`lane=tier`, one per `--lane-tier`. Refuses at startup, naming the spec."""
        lanes: dict[str, str] = {}
        for spec in specs or []:
            lane, sep, tier = str(spec).partition("=")
            lane, tier = lane.strip().lower(), tier.strip().lower()
            if not sep or not lane or not tier:
                raise ValueError(f"--lane-tier {spec!r}: expected lane=tier "
                                 f"(e.g. frontend=frontier)")
            if lane not in LANE_NAMES:
                raise ValueError(f"--lane-tier {spec!r}: lane must be one of "
                                 f"{', '.join(LANE_NAMES)}")
            if tier not in LANE_TIER_NAMES:
                raise ValueError(f"--lane-tier {spec!r}: tier must be one of "
                                 f"{', '.join(LANE_TIER_NAMES)}")
            if lanes.get(lane, tier) != tier:
                raise ValueError(f"--lane-tier {spec!r}: lane {lane!r} is already "
                                 f"{lanes[lane]}")
            lanes[lane] = tier
        return cls(lanes=lanes)

    def for_lane(self, lane: str) -> str | None:
        return self.lanes.get(str(lane or "").strip().lower())

    def describe(self) -> str:
        """One line for the startup log: what is in force, or that nothing is."""
        if not self.lanes:
            return "lane tiers: none (every lane follows --request, else the brief)"
        pairs = ", ".join(f"{lane}={tier}" for lane, tier in sorted(self.lanes.items()))
        return f"lane tiers: {pairs} (other lanes follow --request, else the brief)"


def choose_tier(brief: dict | None, lane: str, request: str | None,
                lane_tiers: "LaneTiers | None" = None) -> tuple[str, str]:
    """`(tier, basis)` a drain asks for on one item, before block and S-cell adjustments.

    Order: a bounce's `needs_tier` (GRPH-933), then the lane preference, then `--request`,
    then the brief's suggestion, then `cheap`. `basis` names the rule that set the tier, so
    the drain's log says why an item ran where it did: `needs_tier`, `lane_preference
    frontend=frontier`, `request`, or the brief's own basis (`none`, `previous`, `fidelity`,
    a failed outcome, `escalation`, `planner`, `decider`, ...).
    """
    brief = brief if isinstance(brief, dict) else {}
    suggested = brief.get("tier") if isinstance(brief.get("tier"), dict) else {}
    if suggested.get("basis") == "needs_tier" and suggested.get("value"):
        return str(suggested["value"]), "needs_tier"
    preferred = lane_tiers.for_lane(lane) if lane_tiers is not None else None
    if preferred:
        return preferred, f"lane_preference {str(lane).strip().lower()}={preferred}"
    if request:
        return str(request), "request"
    if suggested.get("value"):
        return str(suggested["value"]), str(suggested.get("basis") or "brief")
    return "cheap", "none"

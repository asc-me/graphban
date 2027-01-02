"""`_wanted_workers` reads the roster with `view="roster"` (GRPH-2301).

Every other `fleet_status` view builds the whole measured matrix on the server. On the box
that was ~371KB of a ~382KB reply, the poll timed out at 45s, and drains exited
`roster_unreadable` — 396 roster retries across the local drain logs. This read only wants
the requeue `fleet_status` performs, so it asks for the roster alone.
"""


class _Recorder:
    def __init__(self, replies: dict):
        self.replies = replies
        self.calls: list[tuple[str, dict]] = []

    def call(self, tool: str, **args):
        self.calls.append((tool, args))
        return self.replies[tool]


def _replies(free: int) -> dict:
    return {
        "collision_clusters": {"clusters": [{"items": [f"GRPH-{i}"]} for i in range(free)]},
        "fleet_status": {"agents": []},
        "propose_allocation": {"workers": 0, "reviewers": 0, "mapping": []},
    }


def test_wanted_workers_asks_for_the_roster_view():
    from gbfleet.until import _wanted_workers

    planner, supervisor = _Recorder(_replies(1)), _Recorder(_replies(1))
    assert _wanted_workers(planner, supervisor, live_n=0, max_workers=2) == 1

    roster_reads = [args for tool, args in planner.calls + supervisor.calls
                    if tool == "fleet_status"]
    assert roster_reads, "the roster read is what requeues an offline child's items"
    assert all(args.get("view") == "roster" for args in roster_reads), roster_reads

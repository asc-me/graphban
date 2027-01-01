"""Registers the handlers `events` calls (GRPH-3596).

`events` is the shared base and imports no area module. Every entry point that can record an
event calls `setup()`: the API (`main`), MCP (through `main`), the CLI, setup (`bootstrap`),
seeding, migrations, scripts (they import seed/migrate) and the tests (`conftest`).
Calling it twice changes nothing.
"""
from __future__ import annotations


def setup() -> None:
    from app.services import events, handles, keys, observations, project_sync_outbox

    events.register_handler("project_handle", handles.project_handle)
    events.register_handler("note_event", project_sync_outbox.note_event)
    events.register_handler("on_refusal", observations.on_refusal)
    events.register_handler("resolve_key", keys.resolve)

"""Upstream feedback — forward a "Report an issue with Graphban" report to the tool
maintainer's intake (another Graphban's public /requests endpoint).

This is the phone-home channel for tool feedback: a deployer runs Graphban for their own
project, but bugs/ideas about Graphban *itself* need to reach whoever develops it. It is
**always initiated** by a person (in-app action) or an agent (MCP tool) — never silent
telemetry — and is disabled by leaving `upstream_feedback_url` blank.
"""
# area: accounts
from __future__ import annotations

import logging
from urllib.parse import urlparse

import httpx

from app import errors
from app.config import settings
from app.services.requests import REQUEST_TYPES
from app.version import __version__

logger = logging.getLogger("graphban.upstream")


#: The intake `upstream_feedback_url` points at by default. It runs in hosted mode, which
#: resolves the project from the share token alone, so a report sent there without
#: UPSTREAM_FEEDBACK_TOKEN 404s and is lost (GRPH-1982).
HOSTED_INTAKE_HOSTS = frozenset({"feedback.asc-me.dev"})

#: The named reason a report is refused before it is sent. Stable: callers branch on it.
UNCONFIGURED = "upstream_feedback_unconfigured"


#: The three things a report can be about, and the only values `component` takes
#: (GRPH-P87 Maintainer intake). Code -> what it names. A report names a component and
#: never a project: the receiving console maps the component to its own project.
COMPONENTS = {
    "grph": "Graphban",
    "gbc": "Graphban Control",
    "gbr": "the rules pack",
}


def components_phrase() -> str:
    """`grph` (Graphban), `gbc` (Graphban Control) or `gbr` (the rules pack)."""
    parts = [f"`{code}` ({name})" for code, name in COMPONENTS.items()]
    return ", ".join(parts[:-1]) + " or " + parts[-1]


def check_component(component: object) -> str:
    """The component, or a ValueError naming the three values.

    Run before anything is sent: a missing or unknown component never leaves the box.
    """
    value = component.strip() if isinstance(component, str) else ""
    if value in COMPONENTS:
        return value
    said = "is required" if component in (None, "") else f"{component!r} is not one of them"
    raise ValueError(
        f"component {said} — the report was not sent. Name what it is about: "
        f"{components_phrase()}"
    )


class UpstreamUnconfigured(errors.Unavailable, ValueError):
    """The report was NOT sent: this server lacks what the upstream needs to accept it.

    `Unavailable` so the MCP dispatcher reports it under its own code and an agent knows
    retrying will not help; `ValueError` so the REST route keeps answering 400 for it.
    """

    code = UNCONFIGURED


def token_required() -> bool:
    if settings.upstream_feedback_token_required is not None:
        return settings.upstream_feedback_token_required
    return target_host() in HOSTED_INTAKE_HOSTS


def _feedback_url() -> str:
    """The configured URL, with surrounding whitespace dropped: a URL of only spaces is
    blank, so it opts out like an empty one and never reaches the network."""
    return (settings.upstream_feedback_url or "").strip()


def unconfigured_reason() -> str | None:
    """Why a report cannot reach upstream from this server, or None when it can.

    Names the missing SETTING, never a value — this is read by `/health`, which is
    unauthenticated, and by the startup log.
    """
    if not _feedback_url():
        return "UPSTREAM_FEEDBACK_URL is blank (upstream reporting is disabled)"
    if token_required() and not settings.upstream_feedback_token:
        return (f"UPSTREAM_FEEDBACK_TOKEN is unset, and the hosted intake at {target_host()} "
                "accepts no report without it")
    return None


def warn_if_unconfigured() -> str | None:
    """Startup check: log why reports cannot be sent, so the gap shows at boot and not as
    the first lost report. A blank URL is a deliberate opt-out and stays quiet. Names the
    setting only — never a token value."""
    why = unconfigured_reason()
    if why and _feedback_url():
        logger.warning("upstream issue reporting is off: %s", why)
        return why
    return None


def report_enabled() -> bool:
    return unconfigured_reason() is None


def target_host() -> str:
    """The host reports are sent to — surfaced to the user for transparency/consent."""
    url = _feedback_url()
    return urlparse(url).netloc if url else ""


def explain_upstream_404() -> str:
    """Name the missing piece after a hosted intake 404 (GRPH-927).

    The intake returns one 404 for both "no share token" and "project not shared" on
    purpose, so the surface cannot be probed. The sender already knows whether it
    sent a token, so that half needs no upstream disclosure: unset → the token is
    the missing piece. Set → the token was sent and NOT accepted, and that is all the
    sender knows: the intake's `_public_project` raises the same 404 for a typo'd token,
    a rotated one, one belonging to another project, and a project with sharing or
    intake off. Stating any one of those as fact is one-message-many-causes with the
    wrong half asserted, so the set case names both. Does not skip the POST — a
    self-hosted intake still accepts a report with no token.
    """
    if not settings.upstream_feedback_token:
        return "UPSTREAM_FEEDBACK_TOKEN unset on this server"
    # No project is named: a hosted intake resolves the project FROM the token and ignores
    # `project_id`, so naming `upstream_feedback_project` could name the wrong one.
    return (
        "UPSTREAM_FEEDBACK_TOKEN was sent and not accepted: either it is not a current "
        "share token, or the project it belongs to has not enabled public sharing (or intake)"
    )


def reporter_kind(source: str) -> str:
    """`in-app` for a person in the report dialog, `agent` for every agent path."""
    return "in-app" if source == "in-app" else "agent"


def not_sent_status(exc: Exception) -> str:
    """What the intake did with a report that did not land: `HTTP <code>` when it answered
    and refused, or the word `unreachable` when it did not answer at all (connection
    refused, DNS, timeout). GRPH-P87 Maintainer intake: the filer is told at once."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return "unreachable"


def not_sent_message(exc: Exception) -> str:
    """The one sentence a filer reads when the intake refused or could not be reached.

    Always says the report was NOT sent and names the status, because nothing here queues
    or retries it: the filer, told straight away, decides whether to file again.
    """
    status = not_sent_status(exc)
    if status == "unreachable":
        return f"the report was not sent — the intake is unreachable ({exc})"
    return f"the report was not sent — the intake answered {status}"


def submit_upstream(*, component: object, type_: str, title: str, detail: str = "",
                    source: str = "in-app") -> dict:
    """POST the report to the configured upstream intake. Returns the upstream's response
    ({request, duplicates}). Raises ValueError on config/validation problems and lets
    httpx errors propagate for the caller to translate.

    `component` is required and checked first: a missing or unknown one is refused with
    the three values named, whatever the configuration, and nothing is sent."""
    component = check_component(component)
    reason = unconfigured_reason()  # a blank URL is refused here, before any network call
    url = _feedback_url()
    if reason:
        # Refuse before the POST: sending it would only collect the intake's 404, and the
        # caller must learn the report was not sent rather than that it "failed upstream".
        raise UpstreamUnconfigured(
            f"{UNCONFIGURED}: the report was not sent — {reason}",
            hint="configuration, not transient — retrying will not help; the server's "
                 "operator must set it",
        )
    title = (title or "").strip()
    if not title:
        raise ValueError("title is required")
    if type_ not in REQUEST_TYPES:
        type_ = "feedback"
    # What the report carries (GRPH-P87 Maintainer intake): the component, the type, the
    # title and detail, the app version and who filed it. Nothing that identifies the
    # deployment it came from — no customer project id, org id or deployment id — so no
    # caller context is read here; `project_id` below is the MAINTAINER's upstream project.
    payload = {
        "component": component,
        # Both addressing modes, because the receiver decides which one it honours:
        # a hosted intake reads ONLY `token` (project_id is refused so one tenant cannot
        # name another's project, AL-73); a self-hosted one falls back to the raw id.
        # Sending both keeps a single payload correct against either.
        "project_id": settings.upstream_feedback_project,
        "type": type_,
        "title": title,
        "detail": detail or "",
        "source_url": f"graphban:{source}",
        "reporter": reporter_kind(source),
        "app_version": __version__,
        "meta": {"reporter": source, "app_version": __version__},
    }
    if settings.upstream_feedback_token:
        payload["token"] = settings.upstream_feedback_token
    # One attempt, no queue and no retry: a refusal or a silence goes straight back to the
    # filer as "not sent" (see not_sent_message), never into a backlog that may drop it.
    resp = httpx.post(url, json=payload, timeout=10.0)
    resp.raise_for_status()
    return resp.json()

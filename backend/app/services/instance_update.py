"""Whether this Graphban instance is current against the published stable cut (P32).

Three states: `current`, `available`, `unknown`. Unknown must not look like current:
a failed feed fetch, or a running version that is still the `0.1.0` placeholder, is
`unknown` even if a latest tag happens to match.

`apply` is true when this is not hosted AND (a compose host helper is on the
unix socket, or `/opt/graphban/current` is a native install). The API container
does not get a Docker socket. Native apply fetches the GitHub Release tarball
and starts `graphban_host.py upgrade` — not the source zip.

`FEED_URL` is the Stable channel. GitHub's `/releases/latest` is the release
marked latest, and a pre-release is never that. A Beta cut is that same release
with `prerelease` set; promoting it clears the mark and leaves the tarball's
`digest` unchanged. A body that does not say whether it is a pre-release is
`unknown`, not Stable.

The box chooses Stable or Beta. Stable offers this feed, as before. Beta offers
the newer of that cut and the newest pre-release. A choice that is not stored
reads as Stable. Moving to Stable never offers a cut older than the version
already running: the box stays on it and takes the next newer Stable release.
"""
# area: accounts
from __future__ import annotations

import contextvars
import json
import logging
import os
import pathlib
import re
import socket
import stat
import subprocess  # nosec B404 — argv lists only, never shell=True
import sys
import tarfile
import tempfile
import threading
import time

import httpx

from app.config import settings
from app.security.startup import published_secret_refusal
from app.version import __version__

logger = logging.getLogger("graphban.instance_update")

STATES = ("current", "available", "unknown")
PLACEHOLDER_VERSIONS = frozenset({"", "unknown", "0.1.0"})
FEED_URL = "https://api.github.com/repos/asc-me/graphban/releases/latest"
RELEASES_URL = "https://api.github.com/repos/asc-me/graphban/releases?per_page=100"
TAG_URL = "https://api.github.com/repos/asc-me/graphban/releases/tags/{tag}"
CHANNEL_STABLE = "stable"
CHANNEL_BETA = "beta"
CHANNEL_UNKNOWN = "unknown"
_FETCH_TIMEOUT = 3.0
# httpx timeouts are per phase and do not cover name resolution, so the whole check
# also runs under one wall-clock deadline (CHECK_DEADLINE).
CHECK_DEADLINE = 5.0
# A definite answer is kept 10 minutes (GRPH-1663): at 60 s an open Settings page could
# spend GitHub's whole unauthenticated 60/hour on its own. The Check button refreshes.
CACHE_TTL = 600.0
_TAG_PREFIX = re.compile(r"^v", re.I)
_CALVER = re.compile(r"^(\d{4})\.(\d{2})\.(\d+)(?:\.(\d+))?$")
_GH_HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": "graphban-api"}
NOTES_STATES = ("present", "empty", "unknown")
# Inside the API container. Compose mounts GRAPHBAN_APPLY_DIR here. Not a Settings
# field — absence of the socket is apply=false, not a knob.
SOCKET_PATH = "/run/graphban-apply/apply.sock"
NATIVE_ROOT = "/opt/graphban"
# Install logs. Compose: deploy.log beside the socket (written by the host helper).
# Native: under the install root (written by start_native).
COMPOSE_LOG = "/run/graphban-apply/deploy.log"
NATIVE_LOG = "upgrade.log"
_HELPER_TIMEOUT = 3.0
# apply answers after the helper's git status/fetch/checkout; a loaded box took ~9s (GRPH-3569).
_APPLY_TIMEOUT = 120.0
_DOWNLOAD_TIMEOUT = 60.0

NOTE_PLACEHOLDER = (
    "this instance does not report a product version — not current, not up to date"
)
NOTE_UNREACHABLE = "could not reach the update feed — not current"
NOTE_CURRENT = ""
NOTE_AVAILABLE = ""
NOTE_NEXT_STABLE = (
    "This box stays on {version} and will take the next Stable release newer than it."
)


def running() -> dict:
    return {"version": __version__, "git_sha": settings.resolved_git_sha}


def native_present(root: str | None = None) -> bool:
    """True when this process is a native install (`current/backend` exists)."""
    r = pathlib.Path(root if root is not None else NATIVE_ROOT)
    return (r / "current" / "backend").is_dir()


def helper_present(path: str | None = None) -> bool:
    """True only for a unix socket. A missing path, a regular file, or `/dev/null`
    mounted in its place is not a helper — that must not enable Install.
    """
    raw = path if path is not None else SOCKET_PATH
    try:
        st = os.lstat(raw)
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode)


def talk(msg: dict, path: str | None = None, *, timeout: float = _HELPER_TIMEOUT) -> dict:
    """One JSON line to the helper, one JSON line back. Never raises."""
    sock = path if path is not None else SOCKET_PATH
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock)
            s.sendall((json.dumps(msg) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
        if not buf:
            return {"ok": False, "error": "helper closed"}
        return json.loads(buf.decode("utf-8"))
    except (OSError, socket.timeout, json.JSONDecodeError, UnicodeDecodeError) as e:
        logger.warning("compose helper failed: %s", type(e).__name__)
        return {"ok": False, "error": type(e).__name__}


def box_channel() -> str:
    """The channel this box has chosen for `gban` and gbfleet to install (GRPH-2625).

    The choice is the Updates setting stored on the box (GRPH-2624). No row, and a
    blank column, read as Stable. That is the product default, not an unread field:
    tools name the Stable install command until someone chooses. A feed body is
    classified by `release_channel`; this function is the box's own choice, and the
    two are not the same question.

    Callers (`published_box_channel`, `/health`, MCP) have no session. The read opens
    its own, so a choice stored on another request is what the next reply says.
    """
    from app.db import SessionLocal
    from app.services.auto_update import box_channel as stored_channel

    db = SessionLocal()
    try:
        return stored_channel(db)
    finally:
        db.close()


def release_channel(body: dict) -> str:
    """`stable`, `beta`, or `unknown`. A missing `prerelease` flag is unknown, not Stable.

    A draft is unknown too: it is not a cut on either channel.
    """
    if not isinstance(body, dict) or body.get("draft") is True:
        return CHANNEL_UNKNOWN
    flag = body.get("prerelease")
    if flag is True:
        return CHANNEL_BETA
    if flag is False:
        return CHANNEL_STABLE
    return CHANNEL_UNKNOWN


def version_key(tag: str) -> tuple[int, int, int, int] | None:
    """Box calver `YYYY.MM.N` or a patch `YYYY.MM.N.P`, or None when the tag is not one.

    The fourth component is 0 when the tag has no patch suffix, so `2026.12.49.1`
    is newer than `2026.12.49` and older than `2026.12.50`. None is unmeasured,
    not older and not newer. A `.0` suffix is neither the base cut nor a patch.
    """
    tag = _TAG_PREFIX.sub("", (tag or "").strip())
    m = _CALVER.fullmatch(tag)
    if not m:
        return None
    year, month, n = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if m.group(4) is None:
        return (year, month, n, 0)
    patch = int(m.group(4))
    if patch < 1:
        return None
    return (year, month, n, patch)


def newer_than(candidate: str, current: str) -> bool | None:
    """True when `candidate` is a newer box calver than `current`.

    None when either tag is not `YYYY.MM.N` or `YYYY.MM.N.P`.
    """
    a, b = version_key(candidate), version_key(current)
    if a is None or b is None:
        return None
    return a > b


def tarball_digest(body: dict, tag: str) -> str:
    """Checksum GitHub recorded for `graphban-<tag>.tar.gz`. Empty when it recorded none.

    Empty is unmeasured, not a match. Promotion keeps this digest: it does not upload
    a new tarball, so a before and after that both carry it are the same file.
    """
    if not isinstance(body, dict):
        return ""
    want = f"graphban-{tag}.tar.gz"
    for item in body.get("assets") or []:
        if str(item.get("name") or "") == want:
            return str(item.get("digest") or "").strip()
    return ""


def _parse_release(body: dict) -> dict | None:
    """Shared GitHub Release shape. `notes_body` is the markdown; missing/null is empty."""
    tag = _TAG_PREFIX.sub("", str(body.get("tag_name") or "").strip())
    url = str(body.get("html_url") or "").strip()
    if not tag:
        return None
    want = f"graphban-{tag}.tar.gz"
    asset = ""
    for item in body.get("assets") or []:
        if str(item.get("name") or "") == want:
            asset = str(item.get("browser_download_url") or "").strip()
            break
    story_asset = ""
    for item in body.get("assets") or []:
        if str(item.get("name") or "") == STORY_ASSET:
            story_asset = str(item.get("browser_download_url") or "").strip()
            break
    raw = body.get("body")
    notes_body = "" if raw is None else str(raw)
    out = {
        "tag": tag,
        "url": url,
        "asset": asset,
        "notes_body": notes_body,
        "channel": release_channel(body),
        "digest": tarball_digest(body, tag),
    }
    if story_asset:  # only a release that ships a story carries the key
        out["story_asset"] = story_asset
    return out


#: Where a release's rule-primitive contract ships: docs/rule-primitive-contract.json in the
#: tagged tree (the release tarball is that tree). Read at the tag, not from a release asset.
CONTRACT_URL = ("https://raw.githubusercontent.com/asc-me/graphban/{tag}/"
                "docs/rule-primitive-contract.json")
#: A miss (unreachable, 404, malformed) is remembered this long so every update-check
#: does not pay another outbound fetch; a definite answer is kept (a tag does not change).
CONTRACT_MISS_TTL = 60.0
_contract_cache: dict[str, str] = {}
_contract_miss: dict[str, float] = {}


def fetch_contract_api(tag: str) -> str | None:
    """The `api_version` in release `tag`'s contract file, or None when it cannot be read.
    Never raises. A definite answer is cached for good; a miss for CONTRACT_MISS_TTL."""
    tag = _TAG_PREFIX.sub("", (tag or "").strip())
    if not tag or tag in PLACEHOLDER_VERSIONS:
        return None
    if tag in _contract_cache:
        return _contract_cache[tag]
    missed = _contract_miss.get(tag)
    if missed is not None and time.monotonic() - missed < CONTRACT_MISS_TTL:
        return None
    api = None
    try:
        resp = httpx.get(CONTRACT_URL.format(tag=tag), headers={"User-Agent": "graphban-api"},
                         timeout=_FETCH_TIMEOUT, follow_redirects=True)
        if resp.status_code == 200:
            api = resp.json().get("api_version")
    except (httpx.HTTPError, OSError, ValueError, TypeError, AttributeError) as e:
        logger.info("rule-primitive contract fetch failed tag=%s: %s", tag, e)
    if not isinstance(api, str) or not api:
        _contract_miss[tag] = time.monotonic()
        return None
    _contract_miss.pop(tag, None)
    _contract_cache[tag] = api
    return api


def notes_payload(rel: dict | None, tag: str) -> dict:
    """`state` is present / empty / unknown. Unknown is not an empty changelog."""
    tag = _TAG_PREFIX.sub("", (tag or "").strip()) or "unknown"
    if rel is None:
        return {"tag": tag, "state": "unknown", "body": ""}
    text = str(rel["notes_body"]) if "notes_body" in rel else str(rel.get("body") or "")
    if not text.strip():
        return {"tag": tag, "state": "empty", "body": ""}
    return {"tag": tag, "state": "present", "body": text}


# Why the current fetch failed. Each check() job runs on its own thread and sets its own
# holder here, so a reason belongs to one job of one call: concurrent requests, the
# running-tag fetch, and abandoned timed-out threads cannot overwrite each other.
_reason_slot: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "instance_update_reason", default=None)


def _note_reason(reason: str) -> None:
    holder = _reason_slot.get()
    if holder is not None:
        holder["reason"] = reason


# --- GitHub REST budget (GRPH-1663) ---------------------------------------------------
# Unauthenticated REST calls share 60/hour per public IP. Three things keep the box inside
# it: an optional token, conditional requests (a 304 does not count), and a backoff that
# makes no call at all until GitHub's announced reset once it has said the budget is gone.
_API_HOST = "https://api.github.com/"
_lock = threading.Lock()
#: url -> (etag, raw JSON body) of the last 200, so a 304 can reuse the body.
_etags: dict[str, tuple[str, dict]] = {}
#: tag -> parsed release from any successful fetch. Apply reads the advertised tag here
#: instead of calling the API again.
_by_tag: dict[str, dict] = {}
#: The cut this process last chose to offer, and the channel it chose for.
#: `channel` "" is a choice made before channels existed: that cut is Stable.
_advertised: dict[str, str] = {"tag": "", "channel": ""}
#: Wall-clock epoch seconds before which no api.github.com call is made (0 = none).
_backoff: dict[str, float] = {"until": 0.0}


def reset_github_state() -> None:
    """Forget ETags, cached releases and the backoff. Tests and a fresh process only."""
    with _lock:
        _etags.clear()
        _by_tag.clear()
        _advertised["tag"] = ""
        _advertised["channel"] = ""
        _backoff["until"] = 0.0
        _story_by_tag.clear()


def _gh_headers(url: str, etag: str = "") -> dict:
    """Headers for one GitHub GET. The token goes to api.github.com only."""
    h = dict(_GH_HEADERS)
    token = (settings.github_token or "").strip()
    if token and url.startswith(_API_HOST):
        h["Authorization"] = f"Bearer {token}"
    if etag:
        h["If-None-Match"] = etag
    return h


def _retry_note(until: float) -> str:
    return ("GitHub rate limit: retry after "
            f"{time.strftime('%H:%M', time.localtime(until))} (box clock)")


def backoff_until() -> float:
    """Epoch seconds the rate-limit backoff lasts until, or 0.0 when there is none."""
    until = _backoff["until"]
    return until if until > time.time() else 0.0


def _record_rate_limit(resp) -> float:
    """On a 403/429 that says the budget is spent, remember the reset. Returns it, or 0."""
    headers = getattr(resp, "headers", None) or {}
    remaining = str(headers.get("x-ratelimit-remaining") or "").strip()
    until = 0.0
    if remaining == "0":
        try:
            until = float(headers.get("x-ratelimit-reset") or 0)
        except (TypeError, ValueError):
            until = 0.0
    if not until:
        try:  # secondary limits name a Retry-After in seconds instead
            retry = float(headers.get("retry-after") or 0)
        except (TypeError, ValueError):
            retry = 0.0
        if retry > 0:
            until = time.time() + retry
    if until > time.time():
        with _lock:
            _backoff["until"] = max(_backoff["until"], until)
        return until
    return 0.0


def _remember(url: str, resp, body: dict, rel: dict | None) -> None:
    headers = getattr(resp, "headers", None) or {}
    etag = str(headers.get("etag") or "").strip()
    with _lock:
        if etag:
            _etags[url] = (etag, body)
        if rel and rel.get("tag"):
            _by_tag[rel["tag"]] = rel
            # The Stable feed's tag is a candidate, not the cut this process will
            # install. Only `_remember_offer` names that cut, and it records the
            # channel with it. Writing the tag here left the channel stale, so
            # Install of the Stable feed tag could succeed on a Beta box that had
            # already offered a newer pre-release.


def _get_release(url: str, label: str) -> dict | None:
    """One GitHub Release GET. Records why it failed for the calling job. Never raises.

    Inside a rate-limit backoff it makes no call. A stored ETag is sent as
    If-None-Match; a 304 reuses the stored body.
    """
    until = backoff_until()
    if until:
        _note_reason(_retry_note(until))
        return None
    stored = _etags.get(url)
    try:
        resp = httpx.get(url, headers=_gh_headers(url, stored[0] if stored else ""),
                         timeout=_FETCH_TIMEOUT)
        if resp.status_code == 304 and stored:
            rel = _parse_release(stored[1])
            _remember(url, resp, stored[1], rel)
            return rel
        if resp.status_code != 200:
            logger.warning("%s status=%s", label, resp.status_code)
            if resp.status_code in (403, 429):
                limited = _record_rate_limit(resp)
                _note_reason(_retry_note(limited) if limited else
                             f"GitHub returned {resp.status_code} — rate limited or throttled")
            else:
                _note_reason(f"GitHub returned {resp.status_code}")
            return None
        body = resp.json()
        rel = _parse_release(body)
        _remember(url, resp, body, rel)
        return rel
    except (httpx.TimeoutException, httpx.HTTPError, OSError, ValueError, TypeError,
            KeyError) as e:
        logger.warning("%s failed: %s", label, type(e).__name__)
        _note_reason(f"could not reach GitHub ({type(e).__name__})")
        return None


def fetch_latest() -> dict | None:
    """Latest GitHub Release, or None on any failure. Never raises."""
    return _get_release(FEED_URL, "update feed")


def _normalise_release(rel: dict | None) -> dict | None:
    """One release in the shape `_parse_release` returns.

    A GitHub body (`tag_name`) is parsed. A dict that already has `tag` is kept,
    and a missing `channel` is `unknown`, not Stable.
    """
    if not isinstance(rel, dict):
        return None
    if "tag" not in rel or "tag_name" in rel:
        return _parse_release(rel)
    tag = _TAG_PREFIX.sub("", str(rel.get("tag") or "").strip())
    if not tag:
        return None
    ch = rel.get("channel")
    if ch not in (CHANNEL_STABLE, CHANNEL_BETA, CHANNEL_UNKNOWN):
        ch = CHANNEL_UNKNOWN
    notes = rel["notes_body"] if "notes_body" in rel else rel.get("body")
    return {
        "tag": tag,
        "url": str(rel.get("url") or ""),
        "asset": str(rel.get("asset") or ""),
        "notes_body": "" if notes is None else str(notes),
        "channel": ch,
        "digest": str(rel.get("digest") or ""),
    }


def fetch_release_list() -> list[dict] | None:
    """Recent GitHub Releases, parsed. None when the list could not be read.

    An empty list means GitHub returned none — looked, and there is no cut.
    Never raises. Inside a rate-limit backoff it makes no call.
    """
    until = backoff_until()
    if until:
        _note_reason(_retry_note(until))
        return None
    try:
        resp = httpx.get(RELEASES_URL, headers=_gh_headers(RELEASES_URL),
                         timeout=_FETCH_TIMEOUT)
        if resp.status_code != 200:
            logger.warning("release list status=%s", resp.status_code)
            if resp.status_code in (403, 429):
                limited = _record_rate_limit(resp)
                _note_reason(_retry_note(limited) if limited else
                             f"GitHub returned {resp.status_code} — rate limited or throttled")
            else:
                _note_reason(f"GitHub returned {resp.status_code}")
            return None
        body = resp.json()
        if not isinstance(body, list):
            _note_reason("the releases list was not a list")
            return None
        out = []
        for item in body:
            rel = _normalise_release(item) if isinstance(item, dict) else None
            if rel:
                out.append(rel)
        return out
    except (httpx.TimeoutException, httpx.HTTPError, OSError, ValueError, TypeError,
            KeyError) as e:
        logger.warning("release list failed: %s", type(e).__name__)
        _note_reason(f"could not reach GitHub ({type(e).__name__})")
        return None


def fetch_tag(tag: str) -> dict | None:
    """GitHub Release for one tag, or None on any failure (including 404). Never raises."""
    tag = _TAG_PREFIX.sub("", (tag or "").strip())
    if not tag or tag in PLACEHOLDER_VERSIONS:
        return None
    hit = _by_tag.get(tag)
    if hit is not None:  # a published release's record is already in hand
        return hit
    return _get_release(TAG_URL.format(tag=tag), f"update tag feed tag={tag}")


STORY_ASSET = "release-story.json"
#: tag -> parsed story, or None when that release has no usable asset. A published
#: release's file does not change, so a second open makes no GitHub call.
_story_by_tag: dict[str, dict | None] = {}


def fetch_story(tag: str) -> dict | None:
    """The `release-story.json` asset of release `tag`, parsed, or None when there is none or it
    cannot be read. Never raises.

    Cached per tag after the first successful read. Inside a rate-limit backoff it makes no
    call, and a 403/429 on the asset records the same backoff as update-check."""
    tag = _TAG_PREFIX.sub("", (tag or "").strip())
    if not tag:
        return None
    if tag in _story_by_tag:
        return _story_by_tag[tag]
    until = backoff_until()
    if until:
        _note_reason(_retry_note(until))
        return None
    rel = fetch_tag(tag)
    if not rel:
        return None
    url = str(rel.get("story_asset") or "")
    if not url:
        _story_by_tag[tag] = None
        return None
    try:
        resp = httpx.get(url, headers={"User-Agent": "graphban-api"}, timeout=_FETCH_TIMEOUT,
                         follow_redirects=True)
        if resp.status_code in (403, 429):
            limited = _record_rate_limit(resp)
            _note_reason(_retry_note(limited) if limited else
                         f"GitHub returned {resp.status_code} — rate limited or throttled")
            return None
        body = resp.json() if resp.status_code == 200 else None
    except (httpx.HTTPError, OSError, ValueError, TypeError) as e:
        logger.info("release story fetch failed tag=%s: %s", tag, e)
        return None
    parsed = body if isinstance(body, dict) else None
    _story_by_tag[tag] = parsed
    return parsed


def cached_release(tag: str) -> dict | None:
    """The release record a successful fetch already returned for `tag`. No HTTP."""
    return _by_tag.get(_TAG_PREFIX.sub("", (tag or "").strip()))


def _box_channel(channel: str | None) -> str:
    """Stable unless the box explicitly chose Beta. Anything else, including unset, is Stable."""
    return channel if channel in (CHANNEL_STABLE, CHANNEL_BETA) else CHANNEL_STABLE


def _check_for_apply(*, hosted: bool | None = None, tag: str = "",
                     channel: str | None = None) -> dict:
    """`check()` for apply: when THIS process last offered the requested tag on this
    channel, reuse that record and make no api.github.com call, so Install works
    whenever Check already succeeded here.

    The cache is per process, and the API runs several workers (GRPH-1673). Check can land
    on one worker and Install on another whose last advertised tag is older — often the
    version now running, which reads as `current` and refused the install with "no
    advertised cut". So a cached record is reused only when it IS the tag being installed
    and it was chosen for the same channel; otherwise ask the feed again and decide on
    that answer. A cached choice with no channel recorded is Stable."""
    chosen = _box_channel(channel)
    advertised = _advertised["tag"]
    rel = _by_tag.get(advertised) if advertised else None
    want = _TAG_PREFIX.sub("", (tag or "").strip())
    cached_channel = _advertised.get("channel") or CHANNEL_STABLE
    if rel is not None and want and rel.get("tag") == want and cached_channel == chosen:
        releases = [rel] if rel.get("channel") == CHANNEL_BETA else []
        return check(fetch=lambda: rel, fetch_running=cached_release, hosted=hosted,
                     channel=chosen, fetch_releases=lambda: releases)
    return check(hosted=hosted, channel=chosen, fetch_releases=fetch_release_list)


def _run_concurrently(jobs: dict, deadline: float) -> tuple[dict, dict]:
    """Run `jobs` (name -> zero-arg callable) on daemon threads and wait at most
    `deadline` seconds in total. Returns (results, reasons). A job that has not
    finished is absent from results; its thread is abandoned (a stuck getaddrinfo
    cannot be cancelled) and only ever writes to this call's private dicts.
    """
    out: dict = {}
    reasons: dict = {}

    def runner(name, fn):
        holder = {"reason": ""}
        _reason_slot.set(holder)  # a new thread starts with an empty context
        try:
            value = fn()
        except Exception as e:  # noqa: BLE001 — a failed fetch is unknown, not a 500
            logger.warning("update fetch %s raised %s", name, type(e).__name__)
            value = None
        reasons[name] = holder["reason"]
        out[name] = value

    threads = [threading.Thread(target=runner, args=(n, f), daemon=True)
               for n, f in jobs.items()]
    for t in threads:
        t.start()
    end = time.monotonic() + deadline
    for t in threads:
        t.join(max(0.0, end - time.monotonic()))
    return dict(out), dict(reasons)


_cache: dict = {"at": 0.0, "payload": None, "channel": "", "cuts": False}


def invalidate_check_cache() -> None:
    """Drop the cached check. A channel change must not keep serving the other channel."""
    _cache.update(at=0.0, payload=None, channel="", cuts=False)


def check_cached(*, refresh: bool = False, channel: str | None = None,
                 cuts: bool = False) -> dict:
    """`check()` with a 10-minute cache. `refresh` bypasses it (the Check button) but
    not the rate-limit backoff: inside one, check() makes no GitHub call.
    Only a definite answer is cached; `unknown` is retried on the next call.

    The cache is per channel. `cuts` asks for the newest cut on each channel, which
    reads the releases list. Callers that do not pass it keep today's single feed read.
    """
    chosen = _box_channel(channel)
    now = time.monotonic()
    hit = _cache["payload"]
    same = (_cache.get("channel") or "") == chosen and bool(_cache.get("cuts")) == cuts
    if not refresh and hit is not None and same and now - _cache["at"] < CACHE_TTL:
        return hit
    payload = check(channel=chosen, fetch_releases=fetch_release_list if cuts else None)
    if payload["state"] != "unknown":
        _cache.update(at=now, payload=payload, channel=chosen, cuts=cuts)
    else:
        _cache["payload"] = None
    return payload


def start_native(tag: str, asset: str, *, root: str | None = None,
                 download=None, popen=subprocess.Popen) -> dict:
    """Fetch the packed tarball and start `graphban_host.py upgrade` detached.

    Waiting for upgrade to finish is wrong: it stops this process. GitHub's
    source zip is not a release — no `asset` is a hard fail, not a zipball.
    """
    if not asset:
        return {"ok": False, "error": "no release tarball on the GitHub Release"}
    root_p = pathlib.Path(root if root is not None else NATIVE_ROOT)
    host = root_p / "current" / "scripts" / "graphban_host.py"
    if not host.is_file():
        return {"ok": False, "error": "graphban_host.py missing on this install"}
    fetch = download if download is not None else _download_asset
    try:
        blob = fetch(asset)
    except (httpx.HTTPError, OSError, ValueError) as e:
        logger.warning("native tarball fetch failed: %s", type(e).__name__)
        return {"ok": False, "error": "could not fetch the release tarball"}
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="graphban-native-"))
    tar_path = tmp / "release.tar.gz"
    tar_path.write_bytes(blob)
    try:
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(tmp, filter="data")
    except (tarfile.TarError, OSError) as e:
        return {"ok": False, "error": f"tarball: {type(e).__name__}"}
    release = tmp / f"graphban-{tag}"
    if not release.is_dir():
        return {"ok": False, "error": "tarball is not a packed release directory"}
    if (release / "backend" / ".env").is_file() or (release / ".env").is_file():
        return {"ok": False, "error": "refusing a tarball that contains .env"}
    sha = (release / "GIT_SHA").read_text(encoding="utf-8").strip() if (
        release / "GIT_SHA").is_file() else ""
    if not sha or sha == "unknown":
        return {"ok": False, "error": "tarball has no GIT_SHA"}
    # The upgrade's output is the install's progress. Same start marker as the compose
    # helper writes, so update-progress reads only this attempt.
    log_p = root_p / NATIVE_LOG
    try:
        log_p.parent.mkdir(parents=True, exist_ok=True)
        log = log_p.open("ab", buffering=0)
    except OSError as e:
        return {"ok": False, "error": f"cannot write {log_p}: {type(e).__name__}"}
    try:
        log.write(f"\n=== apply {tag} {time.strftime('%Y-%m-%dT%H:%M:%S%z')} "
                  f"{int(time.time())}\n".encode("utf-8"))
        popen(
            [sys.executable, str(host), "upgrade",
             "--root", str(root_p), "--release", str(release), "--sha", sha],
            start_new_session=True,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    finally:
        log.close()  # the child holds its own descriptor
    return {"ok": True, "started": True, "tag": tag, "sha": sha}


def _download_asset(url: str) -> bytes:
    resp = httpx.get(
        url,
        headers={"User-Agent": "graphban-api", "Accept": "application/octet-stream"},
        timeout=_DOWNLOAD_TIMEOUT,
        follow_redirects=True,
    )
    resp.raise_for_status()
    return resp.content


def apply(tag: str, *, check_fn=None, send=None, native_start=None,
          hosted: bool | None = None, channel: str | None = None) -> dict:
    """Start an apply of the advertised latest tag. JWT gate is the router.

    Compose: host helper runs deploy.sh. Native: fetch tarball, start upgrade.
    Waiting for either to finish is wrong: both stop this process.
    `channel` is the box's choice. Unset is Stable, the same offer as before.
    """
    payload = (check_fn(hosted=hosted) if check_fn is not None
               else _check_for_apply(hosted=hosted, tag=tag, channel=channel))
    if payload["hosted"]:
        return {"ok": False, "status": 403, "error": "hosted instances are updated by the operator"}
    if not payload.get("apply"):
        return {"ok": False, "status": 503,
                "error": "no apply path — compose helper is not running, and this is not a native install"}
    if payload["state"] == "unknown" and payload.get("feed_error"):
        # Not "nothing to install": the feed could not be asked (rate-limit backoff, no
        # network). Say that, so a retry later reads as the fix (GRPH-1673).
        return {"ok": False, "status": 503,
                "error": f"could not confirm the cut to install: {payload['feed_error']}"}
    if payload["state"] != "available":
        return {"ok": False, "status": 409, "error": "no advertised cut to install"}
    latest = (payload.get("latest") or {}).get("tag") or ""
    if (tag or "").strip() != latest:
        return {"ok": False, "status": 409, "error": "tag is not the advertised cut"}
    refusal = published_secret_refusal()
    if refusal:
        # BEFORE anything is replaced: the new version would not start on this secret, and
        # the running one stays up (GRPH-3500). Same check as the startup refusal.
        return {"ok": False, "status": 409,
                "error": f"The update was not started, and the running version is untouched: "
                         f"the new version would refuse to start. {refusal} Changing the "
                         f"secret signs everyone out; API keys keep working and stored "
                         f"provider keys stay readable."}
    via = (payload.get("via") or "").strip()
    if via not in ("compose", "native"):
        # Empty via is unknown, not compose. Defaulting here would start deploy.sh
        # on a box that never named a method.
        return {"ok": False, "status": 503,
                "error": "no apply path — method is unknown, not compose"}
    if via == "native":
        starter = native_start if native_start is not None else start_native
        asset = (payload.get("latest") or {}).get("asset") or ""
        got = starter(latest, asset)
    else:
        msg = {"op": "apply", "tag": latest}
        if send is not None:
            got = send(msg)
        else:
            got = talk(msg, timeout=_APPLY_TIMEOUT)
    if not got.get("ok"):
        return {"ok": False, "status": 502, "error": got.get("error") or "apply refused"}
    return {"ok": True, "status": 202, "started": True, "tag": latest,
            "via": via, **({"sha": got["sha"]} if got.get("sha") else {})}


def _remember_offer(offer: dict | None, channel: str) -> None:
    """The cut this process will install, so a later apply on this worker makes no call."""
    if not offer or not offer.get("tag"):
        return
    with _lock:
        _by_tag[offer["tag"]] = offer
        _advertised["tag"] = offer["tag"]
        _advertised["channel"] = channel


def _public_cut(rel: dict | None) -> dict | None:
    if not rel:
        return None
    return {"tag": rel["tag"], "url": rel.get("url") or ""}


def check(*, fetch=None, fetch_running=None, fetch_releases=None, run=None,
          hosted: bool | None = None, helper=None, native=None,
          channel: str | None = None) -> dict:
    """The three-state payload the Updates page renders. `fetch` is injectable so the
    CALL tests can pin the feed without opening a socket.

    Defaults are looked up at call time, not bind time — a default `fetch=fetch_latest`
    would keep the original function after a test monkeypatches the name, and the REST
    CALL would still hit GitHub.

    `notes.running` / `notes.latest` are GitHub Release bodies. Empty body is
    `empty`; a failed fetch is `unknown` — not the same. When `fetch=` is
    injected, the running tag is not fetched from GitHub unless `fetch_running`
    is passed.

    `channel` is the box's choice. Unset is Stable, and Stable offers `fetch` exactly
    as before. Beta offers the newer of that cut and the newest pre-release in
    `fetch_releases`. Omitting `fetch_releases` does not look, so a Beta check then
    says the list was not read rather than offering Stable as if it had looked.
    A Stable cut older than the running version is not offered. A patch suffix
    counts: `2026.12.49.1` is newer than `2026.12.49` and older than `2026.12.50`.
    """
    chosen = _box_channel(channel)
    fetch_fn = fetch if fetch is not None else fetch_latest
    releases_fn = fetch_releases
    if fetch_running is not None:
        running_fn = fetch_running
    elif fetch is None:
        running_fn = fetch_tag
    else:
        running_fn = lambda tag: None  # noqa: E731 — tests stay offline
    got = run if run is not None else running()
    version = (got.get("version") or "").strip()
    jobs = {"latest": fetch_fn}
    if version and version not in PLACEHOLDER_VERSIONS:
        # Concurrent with the latest fetch; dropped below when latest is the running tag.
        jobs["running"] = lambda: running_fn(version)
    if releases_fn is not None:
        jobs["releases"] = releases_fn
    done, reasons = _run_concurrently(jobs, CHECK_DEADLINE)
    timed_out = "latest" not in done
    raw = _normalise_release(done.get("latest")) if "latest" in done else None

    if releases_fn is None or "releases" not in done:
        release_rows = None
        beta_unread = True
    else:
        release_rows = done.get("releases")
        beta_unread = not isinstance(release_rows, list)

    beta_rows: list[dict] = []
    if isinstance(release_rows, list):
        for item in release_rows:
            rel = _normalise_release(item)
            if rel and rel["channel"] == CHANNEL_BETA and version_key(rel["tag"]):
                beta_rows.append(rel)
    beta_cut = max(beta_rows, key=lambda c: version_key(c["tag"])) if beta_rows else None
    beta_state = "unknown" if beta_unread else ("present" if beta_cut else "none")

    stable_cut = raw
    if stable_cut and stable_cut["channel"] == CHANNEL_STABLE:
        stable_display = _public_cut(stable_cut)
        stable_state = "present"
    else:
        stable_display = None
        stable_state = "unknown"

    offer = None
    beta_blocked = False
    if chosen == CHANNEL_BETA:
        if beta_unread:
            beta_blocked = True
        else:
            pool = list(beta_rows)
            if (stable_cut and stable_cut["channel"] != CHANNEL_BETA
                    and version_key(stable_cut["tag"])):
                pool.append(stable_cut)
            if pool:
                offer = max(pool, key=lambda c: version_key(c["tag"]))
    elif stable_cut and stable_cut["channel"] != CHANNEL_BETA:
        offer = stable_cut

    latest = None
    latest_tag = ""
    if offer:
        latest_tag = offer["tag"]
        latest = {"tag": latest_tag, "url": offer.get("url") or "",
                  "asset": offer.get("asset") or ""}

    hosted_flag = settings.hosted_mode if hosted is None else hosted
    present = helper if helper is not None else helper_present()
    nat = native if native is not None else native_present()
    if hosted_flag:
        via = ""
        can = False
    elif present:
        via, can = "compose", True
    elif nat:
        via, can = "native", True
    else:
        via, can = "", False

    running_rel = None
    if version and version not in PLACEHOLDER_VERSIONS:
        if offer and offer["tag"] == version:
            running_rel = offer
        elif raw and raw["tag"] == version:
            running_rel = raw
        else:
            running_rel = _normalise_release(done.get("running")) if "running" in done else None
    running_channel = CHANNEL_UNKNOWN
    if running_rel and running_rel.get("channel") in (
            CHANNEL_STABLE, CHANNEL_BETA, CHANNEL_UNKNOWN):
        running_channel = running_rel["channel"]
    notes_running = notes_payload(running_rel, version or "unknown")
    notes_latest = None
    if latest and latest_tag != version:
        notes_latest = notes_payload(offer, latest_tag)

    base = {
        "state": "unknown",
        "channel": chosen,
        "running": {
            "version": version or "unknown",
            "git_sha": got.get("git_sha") or "unknown",
            "channel": running_channel,
        },
        "latest": latest,
        "cuts": {"stable": stable_display, "beta": _public_cut(beta_cut)},
        "cuts_state": {"stable": stable_state, "beta": beta_state},
        "hold": "",
        "notes": {"running": notes_running, "latest": notes_latest},
        "apply": can,
        "via": via,
        "hosted": bool(hosted_flag),
        "note": NOTE_UNREACHABLE,
        "feed_error": "",
    }
    if raw is None and "latest" in done:
        base["feed_error"] = reasons.get("latest") or "the update feed returned nothing"
    elif timed_out:
        base["feed_error"] = (
            f"the update feed did not answer within {CHECK_DEADLINE:g}s")
    if version in PLACEHOLDER_VERSIONS:
        base["note"] = NOTE_PLACEHOLDER
        return base
    if beta_blocked:
        # Looked for nothing, or the list did not answer. Do not offer Stable and
        # call it the newest cut Beta could see.
        base["latest"] = None
        base["notes"]["latest"] = None
        base["feed_error"] = (
            reasons.get("releases") or "the Beta releases were not read — not current")
        base["note"] = NOTE_UNREACHABLE
        return base
    if latest is None:
        if (chosen == CHANNEL_STABLE and stable_cut
                and stable_cut["channel"] == CHANNEL_BETA):
            base["note"] = (
                "the latest feed release is a Beta pre-release — Stable does not offer it")
            base["feed_error"] = ""
        return base
    if version == latest["tag"]:
        _remember_offer(offer, chosen)
        base["state"] = "current"
        base["note"] = NOTE_CURRENT
        return base
    order = newer_than(latest["tag"], version)
    if order is False and chosen == CHANNEL_STABLE:
        base["state"] = "current"
        base["latest"] = None
        base["notes"]["latest"] = None
        base["hold"] = "next_stable"
        base["note"] = NOTE_NEXT_STABLE.format(version=version)
        base["feed_error"] = ""
        return base
    if order is False:
        # Beta's newest considered cut is older than what is running. Do not install it.
        base["state"] = "current"
        base["latest"] = None
        base["notes"]["latest"] = None
        base["note"] = NOTE_CURRENT
        base["feed_error"] = ""
        return base
    _remember_offer(offer, chosen)
    base["state"] = "available"
    base["note"] = NOTE_AVAILABLE
    return base


# --- install progress -------------------------------------------------------------------

PROGRESS_STATES = ("idle", "running", "succeeded", "failed")
_MARKER = re.compile(r"^=== apply (\S+) (\S+)(?: (\d+))?\s*$")
_LINE_CAP = 300
_TAIL_BYTES = 2 * 1024 * 1024
# The `==>` lines deploy.sh prints. Matched by prefix, in script order; on the compose
# log a step not yet printed is listed as pending.
KNOWN_STEPS = (
    ("worktree", "Creating the deploy worktree", "creating the deploy worktree"),
    ("pin", "Pinning the deploy worktree", "pinning the deploy worktree"),
    ("ship", "Shipping the release to the box", "shipping "),
    ("build", "Building the images", "building on "),
    ("verify", "Verifying release identity", "verifying release identity"),
    ("live", "Release is live", None),  # "<sha> is live" — matched by suffix
)
# The `==>` lines graphban_upgrade.upgrade prints (GRPH-1302), in its order. That script
# has no fixed total (deps run only sometimes), so a native log lists ONLY the steps it
# has printed — none is invented as pending.
NATIVE_STEPS = (
    ("stop", "Stopping the service", "stopping the service"),
    ("swap", "Swapping in the release", "swapping in the release"),
    ("deps", "Installing Python dependencies", "installing python dependencies"),
    ("start", "Starting the service", "starting the service"),
    ("verify", "Verifying release identity", "verifying release identity"),
    ("live", "Release is live", None),
)
_SECRET_KV = re.compile(
    r"(?i)\b([A-Za-z0-9_.-]*(?:token|secret|passw(?:or)?d|api[_-]?key|credential|private[_-]?key)"
    r"[A-Za-z0-9_.-]*)(\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|\S+)")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_URL_CRED = re.compile(r"(://[^/\s:@]+:)[^@\s]+@")


def mask(line: str) -> str:
    """Hide secret-looking values in a log line before it leaves the API."""
    line = _SECRET_KV.sub(lambda m: f"{m.group(1)}{m.group(2)}***", line)
    line = _BEARER.sub(lambda m: f"{m.group(1)} ***", line)
    return _URL_CRED.sub(r"\1***@", line)


def _clean(line: str) -> str:
    line = mask(line.strip())
    return line if len(line) <= _LINE_CAP else line[:_LINE_CAP - 1] + "…"


def _idle(reason: str) -> dict:
    return {"state": "idle", "reason": reason, "tag": "", "steps": [],
            "current_line": "", "error": ""}


def _steps_for(source: str) -> tuple:
    return KNOWN_STEPS if source == "compose" else NATIVE_STEPS


def _step_key(text: str, source: str = "compose") -> str | None:
    low = text.lower()
    for key, _label, prefix in _steps_for(source):
        if prefix and low.startswith(prefix):
            return key
    if text.endswith(" is live"):
        return "live"
    return None


PROGRESS_SOURCES = ("compose", "native")


def parse_progress(text: str, source: str = "compose") -> dict:
    """Progress of the CURRENT attempt: the lines after the last start marker.

    `source` names the script that wrote the log. Only deploy.sh's (compose) step list
    is known in advance; for any other log only the steps it has printed are listed.
    """
    lines = text.splitlines()
    start = None
    for i, ln in enumerate(lines):
        if _MARKER.match(ln):
            start = i
    if start is None:
        return _idle("the install log has no start marker")
    m = _MARKER.match(lines[start])
    tag = m.group(1)
    seen: dict[str, dict] = {}
    last_key = None
    error = ""
    current = ""
    for ln in lines[start + 1:]:
        raw = ln.strip()
        if not raw:
            continue
        if raw.startswith("@@ "):
            if last_key and raw[3:].strip().isdigit() and seen[last_key]["started_at"] is None:
                seen[last_key]["started_at"] = int(raw[3:].strip())
            continue
        current = raw
        if raw.startswith("==> "):
            key = _step_key(raw[4:], source)
            if key and key not in seen:
                seen[key] = {"key": key, "text": raw[4:], "started_at": None}
                last_key = key
        elif raw.startswith("!!") or raw.startswith("upgrade failed"):
            error = raw
    failed = bool(error)
    live = "live" in seen
    steps = []
    known = _steps_for(source)
    order = [k for k, _l, _p in known]
    active = None
    if not failed and not live:
        present = [k for k in order if k in seen]
        active = present[-1] if present else None
    failed_key = None
    if failed:
        present = [k for k in order if k in seen]
        failed_key = present[-1] if present else None
    for key, label, _p in known:
        if key not in seen and (key == "worktree" or source != "compose"):
            continue  # one-time step, or a step this log's script never prints
        info = seen.get(key)
        if info is None:
            status = "pending"
        elif key == failed_key:
            status = "failed"
        elif key == active:
            status = "active"
        else:
            status = "done"
        steps.append({"key": key, "label": label, "status": status,
                      "started_at": info["started_at"] if info else None})
    state = "failed" if failed else "succeeded" if live else "running"
    return {"state": state, "reason": "", "tag": tag, "steps": steps,
            "current_line": _clean(current), "error": _clean(error) if error else ""}


def _read_tail(path: pathlib.Path) -> str:
    size = path.stat().st_size
    with path.open("rb") as f:
        f.seek(max(0, size - _TAIL_BYTES))
        return f.read().decode("utf-8", errors="replace")


def progress(*, paths: list[str] | None = None) -> dict:
    """Current install progress from the newest install log. Never raises."""
    cands = paths if paths is not None else [
        COMPOSE_LOG, str(pathlib.Path(NATIVE_ROOT) / NATIVE_LOG)]
    found = []
    for c in cands:
        p = pathlib.Path(c)
        try:
            if p.is_file():
                found.append((p.stat().st_mtime, p))
        except OSError:
            continue
    if not found:
        return _idle("no install log on this box")
    found.sort(key=lambda t: t[0], reverse=True)
    path = found[0][1]
    try:
        text = _read_tail(path)
    except OSError as e:
        return _idle(f"the install log is unreadable: {type(e).__name__}")
    out = parse_progress(text, "native" if path.name == NATIVE_LOG else "compose")
    out["log_path"] = str(path)
    return out

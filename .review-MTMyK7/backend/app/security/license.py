"""The license a person agrees to at sign-up (GRPH-P109 "License acceptance", GRPH-2107).

`LICENSE.md` beside this module is a byte-identical copy of the repo-root `LICENSE.md`
the product ships under. It lives here because the backend image's build context is
`backend/`, which has no repo root; `test_license_acceptance.py` holds the two equal.

`CURRENT_VERSION` is what an account records when it agrees. **Bump it when the license
text changes**: `LICENSE_SHA256` pins the text it names, and the test fails when the file
no longer hashes to it, so editing the license without bumping the version cannot land.
An account whose recorded version differs from `CURRENT_VERSION` is sent back to the
accept screen by the web app.

Acceptance is a person's act. API keys and agent credentials are never gated on it:
an agent acts under the account that minted its key.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from app.models import User

#: SPDX-style id of the shipped license plus the date its text was last changed.
CURRENT_VERSION = "FSL-1.1-Apache-2.0/2026-07-21"
#: sha256 of the license text `CURRENT_VERSION` names.
LICENSE_SHA256 = "e9eba31ea9770d8f9d33699445bfb90bf61772df822f326e7d8ce81c74f7892e"

LICENSE_PATH = Path(__file__).with_name("LICENSE.md")


@lru_cache(maxsize=1)
def license_text() -> str:
    return LICENSE_PATH.read_text(encoding="utf-8")


def text_sha256() -> str:
    return hashlib.sha256(LICENSE_PATH.read_bytes()).hexdigest()


def is_current(user: User) -> bool:
    return user.license_version_accepted == CURRENT_VERSION


def record_acceptance(user: User, now: datetime | None = None) -> None:
    """Stamp the current version and the time on `user`. The caller commits."""
    user.license_version_accepted = CURRENT_VERSION
    user.license_accepted_at = now or datetime.now(timezone.utc)

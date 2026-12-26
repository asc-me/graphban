"""POST a decompose and read its finished result, however slow the runner is (GRPH-3170).

`services/decompose.run` answers `{"pending": true, "proposals": []}` once
`INLINE_SECONDS` have passed. A test that reads that reply as the result fails later on a
section that "is missing", and the error never says the decompose had not finished.
"""
import time

import pytest

#: How long the job may stay pending before the test fails and says so. Under the 300 s
#: per-test timeout together with `INLINE_SECONDS`, so this message is the one reported.
PENDING_LIMIT_S = 200.0


def decompose(client, auth, prd_id: str, *, create: bool = False) -> dict:
    """The finished reply of `POST /decompose`. A `pending` one is followed to its result."""
    url = f"/api/prds/{prd_id}/decompose"
    r = client.post(url + ("?create=true" if create else ""), headers=auth)
    assert r.status_code == 200, r.text
    out = r.json()
    deadline = time.monotonic() + PENDING_LIMIT_S
    while out.get("pending"):
        if time.monotonic() > deadline:
            pytest.fail(f"decompose of {prd_id} was still `pending` after "
                        f"{PENDING_LIMIT_S:g}s, so it has no result to check: {out}")
        time.sleep(0.05)
        r = client.get(f"{url}/jobs/{out['job']}", headers=auth)
        assert r.status_code == 200, r.text
        out = r.json()
    assert out.get("status") not in {"failed", "lost"}, out
    return out

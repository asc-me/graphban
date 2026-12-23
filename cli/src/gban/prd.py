"""`gban prd export --corpus`: freeze an approved baseline for the decompose corpus.

The corpus under `backend/tests/fixtures/prds/` is a fixed input. Each file is one
PRD, named by its id, and the first line records the baseline version it was copied
from. A later revision of the PRD does not change the file. Updating a copy is its
own change, made by running this command again.

The header is the whole of what stops a pasted body. The corpus test refuses a file
that does not start with it, so a partial copy cannot land beside the real ones.
"""
from __future__ import annotations

import re
from pathlib import Path

# The corpus test parses this same line. A change here that the test does not
# accept fails every file this command writes.
_HEADER = "<!-- graphban-corpus {prd_id} baseline {version} -->"
_PRD_ID = re.compile(r"GRPH-P\d+\Z")
_VERSION = re.compile(r"v\d+(?:\.\d+)*\Z")


class ExportError(Exception):
    """The baseline was not written. The message says why, and nothing was created."""


def header_line(prd_id: str, version: str) -> str:
    return _HEADER.format(prd_id=prd_id, version=version)


def corpus_text(prd_id: str, version: str, body: str) -> str:
    """The file bytes: the version header, a blank line, then the whole baseline.

    The body is not split. A corpus PRD has no size limit, and a chunked copy would
    be a different document from the one decompose will be asked to read.
    """
    text = body if body.endswith("\n") else body + "\n"
    return f"{header_line(prd_id, version)}\n\n{text}"


def corpus_path(repo: Path, prd_id: str) -> Path:
    return repo / "backend" / "tests" / "fixtures" / "prds" / f"{prd_id}.md"


def export_corpus(client, repo: Path, prd_id: str) -> Path:
    """GET the approved baseline and write it. Refuses before any write.

    `client.call` is the one HTTP call. A PRD that was never approved comes back
    null, which is not an empty file: an empty file would read as a baseline that
    happened to have no body.
    """
    if not isinstance(prd_id, str) or not _PRD_ID.fullmatch(prd_id):
        raise ExportError(f"{prd_id} is not a PRD id; expected GRPH-Pnnn")
    got = client.call("GET", f"/api/prds/{prd_id}/baseline")
    if not isinstance(got, dict):
        raise ExportError(
            f"{prd_id} has no approved baseline, so there is nothing to freeze")
    version = got.get("version")
    body = got.get("body")
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ExportError(
            f"{prd_id} baseline version {version!r} is not a version the corpus "
            "header can record")
    if not isinstance(body, str) or not body.strip():
        raise ExportError(f"{prd_id} baseline has no body")
    path = corpus_path(repo, prd_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(corpus_text(prd_id, version, body))
    return path

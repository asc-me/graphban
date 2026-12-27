"""Which commit the running gbfleet was built from, and whether the trunk it drains is newer.

GRPH-2916. A drain ran for hours on an install made before a gate fix merged and bounced a
branch for files the fix would have let through. The install and the repo both said
`0.18.78rc14`, because `main` moves without a version bump, so nothing told them apart.
`doctor` compares contents (GRPH-984), but contents carry no order; a commit does.

`fleet/hatch_build.py` loads this file on its own, before the package is installed, so the
top of it imports the standard library only.
"""

from __future__ import annotations

import functools
import subprocess
from pathlib import Path
from typing import NamedTuple

#: The file the build hook writes into the package. Not in the source tree.
STAMP = "_build_commit"
#: Where this package's source sits in its own repository.
PACKAGE = "fleet/src/gbfleet"
#: What a drain runs from that repository: gbfleet, and the gbagent it launches.
SOURCE = "fleet/src"
#: After the sha when the files were not exactly that commit's.
LOCAL = "+local"


class Source(NamedTuple):
    """`commit` is "" when it is not known. That is not "current", and `text` says so."""

    commit: str = ""
    local: bool = False

    @property
    def text(self) -> str:
        if not self.commit:
            return "an unrecorded source commit"
        return f"source commit {self.commit[:12]}" + (
            " with uncommitted changes" if self.local else "")


def _run(cwd: Path | str, *args: str) -> str | None:
    try:
        proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def of_checkout(package: Path) -> Source:
    """The commit of the gbfleet checkout `package` sits in, or an unknown one.

    Only when `package` IS that checkout's own source directory. A virtualenv or an unpacked
    sdist inside some other repository would otherwise answer with that repository's HEAD.
    """
    top = _run(package, "rev-parse", "--show-toplevel")
    if not top or (Path(top) / PACKAGE).resolve() != package.resolve():
        return Source()
    head = _run(package, "rev-parse", "HEAD")
    if not head:
        return Source()
    # An unreadable status is not a clean one.
    return Source(head, _run(top, "status", "--porcelain", "--", SOURCE) != "")


def stamp_text(source: Source) -> str:
    return source.commit + (LOCAL if source.local else "") + "\n"


def of_package(package: Path) -> Source:
    """What `package` was built from: its stamp, else the checkout it is running out of."""
    try:
        said = (package / STAMP).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        said = ""
    if said:
        return Source(said.removesuffix(LOCAL), said.endswith(LOCAL))
    return of_checkout(package)


@functools.cache
def running() -> Source:
    """The commit of the code in this process. Read once: a checkout that moves later does
    not change what is already loaded."""
    return of_package(Path(__file__).resolve().parent)


class TrunkWatch:
    """Compares the running code with the gbfleet source on the trunk a drain drains.

    `look` is called at start and on every tick, and compares only when the ref has moved
    since the last look. A repository with no gbfleet source on its trunk has nothing to say.
    """

    def __init__(self, repo: Path | str, ref: str, source: Source | None = None) -> None:
        self.repo, self.ref = repo, ref
        self.source = running() if source is None else source
        self._seen = ""
        self._unknown = ""

    def look(self) -> str:
        """The line to print now, or ""."""
        if not self.ref:
            return ""
        tip = _run(self.repo, "rev-parse", "--verify", "--quiet", f"{self.ref}^{{commit}}")
        if not tip or tip == self._seen:
            return ""
        self._seen = tip
        if _run(self.repo, "rev-parse", "--verify", "--quiet", f"{tip}:{PACKAGE}") is None:
            return ""
        mine = self.source.commit
        if not mine:
            return self._cannot_tell(tip, "this install does not record its source commit")
        if _run(self.repo, "cat-file", "-e", f"{mine}^{{commit}}") is None:
            return self._cannot_tell(tip, "that commit is not in this clone")
        if _run(self.repo, "diff", "--quiet", mine, tip, "--", SOURCE) is not None:
            return ""
        newer = _run(self.repo, "rev-list", f"{mine}..{tip}", "--", SOURCE)
        if newer is None:
            return self._cannot_tell(tip, "the commits between them could not be read")
        shas = newer.split()
        if not shas:
            return ""  # the running code is ahead of the trunk, not behind it
        return (f"this drain runs gbfleet from {self.source.text}, OLDER than the gbfleet "
                f"source on {self.ref} ({tip[:12]}): {len(shas)} commit(s) there changed "
                f"{SOURCE} since, newest {shas[0][:12]}. Its gates may refuse what a child's "
                "own `gbfleet check-touchpoints` passes. Reinstall gbfleet from the trunk and "
                "restart this drain")

    def _cannot_tell(self, tip: str, why: str) -> str:
        """Said once per reason: a later trunk does not make it any more knowable."""
        if why == self._unknown:
            return ""
        self._unknown = why
        return (f"cannot tell whether this drain's gbfleet ({self.source.text}) is older than "
                f"the gbfleet source on {self.ref} ({tip[:12]}): {why}")

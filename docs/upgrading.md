# Upgrading and rolling back

The exact commands to move **graphban-fleet** (`gbfleet`, `gbagent`), **graphban-cli**
(`gban`) and **the box** (the Graphban server) forward, and to move the two clients back
(GRPH-P128, *Upgrade and rollback*).

Every command here is one you can paste. `<version>` is the only placeholder: a release
number such as `0.18.70`, taken from the package's PyPI release history or from what the
version check printed before you upgraded — `gbfleet --version` for fleet, `uv tool list` or
`brew list --versions gban` for the cli.

`fleet/tests/test_upgrading_doc.py` runs the fleet commands in this file, as written,
against a scratch `uv` tool directory and checks the installed version after each one. Edit
a command here and that test runs the edited command. It also parses every `gbfleet …` and
`gban …` line in a command block against the real command parsers, so a flag that does not
exist cannot be documented here.

## Fleet (graphban-fleet)

Installed with `uv tool install graphban-fleet`, which gives it an environment of its own and
puts `gbfleet` and `gbagent` on your PATH.

### Upgrade

```bash
uv tool install graphban-fleet@latest
gbfleet --version
```

Use `install …@latest`, not `uv tool upgrade`. `uv tool upgrade` keeps the constraint the
tool was installed with, so on a pinned install — including one you rolled back to — it is a
no-op that exits saying "Nothing to upgrade", which reads as confirmation that you are
current (GRPH-984). `install …@latest` replaces the constraint as well as the package.

### Roll back to a pinned version

```bash
uv tool install "graphban-fleet==<version>"
gbfleet --version
```

This replaces the tool's environment with exactly that release and pins it there: a later
`uv tool upgrade` will not move it. Run the **Upgrade** command above to leave the pin.

### Restart a drain without losing its workers

Reinstalling the package does not touch a running supervisor or its children: every child
(a vendor CLI holding a seat) runs in its own process session and outlives the supervisor
that spawned it. The next supervisor on the same clone reads the roster the last one left
(`children.json` beside the repo lock), **attaches** every child whose pid is still alive,
and salvages only the ones that are gone. A restart therefore costs no worker its item.

**A drain installed as a service** (`gbfleet service install …`). The unit runs the absolute
path of the `uv tool` copy, and that path survives a reinstall. `until` exits at the end of
every cycle and the service starts it again after `--every` seconds, so the next cycle
already runs the new version. Nothing else to do; to watch it happen:

```bash
uv tool install graphban-fleet@latest
gbfleet service status
```

`status` lists every drain installed here, whether it is running and its last exit. The cycle
that was running when you reinstalled finishes on the old code; the one after it is the new
version, and it adopts whatever children the old one left running. Do **not** reinstall the
unit to hurry it: `gbfleet service install --name X` with nothing after it only loads a unit
that is not loaded, and does not restart one that is.

**A drain run by hand** (`gbfleet until …` in a terminal). Stop it with Ctrl-C — the
children are not in the terminal's process group, so they keep running — upgrade, and run
the identical `gbfleet until …` command again from the same clone. Its startup log carries
one `adopt` line per child it attached.

Do not run the new supervisor *beside* the old one: there is one lock per clone, and the
second is refused with `RepoLocked` until the first has exited.

## CLI (graphban-cli)

### With uv

```bash
uv tool install graphban-cli@latest
uv tool list
```

To roll back:

```bash
uv tool install "graphban-cli==<version>"
uv tool list
```

The check is the installer's own record: among the tools uv installed, `uv tool list` prints
a `graphban-cli v<version>` line with `- gban` beneath it.

The same rule as fleet applies: `install …@latest` leaves a pin, `uv tool upgrade` does not.
`gban` and `gbfleet` are two packages and are moved separately; `uv tool upgrade --all` moves
both only when neither is pinned.

### With Homebrew

```bash
brew update
brew upgrade asc-me/tap/gban
brew list --versions gban
```

`brew list --versions gban` prints `gban <version>`.

The tap ships the current release only — there is no versioned formula to go back to. To roll
back, swap the Homebrew copy for a pinned `uv` one:

```bash
brew uninstall gban
uv tool install "graphban-cli==<version>"
uv tool list
```

`brew install asc-me/tap/gban` (after `uv tool uninstall graphban-cli`) returns to the tap
once the fixed release is out.

## The box

The server is upgraded from its own UI: **Settings → This box → Updates**
(`/settings/deployment/updates`). **Check for updates**, read the release notes the page
shows, then **Install**. Install is enabled only on a self-hosted box that can apply an
update (the compose host helper or a native install) and only when a newer cut is advertised;
a hosted box has Check and no Install. [settings.md](settings.md#updates) says what each
state means, and [release.md](release.md) how a cut reaches that page.

After the install, the page reads **current** and names the running CalVer.

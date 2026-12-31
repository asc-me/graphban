# Upgrading and rolling back

The exact commands to move **graphban-fleet** (`gbfleet`, `gbagent`), **graphban-cli**
(`gban`) and **the box** (the Graphban server) forward, and to move the two clients back
(GRPH-P128, *Upgrade and rollback*).

Every command here is one you can paste. In the client commands `<version>` is the only
placeholder: a release number such as `0.18.70`, taken from the package's PyPI release history
or from what the version check printed before you upgraded — `gbfleet --version` for fleet,
`uv tool list` or `brew list --versions gban` for the cli. The box's restore steps have three
more (`<calver>`, `<database-url>`, `<maintenance-url>`), each explained where it is used.

`fleet/tests/test_upgrading_doc.py` runs the fleet commands in this file, as written,
against a scratch `uv` tool directory and checks the installed version after each one. Edit
a command here and that test runs the edited command. It also parses every `gbfleet …` and
`gban …` line in a command block against the real command parsers, so a flag that does not
exist cannot be documented here.

## What goes back, and what does not

Rollback is promised for the two clients only.

| | Forward | Back |
|---|---|---|
| Fleet (`gbfleet`, `gbagent`) | `uv tool install graphban-fleet@latest` | reinstall a pinned version |
| CLI (`gban`) | `uv tool install graphban-cli@latest`, or `brew upgrade` | reinstall a pinned version |
| The box | Settings → This box → Updates | never downgraded in place: fixed forward, or restored from the pre-upgrade backup |

Fleet and cli are clients of the box. Neither owns a database and neither runs a migration, so
no schema is involved: reinstalling the pinned version is the whole rollback, and nothing has
to be converted back.

The box is different because upgrading it migrates its database, and no release undoes a
migration. [The box](#the-box) says what to do instead.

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

### Which box a fleet release runs against

A fleet release runs against the box CalVer it was released with **and any later one**. It
does not run against an older box, because a fleet release can depend on server behaviour that
landed in the same cut. Two things follow.

**Upgrade the box first, then fleet.** When fleet is ahead of the box, `gbfleet until` and
`gbfleet up` refuse before registering or spawning anything, exit 2, and name both versions:

```text
this box runs 2026.12.40, older than 2026.12.47, the box version this gbfleet was released
with. Upgrade the box (Settings → This box → Updates) to 2026.12.47 or later, or install the
gbfleet release that shipped with this box (docs/upgrading.md)
```

Either remedy works. Upgrade the box, or roll fleet back to the version you ran before: it ran
against this box, so it still does.

**Rolling fleet back never needs the box touched.** The box only moves forward, and an older
fleet release runs against every later box.

A box whose version cannot be read — a dev build that reports `0.1.0`, a server too old to
report one — is not refused. `gbfleet` says the check could not be made and carries on.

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

**Is this drain running the code you think it is?** Two installs can report one version and
hold different code, because `main` moves without a version bump. A drain's first lines carry
a `gbfleet_source` event naming the commit its gbfleet was built from, and `gbfleet doctor`
prints the same. When the repository it drains is gbfleet's own, a `gbfleet_stale` event says
that the trunk has newer gbfleet source and names both commits, at start and each time a fetch
moves the trunk. Reinstall from the trunk and restart the drain when you see it.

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

### A published secret stops an install

Install from Settings and the native upgrade command check `JWT_SECRET` first. When the new
version would refuse to start (a secret published in this repository on a server other
machines can reach, unless `BIND_ADDRESS` is `127.0.0.1`), nothing is replaced: the page says
why and the running version stays up. Set your own `JWT_SECRET` in the environment file
(`openssl rand -hex 32`) and install again. Changing it signs every person out; API keys keep
working and stored provider keys stay readable, because neither uses this secret. Updating by
hand with compose shows the same refusal in the server log.

### Upgrade

1. **Take a backup** ([below](#back-up-before-install)). Nothing takes one for you.
2. Open **Settings → This box → Updates** (`/settings/deployment/updates`), **Check for
   updates**, and read the release notes the page shows.
3. **Install.**

Install is enabled only on a self-hosted box that can apply an update (the compose host helper
or a native install) and only when a newer cut is advertised. A hosted box has Check and no
Install: whoever hosts it upgrades it, and the rest of this section does not apply.
[settings.md](settings.md#updates) says what each state means, and [release.md](release.md) how
a cut reaches that page.

After the install, the page reads **current** and names the running CalVer.

**A compose box: lines already in `.env` may start to apply.** Earlier releases did not pass
`SIGNUP_MODE`, `SECRET_ENCRYPTION_KEY`, `REQUIRE_STRONG_SECRET`, `APP_BASE_URL`,
`ALLOW_PLACEHOLDER_EMAILS` or the `SMTP_*` settings to the API (the full list is in
[configuration.md](configuration.md)). Read `.env` before you upgrade:

- `SECRET_ENCRYPTION_KEY`: keys saved before this are still stored unencrypted until you save
  them again. Keys saved after it need this value to be read back, so keep it.
- `REQUIRE_STRONG_SECRET=true`: the API now refuses to start on a weak `JWT_SECRET`.
- `SMTP_HOST`: the API now sends mail.
- `SIGNUP_MODE` must be `open`, `invite_only` or `closed`, or the API does not start.

### Back up before Install

The new release migrates the database when it starts, so the backup is a database dump taken
before you click Install. Install does not take it, and neither does the compose helper or the
native upgrader. Write down the CalVer the Updates page names beside the dump: a restore needs
both.

**A compose box**, from the compose directory:

```bash
docker compose exec -T db pg_dump -U agentledger -d agentledger -Fc > graphban-pre-upgrade.dump
docker compose exec -T db pg_restore --list < graphban-pre-upgrade.dump
```

The second command reads the dump back and lists what is in it, so an unreadable file fails now
and not on the day you need it. `agentledger` is the compose default for both the user and the
database; if the box's `.env` sets `POSTGRES_USER` or `POSTGRES_DB`, use those.

**A native box.** The database is the Postgres that `DATABASE_URL` in
`/opt/graphban/current/backend/.env` names:

```bash
pg_dump -Fc -d "<database-url>" > graphban-pre-upgrade.dump
pg_restore --list graphban-pre-upgrade.dump
```

`<database-url>` is that `DATABASE_URL` with the scheme written `postgresql://`. `pg_dump` does
not read the `postgresql+psycopg://` form the box uses as a URL: it takes the whole string for
a database name and fails with a connection error that names neither.

### When a CalVer is bad

**The box is never downgraded in place.** There is no command and no button that puts an older
release on a database a newer one has migrated: Updates only offers a newer cut, and
migrations are only ever run forward. A bad CalVer has two ways out.

**Fix forward.** This is the default. Install the next CalVer that carries the fix, the same
way as any upgrade. Nothing is lost. If what broke is on the client side, roll the client back
(above) and leave the box where it is.

**Restore the pre-upgrade backup.** For a box that cannot wait for the fix. A restore returns
the box to the moment of the dump: everything written since — items, claims, evidence,
memory — is gone. The dump and the release go back together: the database from the dump, and
the CalVer that was running when it was taken (`<calver>` below).

On a compose box, from the compose directory:

```bash
docker compose stop api
docker compose exec -T db pg_restore -U agentledger --clean --if-exists --create -d postgres < graphban-pre-upgrade.dump
```

Stop `api` first. The restore drops and recreates the database, and Postgres refuses to drop
one that still has a connection. Then, from the clone the compose helper deploys from
([release.md](release.md#compose-helper-once-per-box); `~/graphban-src` there, with
`~/agentledger` as the compose directory), deploy the CalVer that took the dump:

```bash
scripts/deploy.sh --local --dir ~/agentledger <calver>
```

That is the command Install runs, given the older tag. It rebuilds, starts `api` again and
prints the api sha, the web sha and the migration the database is at.

On a native box, stop the service — `sudo systemctl stop graphban.service` on Linux,
`sudo launchctl bootout system/dev.graphban.api` on macOS — and restore. (An install made with
`--user-scope` or `--user-domain` stops with `systemctl --user stop graphban.service` or
`launchctl bootout gui/$(id -u)/dev.graphban.api`, and takes the same flag on the `upgrade`
below.)

```bash
pg_restore --clean --if-exists --create -d "<maintenance-url>" graphban-pre-upgrade.dump
```

`<maintenance-url>` is `<database-url>` with the database name replaced by `postgres`. The
restore connects there to drop and recreate the box's database, so its role must be allowed to
do both. Then install the release that took the dump, from that CalVer's tarball
([native-install.md](native-install.md)):

```bash
tar xf graphban-<calver>.tar.gz
python3 graphban-<calver>/scripts/graphban_host.py upgrade --root /opt/graphban --release ./graphban-<calver> --sha "$(cat graphban-<calver>/GIT_SHA)"
```

It starts the service and checks that it came up serving that revision.

After a restore:

- **Updates advertises the bad CalVer again.** Do not Install it; wait for the cut that fixes
  it.
- **A restore is the one time a box's CalVer goes down**, so a fleet release newer than the
  restored box is refused as [above](#which-box-a-fleet-release-runs-against). Roll fleet back
  to the version you ran with that CalVer.

**The native upgrader's own "rolled back" is not a downgrade.** When an incoming release does
not come up serving its own revision, the upgrader puts the previous release tree back by
itself, exits 5 and says `rolled back to the previous release`. That is an install that did
not take. It is not something you can ask for, and it undoes no migration: whatever the
incoming release migrated before it failed stays in the database. If the previous release then
reports `NOT healthy`, the database is ahead of it, and the way out is one of the two above.

### What has been walked

The dump, list and restore commands above were run against a scratch
`pgvector/pgvector:pg16` database — the compose lines as written, in a scratch compose project;
the native lines with a real URL in place of the placeholders — with a migration and new rows
added between the dump and the restore. The restore brought back the old migration marker and
the old rows, removed the table the "new release" had added, and was refused while a connection
was still open. Not walked: a restore of a real box, compose or native, including redeploying
the older CalVer.

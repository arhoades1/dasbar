# dasbar

**D**ocker **A**tomic **S**napshots, **B**ackups, **A**nd **R**ecovery.

Whole-stack Docker Compose backup and recovery. dasbar pauses a stack, takes an atomic ZFS snapshot of its volumes, unpauses it immediately, then backs the frozen snapshot up with restic. Downtime is bounded by snapshot time, not data size.

Stacks that share a ZFS dataset, or that declare a dependency on each other, are backed up together as one coordinated group.

**Status:** early development. `backup`, `restore`, `list`, `recover`, `stacks`, `inspect`, and `config validate` are implemented; `verify` is a stub that exits with "not implemented". `backup` and `restore` have not yet been verified on a real ZFS host. See [architecture.md](docs/architecture.md) for the design and phase plan, and [cli-and-config.md](docs/cli-and-config.md) for the config schema and command flows.

## Install

Requires Python 3.11+.

```
pip install -e '.[dev]'
dasbar --version
```

## Running in Docker

Build the image:

```
docker compose build
```

Run any command through compose:

```
docker compose run --rm dasbar --version
docker compose run --rm dasbar backup my-stack --dry-run
```

`backup`, `restore`, `list` and `config validate` read their settings from environment variables (see Configuration below); put them in a `.env` file next to the compose file (see [.env.example](.env.example)). `--version` needs none.

dasbar is a CLI, not a service; this compose file runs one command per `run`. (The Arcane test runner instead idles so you can shell in.) For scheduled backups, run the same `docker compose run` line from host cron, once per backup group (not once per member stack).

The base [docker-compose.yml](docker-compose.yml) works on any Docker host. It mounts the Docker socket, `/etc/dasbar` (read-only config) and `/var/lib/dasbar` (in-flight journal). On a ZFS host, layer on the overlay that adds host PID and `/dev/zfs`:

```
docker compose -f docker-compose.yml -f docker-compose.zfs.yml run --rm dasbar backup my-stack --dry-run
```

To run without Docker group membership issues, add yourself to the group once: `sudo usermod -aG docker $USER`, then log out and back in.

## Commands

Global flags on every command: `--config PATH` (optional config file; default `/etc/dasbar/config.toml`, also `DASBAR_CONFIG`), `-v/--verbose`, `--version`.

| Command | Status | Description |
|---|---|---|
| `dasbar backup <stack> --dry-run` | implemented | Shows the backup plan without pausing or changing anything |
| `dasbar backup <stack>` | implemented | Pauses the stack's group, snapshots atomically, backs up each member with restic, prunes; `--init-repo` creates the restic repository on first use |
| `dasbar restore <stack>` | implemented | Restores a stack in place (and its whole group, if it was a group backup), after a safety snapshot of the current data |
| `dasbar list [stack]` | implemented | Lists backups, queried live from restic; `--group ID` and `--json` narrow and format the output |
| `dasbar verify <stack>` | stub | Checks repo integrity and manifests; `--deep` does a scratch restore and boot |
| `dasbar inspect <stack>` | implemented | Read-only view of the resolved stack, dataset mapping and backup group |
| `dasbar recover` | implemented | Cleans up after a killed run: unpauses containers and drops the snapshot of a backup, or rolls back and restarts the stacks of a restore; `--dry-run` only lists them |
| `dasbar stacks` | implemented | Lists the Compose stacks on this host and whether each is enabled for backup (`dasbar.enable`) |
| `dasbar config validate` | implemented | Validates the effective settings (environment variables over the optional config file) and checks the password file and local repo directory |

### `backup --dry-run`

```
dasbar backup <stack> --dry-run [--confirm-group-size]
```

Loads the settings, discovers the stack and its `dasbar.*` labels from Docker, works out its backup group, and prints:

- **Group:** the member stacks, and why each is linked (shared host path/dataset, or a declared `dasbar.depends_on` label)
- **Dependency tree and order:** the stacks (and, inside a stack, the services) as a tree, then the order a real run would pause the running containers (dependents first, in layers; entries on one line run in parallel)
- **Volumes:** each volume's host path and, when ZFS is available, its dataset
- **Steps:** what a real run would do, in order (omitted when something blocks it, so a refused plan never shows a snapshot call)
- **Warnings and blockers:** anything that would make a real run refuse to proceed

It exits 1 if there are blockers: a stack in the group that isn't enabled (`dasbar.enable`), a bad or unknown `dasbar.*` label, a dependency loop (`a -> b -> a`, shown with the path), a `dasbar.depends_on` naming a stack that isn't running anywhere, a volume inside a dataset rather than at its root, a volume not on any dataset, or a group larger than `groups.confirm_size_threshold` (override with `--confirm-group-size`).

Without ZFS, dataset checks are skipped, and stacks are only grouped by identical host path.

### `restore`

```
dasbar restore <stack> [--snapshot ID | --at TIME] [--dry-run] [--yes] [--timeout SECONDS]
```

Restores the newest backup of a stack, or the one named by `--snapshot` (an ID or unique prefix from `dasbar list`) or `--at` (the newest at or before an ISO 8601 time, UTC unless an offset is given). A group backup is restored as a whole, so every member returns to the same instant.

The restore happens in place. dasbar stops the group's running containers (dependents first), takes a ZFS safety snapshot of every dataset it is about to overwrite, restores each dataset from restic (deleting files that are not in the backup), then starts the containers again (dependencies first, waiting for each to be running, and healthy if it has a healthcheck). If any dataset fails to restore, every dataset is rolled back to the safety snapshot and the containers are started again. After a successful restore the safety snapshot is kept so the restore can be undone; dasbar prints the `zfs rollback` and `zfs destroy` commands for it.

The stacks must still exist: dasbar does not create containers, so a stack that is gone has to be redeployed first. `--dry-run` prints the plan and every blocker without changing anything, for example a paused container, a dataset that is no longer at its mountpoint or is not visible inside the dasbar container, another filesystem mounted inside a dataset, or a stack outside the group using one of its datasets. Without `--yes` it asks for confirmation, and it refuses when there is no terminal to ask on.

### `inspect`

```
dasbar inspect <stack> [--json]
```

Shows what dasbar already knows about a single stack, without computing a backup plan: its containers and `dasbar.*` labels, each volume's dataset mapping, and the backup group it would be pulled into. Unlike `backup --dry-run`, it never computes pause/resume ordering or retention, never generates a snapshot tag, and never reports the blockers that would stop a real run from proceeding — it's a lookup, not a rehearsal of what a backup would do. Always exits 0; any `dasbar.depends_on` pointing at a stack that doesn't exist is reported under "Problems" rather than causing a failure.

### Per-stack settings: labels

Everything specific to a stack is a `dasbar.*` label on any service in its compose file:

```yaml
services:
  db:
    labels:
      dasbar.enable: "true"                   # opt in: stacks without this are never touched
      dasbar.depends_on: "postgres-shared"    # stacks that must be backed up jointly with this one
      dasbar.retention.keep_daily: "14"       # optional; also keep_weekly, keep_monthly
```

- **Opt-in:** only stacks with `dasbar.enable: "true"` are backed up, and every stack in a backup group must be enabled, or the run refuses and names the one that isn't. `dasbar stacks` shows what is enabled.
- **Dependencies:** `dasbar.depends_on` is a comma-separated list of stack (Compose project) names, and backing up either stack then pulls in the other. If a named stack has no containers on the host, the backup refuses rather than proceeding with an incomplete group.
- **Strict:** any other `dasbar.*` label is an error, so a typo can't silently drop a dependency.
- **Ordering:** stack order comes from `dasbar.depends_on`; service order inside a stack comes from Compose's own `depends_on`, which dasbar reads from the containers. See **Dependency ordering** in [docs/architecture.md](docs/architecture.md).

dasbar reads these through the Docker API, like everything else it discovers, so it works the same however the stack was deployed (Arcane, Portainer, Dockge or `docker compose`) and never needs access to compose files. Labels are set when a container is created, so a change takes effect after the stack is redeployed.

## Trying it locally

[testing/stacks/](testing/stacks/) holds four small stacks. Three exercise grouping: `dasbar-test-cache` (Redis), `dasbar-test-app` (nginx and Postgres, declares a dependency on the cache), and `dasbar-test-sibling` (mounts the cache's data directory). Backing up any of them yields one group of all three. The fourth, `dasbar-test-subdir`, is deliberately misconfigured (see below). Stack data lives under `testing/stacks/data/` unless `DASBAR_TEST_DATA` says otherwise.

```
testing/stacks.sh up
docker compose -f docker-compose.yml -f docker-compose.test.yml \
    run --rm dasbar backup dasbar-test-app --dry-run
testing/stacks.sh down
```

[docker-compose.test.yml](docker-compose.test.yml) sets restic's environment variables to use a local repo in `testing/repo/`.

## Testing on a ZFS host

The dry run checks each volume against real datasets, so the test stacks need a matching layout. Replace `tank` with your pool. The stack data goes outside the git checkout, under one root that `DASBAR_TEST_DATA` points at.

**1. Create the datasets.** Children inherit their mountpoint from the parent, so these mount at `/mnt/tank/dasbar-test/...` (adjust if your pool mounts elsewhere). `-p` also creates the intermediate `app` and `cache` datasets.

```
zfs create tank/dasbar-test
zfs create -p tank/dasbar-test/app/html
zfs create tank/dasbar-test/app/pgdata
zfs create tank/dasbar-test/app/pgwal
zfs create -p tank/dasbar-test/cache/redis
```

| Dataset | Used by | Exercises |
|---|---|---|
| `app/html`, `app/pgdata`, `app/pgwal` | `dasbar-test-app` | one stack with several volumes, each on its own dataset (one atomic snapshot later) |
| `cache/redis` | `dasbar-test-cache` and `dasbar-test-sibling` | two stacks on one dataset, so they must form a group |
| *(none: `subdir/inner` is a plain directory in `tank/dasbar-test`)* | `dasbar-test-subdir` | the misconfigured case: a volume inside a dataset instead of at its root |

`dasbar-test-app` also carries a `dasbar.depends_on: dasbar-test-cache` label, which covers the declared-dependency link.

**2. Start the stacks** from the repo root:

```
DASBAR_TEST_DATA=/mnt/tank/dasbar-test testing/stacks.sh up
```

**3. Check the container can see ZFS.** If this fails, the dry run will warn "ZFS check failed" and skip dataset checks. A version mismatch between the image's `zfs` tools and the host kernel module is the likely cause.

```
docker compose -f docker-compose.yml -f docker-compose.zfs.yml run --rm --entrypoint zfs dasbar list
```

**4. Run the dry runs.** Three compose files are layered: base, ZFS access, and the test config with its local repo.

```
alias dasbar-test='docker compose -f docker-compose.yml -f docker-compose.zfs.yml -f docker-compose.test.yml run --rm dasbar'
dasbar-test config validate
dasbar-test backup dasbar-test-app --dry-run
dasbar-test backup dasbar-test-subdir --dry-run
```

Expected:
- `dasbar-test-app`: a group of `app`, `cache` and `sibling`, with the cache/sibling link reported as `share dataset tank/dasbar-test/cache/redis`, every volume on its own dataset, and no blockers (exit 0).
- `dasbar-test-subdir`: a blocker saying the volume is a subdirectory of dataset `tank/dasbar-test` (exit 1).

The dry run only reads dataset properties. A real `backup` (without `--dry-run`) creates a snapshot of each dataset in the group and destroys it once the backup has been sent to restic; pass `--init-repo` the first time to create the repository in `testing/repo/`.

## Running the test stacks from Arcane

Arcane deploys one compose file per project from a git repo, so the test stacks and a dry-run runner are set up as separate projects. Create the datasets from the section above first (Arcane doesn't do that), and note that I haven't been able to check Arcane's UI, so field names may differ slightly.

**1. Add this repo** as a git source in Arcane (branch `main`).

**2. Create four projects** from these compose paths, one env value each. Name each project exactly as shown: dasbar finds stacks by their Compose project name, and `dasbar.depends_on` uses these names.

| Project name | Compose path |
|---|---|
| `dasbar-test-cache` | `testing/stacks/cache/docker-compose.yml` |
| `dasbar-test-app` | `testing/stacks/app/docker-compose.yml` |
| `dasbar-test-sibling` | `testing/stacks/sibling/docker-compose.yml` |
| `dasbar-test-subdir` | `testing/stacks/subdir/docker-compose.yml` |

Each needs the env from [testing/stacks/.env.example](testing/stacks/.env.example), set in the project's env editor (or once, if your Arcane version has global variables):

```
DASBAR_TEST_DATA=/mnt/tank/dasbar-test
```

The stacks refuse to deploy without it, on purpose, rather than falling back to a relative path inside Arcane's own directory.

**3. Create a fifth project** from `testing/dasbar-runner/docker-compose.yml`, named `dasbar-test-runner`, with the env from [testing/dasbar-runner/.env.example](testing/dasbar-runner/.env.example), which is one variable:

| Variable | Meaning |
|---|---|
| `DASBAR_TEST_REPO` | existing host directory for the local backup repo |

The runner container idles (named `dasbar-runner`) so you can shell in and run dasbar by hand, from Arcane's container terminal or on the host:

```
docker exec -it dasbar-runner bash
dasbar config validate
dasbar backup dasbar-test-app --dry-run
dasbar backup dasbar-test-subdir --dry-run
```

It pulls the image from the Gitea registry (`git.bippythefrog.com/arhoades/dasbar:latest`), so that image must be published first (see below); if the package is private, add registry credentials for `git.bippythefrog.com` in Arcane's registry settings.

If the dry run says `No Compose stack named ... Discovered stacks: ...`, Arcane named a project differently from what's expected: rename it to match the list. If it refuses because a `dasbar.depends_on` names a stack that wasn't found, that stack isn't deployed yet, or its project name differs from the label.

## Publishing the image

Arcane pulls the image rather than building it, so it has to be pushed to the Gitea registry after any code change. See [docs/development.md](docs/development.md) for the login, build, push and deploy steps.

## Configuration

**Global settings** are environment variables; put them in a `.env` file for compose (see [.env.example](.env.example)) or your stack manager's env editor. The repo uses restic's own names, so an existing restic setup works unchanged:

| Variable | Meaning |
|---|---|
| `RESTIC_REPOSITORY` | the restic repo; a plain path like `/srv/backups/dasbar` is a local repo (bind-mount it in Docker) |
| `RESTIC_PASSWORD_FILE` or `RESTIC_PASSWORD_COMMAND` | how to get the repo password (exactly one). An inline `RESTIC_PASSWORD` is deliberately not supported |
| `DASBAR_RETENTION_KEEP_DAILY` / `_WEEKLY` / `_MONTHLY` | default retention (7 / 4 / 6) |
| `DASBAR_GROUPS_CONFIRM_SIZE_THRESHOLD` | groups pausing more containers than this need `--confirm-group-size` (default 5) |

The full list, and an optional TOML file that holds the same settings (environment variables override it), are in [docs/cli-and-config.md](docs/cli-and-config.md) and [examples/config.toml](examples/config.toml). Check the result with `dasbar config validate`.

**Per-stack settings** are the labels described above, not part of this configuration.

The test setup uses a local repo at `testing/repo/` with a throwaway password command; see [docker-compose.test.yml](docker-compose.test.yml).

## Tests

```
pytest
```

# dasbar

Whole-stack Docker Compose backup and recovery. dasbar pauses a stack, takes an atomic ZFS snapshot of its volumes, unpauses it immediately, then backs the frozen snapshot up with restic. Downtime is bounded by snapshot time, not data size.

Stacks that share a ZFS dataset, or that declare a dependency on each other, are backed up together as one coordinated group.

**Status:** early development. Only `backup --dry-run` and `config validate` are implemented; every other command is a stub that exits with "not implemented". See [architecture.md](docs/architecture.md) for the design and phase plan, and [cli-and-config.md](docs/cli-and-config.md) for the config schema and command flows.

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

`backup` reads `/etc/dasbar/config.toml` from the host (see Configuration below); `--version` doesn't need it.

dasbar is a CLI, not a service; this compose file runs one command per `run`. (The Arcane test runner instead idles so you can shell in.) For scheduled backups, run the same `docker compose run` line from host cron, once per backup group (not once per member stack).

The base [docker-compose.yml](docker-compose.yml) works on any Docker host. It mounts the Docker socket, `/etc/dasbar` (read-only config) and `/var/lib/dasbar` (in-flight journal). On a ZFS host, layer on the overlay that adds host PID and `/dev/zfs`:

```
docker compose -f docker-compose.yml -f docker-compose.zfs.yml run --rm dasbar backup my-stack --dry-run
```

To run without Docker group membership issues, add yourself to the group once: `sudo usermod -aG docker $USER`, then log out and back in.

## Commands

Global flags on every command: `--config PATH` (default `/etc/dasbar/config.toml`), `-v/--verbose`, `--version`.

| Command | Status | Description |
|---|---|---|
| `dasbar backup <stack> --dry-run` | implemented | Shows the backup plan without pausing or changing anything |
| `dasbar backup <stack>` | stub | Pauses the stack's group, snapshots atomically, backs up each member with restic, prunes |
| `dasbar restore <stack>` | stub | Restores a stack (and its whole group, if it was a group backup) from a backup |
| `dasbar list [stack]` | stub | Lists backups, queried live from restic |
| `dasbar verify <stack>` | stub | Checks repo integrity and manifests; `--deep` does a scratch restore and boot |
| `dasbar inspect <stack>` | stub | Read-only view of the resolved stack, dataset mapping and backup group |
| `dasbar recover` | stub | Unpauses containers and cleans up snapshots left by a killed run |
| `dasbar config validate` | implemented | Validates `config.toml` against the schema and checks the password file, local repo directory and file mode |

### `backup --dry-run`

```
dasbar backup <stack> --dry-run [--confirm-group-size]
```

Loads the config, discovers the stack from its Compose labels, works out its backup group, and prints:

- **Group:** the member stacks, and why each is linked (shared host path/dataset, or a declared `x-dasbar depends_on`)
- **Volumes:** each volume's host path and, when ZFS is available, its dataset
- **Steps:** what a real run would do, in order
- **Warnings and blockers:** anything that would make a real run refuse to proceed

It exits 1 if there are blockers: a stack in the group that isn't enabled in the config, a volume inside a dataset rather than at its root, a volume not on any dataset, or a group larger than `groups.confirm_size_threshold` (override with `--confirm-group-size`).

Without ZFS, dataset checks are skipped, and stacks are only grouped by identical host path.

### Declaring dependencies

Consistency links that can't be detected from the filesystem are declared in the stack's compose file:

```yaml
x-dasbar:
  depends_on: [postgres-shared]
```

Backing up either stack then pulls in the other. dasbar reads this from the compose file path Docker recorded for the stack, so that file must be readable from wherever dasbar runs.

## Trying it locally

[testing/stacks/](testing/stacks/) holds four small stacks. Three exercise grouping: `dasbar-test-cache` (Redis), `dasbar-test-app` (nginx and Postgres, declares a dependency on the cache), and `dasbar-test-sibling` (mounts the cache's data directory). Backing up any of them yields one group of all three. The fourth, `dasbar-test-subdir`, is deliberately misconfigured (see below). Stack data lives under `testing/stacks/data/` unless `DASBAR_TEST_DATA` says otherwise.

```
testing/stacks.sh up
docker compose -f docker-compose.yml -f docker-compose.test.yml \
    run --rm dasbar backup dasbar-test-app --dry-run
testing/stacks.sh down
```

[docker-compose.test.yml](docker-compose.test.yml) swaps in the test config, mounts the local repo directory, and mounts the test stacks' compose files at the same absolute path Docker recorded, so the `x-dasbar` declaration can be read. Without it the dry run warns that it couldn't check.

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

`dasbar-test-app` also declares `x-dasbar depends_on` the cache stack, which covers the declared-dependency link.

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

`config validate` will warn that `testing/config/config.toml` isn't mode 0600, because git doesn't preserve permissions. `chmod 600 testing/config/*` clears it. Nothing writes to the pool yet except the stacks' own data: snapshots aren't implemented, so the dry run only reads dataset properties.

## Running the test stacks from Arcane

Arcane deploys one compose file per project from a git repo, so the test stacks and a dry-run runner are set up as separate projects. Create the datasets from the section above first (Arcane doesn't do that), and note that I haven't been able to check Arcane's UI, so field names may differ slightly.

**1. Add this repo** as a git source in Arcane (branch `main`).

**2. Create four projects** from these compose paths, one env value each. Name each project exactly as shown: dasbar finds stacks by their Compose project name, and both the config and `x-dasbar depends_on` use these names.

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

**3. Create a fifth project** from `testing/dasbar-runner/docker-compose.yml`, named `dasbar-test-runner`, with the env from [testing/dasbar-runner/.env.example](testing/dasbar-runner/.env.example):

| Variable | Meaning |
|---|---|
| `DASBAR_TEST_REPO` | existing host directory for the local backup repo |
| `DASBAR_TEST_COMPOSE_DIR` | where Arcane keeps project compose files on the host, so dasbar can read the `x-dasbar` declarations; mounted at the same path in the container |

Find `DASBAR_TEST_COMPOSE_DIR` from the `com.docker.compose.project.config_files` label on a running test container (Arcane's container view, or `docker inspect`), and use the directory that holds the per-project folders.

The runner container idles (named `dasbar-runner`) so you can shell in and run dasbar by hand, from Arcane's container terminal or on the host:

```
docker exec -it dasbar-runner bash
dasbar config validate
dasbar backup dasbar-test-app --dry-run
dasbar backup dasbar-test-subdir --dry-run
```

It pulls the image from the Gitea registry (`git.bippythefrog.com/arhoades/dasbar:latest`), so that image must be published first (see below); if the package is private, add registry credentials for `git.bippythefrog.com` in Arcane's registry settings. Its inline config needs Compose 2.23.1 or newer.

If the dry run says `No Compose stack named ... Discovered stacks: ...`, Arcane named a project differently from what's expected: rename it to match the list. If it warns that a compose file "is not readable", `DASBAR_TEST_COMPOSE_DIR` is wrong.

## Publishing the image

Arcane pulls the image rather than building it, so it has to be in the registry. Log in once (`docker login git.bippythefrog.com`, using a Gitea token with `write:package`), then after any code change:

```
docker build -t git.bippythefrog.com/arhoades/dasbar:latest .
docker push git.bippythefrog.com/arhoades/dasbar:latest
```

Redeploy the runner project afterwards; Arcane may need to be told to pull the new `latest`.

## Configuration

Copy [examples/config.toml](examples/config.toml) to `/etc/dasbar/config.toml` (mode `0600`) and check it with `dasbar config validate`. The full schema is in [docs/cli-and-config.md](docs/cli-and-config.md). Two things to know:

- **Stacks are opt-in.** Only stacks with a `[stacks.<name>]` table can be backed up, and every stack in a backup group must be enabled, or the run refuses and names the missing one.
- **Local repos work.** `repo.location` takes any restic repo string, so a plain directory like `/srv/backups/dasbar` is a local repo. A password file is still required, and in Docker the directory must be bind-mounted in.

The test stacks use [testing/config/config.toml](testing/config/config.toml), which points at a local repo in `testing/repo/`.

## Tests

```
pytest
```

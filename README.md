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

dasbar is a one-shot CLI, not a service. For scheduled backups, run the same `docker compose run` line from host cron, once per backup group (not once per member stack).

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

[testing/stacks/](testing/stacks/) holds three small stacks that exercise grouping: `dasbar-test-cache` (Redis), `dasbar-test-app` (nginx and Postgres, declares a dependency on the cache), and `dasbar-test-sibling` (mounts the cache's data directory). Backing up any of them yields one group of all three.

```
testing/stacks.sh up
docker compose -f docker-compose.yml -f docker-compose.test.yml \
    run --rm dasbar backup dasbar-test-app --dry-run
testing/stacks.sh down
```

[docker-compose.test.yml](docker-compose.test.yml) swaps in the test config, mounts the local repo directory, and mounts the test stacks' compose files at the same absolute path Docker recorded, so the `x-dasbar` declaration can be read. Without it the dry run warns that it couldn't check.

## Configuration

Copy [examples/config.toml](examples/config.toml) to `/etc/dasbar/config.toml` (mode `0600`) and check it with `dasbar config validate`. The full schema is in [docs/cli-and-config.md](docs/cli-and-config.md). Two things to know:

- **Stacks are opt-in.** Only stacks with a `[stacks.<name>]` table can be backed up, and every stack in a backup group must be enabled, or the run refuses and names the missing one.
- **Local repos work.** `repo.location` takes any restic repo string, so a plain directory like `/srv/backups/dasbar` is a local repo. A password file is still required, and in Docker the directory must be bind-mounted in.

The test stacks use [testing/config/config.toml](testing/config/config.toml), which points at a local repo in `testing/repo/`.

## Tests

```
pytest
```

# dasbar — configuration, CLI reference, and end-to-end flows

Companion to `architecture.md`. That file explains *why* the system is shaped this way; this one nails down the concrete config schema, the full command surface, and the request-to-completion flow for each command.

## Configuration

There are two kinds of settings, kept in different places:

- **Global settings** (where backups go, defaults) are **environment variables**, loaded and validated by `config.py` (Pydantic, same approach as every other schema in this tool). An **optional** `/etc/dasbar/config.toml` (or `--config PATH` / `DASBAR_CONFIG`) can hold the same settings; environment variables override it, and dasbar runs with no file at all.
- **Per-stack settings** are **`dasbar.*` labels** on the stack's own containers.

### Global settings

| Environment variable | TOML key | Default | Meaning |
|---|---|---|---|
| `RESTIC_REPOSITORY` | `repo.location` | required | Any restic repository string. An absolute path is a local repo, e.g. for testing |
| `RESTIC_PASSWORD_FILE` | `repo.password_file` | | Path to the repo password file |
| `RESTIC_PASSWORD_COMMAND` | `repo.password_command` | | Command that prints the password. Exactly one of file/command is required |
| `DASBAR_SNAPSHOT_TAG_PREFIX` | `snapshot.tag_prefix` | `dasbar` | zfs tag: `<dataset>@dasbar-<stack>-<timestamp>`; a restore's safety snapshot is `<dataset>@dasbar-pre-restore-<stack>-<timestamp>` |
| `DASBAR_RESTORE_DATASET_ROOT` | `snapshot.restore_dataset_root` | unset | Reserved for `verify --deep`'s scratch restore; `restore` itself restores in place and does not use it |
| `DASBAR_IMAGES_ARCHIVE_BY_DEFAULT` | `images.archive_by_default` | `true` | `docker save` into the backup, not just a digest pin |
| `DASBAR_IMAGES_ARCHIVE_SIZE_LIMIT_MB` | `images.archive_size_limit_mb` | `2048` | Above this, fall back to digest-pull unless overridden |
| `DASBAR_RETENTION_KEEP_DAILY` / `_WEEKLY` / `_MONTHLY` | `retention.keep_daily` / `keep_weekly` / `keep_monthly` | `7` / `4` / `6` | Default retention for every stack |
| `DASBAR_GROUPS_CONFIRM_SIZE_THRESHOLD` | `groups.confirm_size_threshold` | `5` | Backup groups pausing more containers than this need `--confirm-group-size` |

The optional file looks like this ([examples/config.toml](../examples/config.toml)):

```toml
[repo]
location = "sftp:backup-host:/repos/dasbar"
password_file = "/etc/dasbar/restic-password"   # or password_command = "..."

[retention]
keep_daily = 7
keep_weekly = 4
keep_monthly = 6

[groups]
confirm_size_threshold = 5
```

Notes:
- Empty environment variables are ignored. An environment-supplied password source replaces the file's, instead of clashing with it.
- `RESTIC_PASSWORD` (an inline secret) is deliberately not supported. Use a file or a command. If the file exists, keep it mode `0600`.
- A local repo needs no special mode: restic accepts a plain directory path. The password source is still required. When dasbar runs in a container, the directory must be bind-mounted into it.
- Unknown keys are errors, so a misspelled setting can't be silently ignored, and errors name the environment variable that would fix them.
- Nothing here duplicates state that restic/ZFS/Docker already own — these are exclusively dasbar's own operating parameters, per **Local state & configuration** in `architecture.md`.

### Per-stack labels

Set on any service of the stack in its compose file; values are merged across the stack's containers.

```yaml
services:
  db:
    labels:
      dasbar.enable: "true"
      dasbar.depends_on: "postgres-shared,redis-shared"
      dasbar.retention.keep_daily: "14"
```

| Label | Meaning |
|---|---|
| `dasbar.enable` | `"true"` opts the stack in (also `1`, `yes`, `on`; case-insensitive). Without it the stack is never backed up. Conflicting values across containers are an error |
| `dasbar.depends_on` | Comma-separated stack (Compose project) names that must be backed up jointly with this one. A name that matches no stack on the host is an error |
| `dasbar.retention.keep_daily` / `keep_weekly` / `keep_monthly` | Whole number, 0 or more; overrides the global default for this stack, key by key |

Notes:
- The name is the Compose project name, which is whatever the stack manager deployed it as (`dasbar stacks` shows the names dasbar sees).
- Backup groups are all-or-nothing: every member of a group must be enabled. If a stack's group pulls in a stack that isn't (through a shared dataset or a `dasbar.depends_on` label), the run refuses and names it. Silently pausing a stack you didn't opt in, or silently leaving it out of the snapshot, would each break a guarantee.
- Any other `dasbar.*` label is rejected, so a typo can't silently drop a dependency, and an unparsable value is an error.
- Labels are read through the Docker API, so this works the same under Arcane, Portainer, Dockge or plain `docker compose`. They are set when a container is created: a change takes effect after the stack is redeployed.

## CLI command reference

Global flags on every command: `--config PATH` (optional; default `/etc/dasbar/config.toml`, also `DASBAR_CONFIG`), `-v/--verbose`, `--version`.

| Command | Args | Key flags | What it does | Modules touched |
|---|---|---|---|---|
| `dasbar backup <stack>` | stack name | `--dry-run`, `--confirm-group-size`, `--init-repo` | Resolves the stack's BackupGroup, pauses+snapshots it atomically, backs up each member via restic, prunes | config, discovery, groups, docker_ctl, state, snapshot/zfs_backend, backup, manifest, retention |
| `dasbar restore <stack>` | stack name | `--snapshot ID` \| `--latest` (default) \| `--at TIMESTAMP`, `--dry-run`, `--yes`, `--timeout SECONDS` | Restores a stack in place — and its whole group, if the chosen backup was a group backup — after a safety snapshot of the current data | config, backup, manifest, discovery, snapshot/zfs_backend, docker_ctl, state, restore |
| `dasbar list [stack]` | optional stack filter | `--json`, `--group GROUP_ID` | Lists backups, queried live from restic (tags + manifest sidecars) — never a local index | config, backup |
| `dasbar verify <stack>` | stack name | `--snapshot ID`, `--deep` | `restic check` + manifest schema validation; `--deep` adds a scratch restore-and-boot | config, backup, manifest, restore |
| `dasbar inspect <stack>` | stack name | `--json` | Read-only: shows the resolved StackDescriptor, dataset mapping, and computed BackupGroup — no pause, no snapshot | discovery, groups, snapshot/zfs_backend |
| `dasbar recover` | none | `--dry-run` | Finds orphaned journal entries. For a backup: unpauses the containers they name and destroys orphaned snapshots. For a restore: rolls a half-finished restore back to its safety snapshot, then starts the containers it stopped | state, docker_ctl, snapshot/zfs_backend |
| `dasbar stacks` | none | — | Read-only: lists every Compose stack on the host, whether it is enabled (`dasbar.enable`), and its declared dependencies and label problems | discovery |
| `dasbar config validate` | none | — | Validates the effective global settings (environment variables over the optional config.toml), reports errors, no side effects | config |

## End-to-end flows

### `dasbar backup <stack>`

```mermaid
flowchart TD
    A["dasbar backup &lt;stack&gt;"] --> B["Load + validate global settings\n(env over optional config.toml)"]
    B --> B2{"Stack labeled\ndasbar.enable?"}
    B2 -- No --> B3["Refuse: stack is not enabled"]
    B2 -- Yes --> C["Discover stack via Compose labels\n(Docker API only) → StackDescriptor"]
    C --> D[Resolve each volume's real host path]
    D --> E{Path is exactly\na ZFS dataset mountpoint?}
    E -- No --> E1["Fail loudly:\npath is a subdirectory of a shared dataset"]
    E -- Yes --> F["groups.py: scan host for dataset-sharing\n+ declared dasbar.depends_on labels"]
    F --> G[Compute BackupGroup transitive closure]
    G --> G2{Every group member\nenabled, no label problems,\nno missing dependency\nor dependency loop?}
    G2 -- No --> G3["Refuse: name the members\nor labels at fault"]
    G2 -- Yes --> H{Group size over\nconfig threshold?}
    H -- "Yes, no --confirm-group-size" --> H1["Abort:\nrerun with --confirm-group-size"]
    H -- "No / confirmed" --> I["state.py: write journal entry\n(pre-pause)"]
    I --> J["docker_ctl: pause in dependency order\n(dependents first, layer by layer)"]
    J --> K["zfs snapshot ds1@tag ds2@tag ...\n(single atomic call)"]
    K --> L["docker_ctl: unpause, dependencies first\n(guaranteed via finally)"]
    L --> M["state.py: update journal\n(snapshot done, unpaused)"]
    M --> N["For each group member:\nrestic backup --json from resolve_path()"]
    N --> O["docker inspect digests;\narchive image or record digest per policy"]
    O --> P["Build Manifest\n(restic snapshot id, zfs refs, digests, group_id)"]
    P --> Q["restic tag + manifest sidecar\nbacked up alongside stack data"]
    Q --> R{All group members'\nrestic backups done?}
    R -- No --> N
    R -- Yes --> S["retention.py: destroy\nthe shared zfs snapshot"]
    S --> T["retention.py: restic forget --prune\nper stack, per its own policy"]
    T --> U["state.py: clear journal entry"]
    U --> V["Exit 0"]

    J -.->|process killed before L| X["Orphaned journal entry\n(containers still paused)"]
    K -.->|process killed before L| X
    X -.-> Y["Next 'dasbar recover' run\nunpauses + cleans up"]
```

### `dasbar restore <stack>`

Restores in place: the stacks must still exist on the host, and dasbar stops and starts their existing containers rather than creating any. Whatever deployed a stack (Arcane, Portainer, `docker compose`) therefore stays in charge of its definition, and dasbar never needs the Compose CLI or the compose files. A stack that no longer exists has to be redeployed first; the restore refuses and names the compose file recorded in the backup's manifest.

```mermaid
flowchart TD
    A["dasbar restore &lt;stack&gt; [--snapshot/--latest/--at]"] --> B[Load global settings]
    B --> C["restic snapshots --tag stack:&lt;stack&gt;:\nchoose the backup, read its manifest sidecar"]
    C --> D["Find every group member's backup\nfrom the same run (shared group_id)"]
    D --> D1{All present?}
    D1 -- No --> D2["Refuse: the group cannot be\nrestored to one instant"]
    D1 -- Yes --> E["Discover the stacks as they are now;\ncheck each dataset still has its mountpoint,\nis visible to dasbar, has nothing mounted\ninside it, and is not used outside the group"]
    E --> F{Blockers?}
    F -- Yes --> F1["Refuse, naming each one"]
    F -- No --> G{"--yes, or the user\nconfirms the overwrite?"}
    G -- No --> G1[Abort]
    G -- Yes --> H["state.py: write journal entry\n(operation: restore)"]
    H --> I["docker_ctl: stop running containers,\ndependents first"]
    I --> J["zfs snapshot ds1@pre-restore ds2@pre-restore ...\n(safety copy, single atomic call)"]
    J --> K["restic restore &lt;id&gt;:&lt;staged path&gt;\n--target &lt;mountpoint&gt; --delete\n(once per dataset)"]
    K -- "a dataset fails" --> K1["zfs rollback every dataset,\ndestroy the safety snapshot,\nstart the containers again"]
    K1 --> K2["Exit 1: nothing changed"]
    K --> L["docker_ctl: start the containers,\ndependencies first; each service layer\nwaits until running (and healthy,\nif it has a healthcheck)"]
    L --> M["state.py: clear journal entry"]
    M --> N["Print the zfs rollback / destroy\ncommands for the kept safety snapshot"]

    I -.->|process killed| X["Orphaned journal entry"]
    K -.->|process killed| X
    X -.-> Y["'dasbar recover': roll back if the\nrestore was unfinished, then start\nthe containers"]
```

- **Choosing the backup:** the newest by default; `--snapshot` takes a restic snapshot ID or a unique prefix; `--at` takes the newest backup at or before an ISO 8601 time (UTC when no offset is given).
- **Groups:** a group backup is always restored as a whole. If a member's backup from the same run is gone (for example removed by `restic forget`), the restore refuses rather than mixing instants. A dataset shared by several members is restored once.
- **Containers:** only containers that are running (or restarting) are stopped, and exactly those are started again; a paused container is a blocker. Containers that exist now but were not in the backup, or that run a different image than at backup time, are reported as warnings.
- **The safety snapshot** is kept after a successful restore, so the restore can be undone with `zfs rollback`; dasbar prints the rollback and destroy commands. It holds the replaced data until it is destroyed.
- **A container that does not start** (or becomes unhealthy, or is not ready within `--timeout`) is reported and the command exits 1; its dependents in the same stack are not started. The data stays restored.

### `dasbar recover`

```mermaid
flowchart TD
    A["dasbar recover"] --> B["state.py: scan /var/lib/dasbar/state\nfor journal entries"]
    B --> C{Any entries found?}
    C -- No --> D["Nothing to do — exit 0"]
    C -- Yes --> E[For each orphaned entry]
    E --> F["docker_ctl: unpause\nthe containers it names"]
    F --> G{Snapshot tag\nin the entry exists?}
    G -- Yes --> H["zfs destroy\nthe orphaned snapshot"]
    G -- No --> I["Skip — snapshot\nwas never created"]
    H --> J[Delete the journal entry]
    I --> J
    J --> K[Report recovered stacks to the user]
```

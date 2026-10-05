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
| `DASBAR_SNAPSHOT_TAG_PREFIX` | `snapshot.tag_prefix` | `dasbar` | zfs tag: `<dataset>@dasbar-<stack>-<timestamp>` |
| `DASBAR_RESTORE_DATASET_ROOT` | `snapshot.restore_dataset_root` | unset | `restore` creates fresh datasets under here |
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
| `dasbar backup <stack>` | stack name | `--dry-run`, `--confirm-group-size` | Resolves the stack's BackupGroup, pauses+snapshots it atomically, backs up each member via restic, prunes | config, discovery, groups, docker_ctl, state, snapshot/zfs_backend, backup, manifest, retention |
| `dasbar restore <stack>` | stack name | `--snapshot ID` \| `--latest` (default) \| `--at TIMESTAMP`, `--dry-run`, `--yes` | Restores a stack — and its whole group, if the chosen backup was a group backup — from its manifest | config, backup, manifest, snapshot/zfs_backend, docker_ctl, restore |
| `dasbar list [stack]` | optional stack filter | `--json`, `--group GROUP_ID` | Lists backups, queried live from restic (tags + manifest sidecars) — never a local index | config, backup |
| `dasbar verify <stack>` | stack name | `--snapshot ID`, `--deep` | `restic check` + manifest schema validation; `--deep` adds a scratch restore-and-boot | config, backup, manifest, restore |
| `dasbar inspect <stack>` | stack name | `--json` | Read-only: shows the resolved StackDescriptor, dataset mapping, and computed BackupGroup — no pause, no snapshot | discovery, groups, snapshot/zfs_backend |
| `dasbar recover` | none | `--dry-run`, `--yes` | Finds orphaned journal entries, unpauses the containers they name, destroys orphaned snapshots | state, docker_ctl, snapshot/zfs_backend |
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

```mermaid
flowchart TD
    A["dasbar restore &lt;stack&gt; [--snapshot/--latest/--at]"] --> B[Load global settings]
    B --> C["restic snapshots --tag &lt;stack&gt;:\nresolve target snapshot + manifest sidecar"]
    C --> D{Manifest has\na group_id?}
    D -- Yes --> E["Look up sibling manifests\nsharing that group_id"]
    E --> F{"--yes passed,\nor user confirms\nrestoring the whole group?"}
    F -- No --> F1["Abort: restoring one member\nof a group backup alone\nbreaks joint consistency"]
    F -- Yes --> G[Proceed with all group members]
    D -- No --> G
    G --> H["zfs create fresh dataset(s)\nunder restore_dataset_root"]
    H --> I["restic restore into\nthe fresh dataset(s)"]
    I --> J["Reconstruct compose file,\n.env, secrets from manifest"]
    J --> K["Resolve images:\nload archived tar, or pull by digest"]
    K --> L["Stack layers from dasbar.depends_on\n(dependencies first; group restores only)"]
    L --> M["Per stack: service layers from\ncom.docker.compose.depends_on"]
    M --> N["docker compose up\nin resolved order"]
    N --> O{Healthcheck / readiness\npoll passes per service?}
    O -- "No (timeout)" --> O1["Fail loudly:\nreport which service never became ready"]
    O -- Yes --> P["Exit 0"]
```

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

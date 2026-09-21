# dasbar — configuration, CLI reference, and end-to-end flows

Companion to `architecture.md`. That file explains *why* the system is shaped this way; this one nails down the concrete config schema, the full command surface, and the request-to-completion flow for each command.

## Configuration

`/etc/dasbar/config.toml`, loaded and validated by `config.py` (Pydantic, same approach as every other schema in this tool). Mode `0600` — it references secret locations even though it never holds secrets inline.

```toml
[repo]
# Any restic repository string. An absolute path is a local repo, e.g. for testing:
#   location = "/srv/backups/dasbar"
location = "sftp:backup-host:/repos/dasbar"
password_file = "/etc/dasbar/restic-password"   # or password_command = "..."

[snapshot]
tag_prefix = "dasbar"                           # zfs tag: <dataset>@dasbar-<stack>-<timestamp>
restore_dataset_root = "pool/dasbar-restore"    # `restore` creates fresh datasets under here

[images]
archive_by_default = true                       # docker save into the backup, not just a digest pin
archive_size_limit_mb = 2048                    # above this, fall back to digest-pull unless overridden

[retention]
default = { keep_daily = 7, keep_weekly = 4, keep_monthly = 6 }

[groups]
confirm_size_threshold = 5                      # backup groups larger than this need --confirm-group-size

# Stacks are opt-in: only stacks with a table here can be backed up. The name is the Compose
# project name. An empty table is enough; dasbar still locates the stack through the
# com.docker.compose.project labels Compose v2 sets on every container.
[stacks.webapp]

[stacks.postgres-stack]
retention = { keep_daily = 14 }                 # optional: overrides [retention].default per key

[stacks.legacy-app]
compose_path = "/opt/legacy-app/docker-compose.yml"   # optional: for a stack whose labels don't give one
```

Notes:
- A stack that isn't listed under `[stacks.*]` is never backed up, even if it's running and Compose-managed.
- Enabling is per stack, but backup groups are all-or-nothing: every member of a group must be enabled. If a stack's group pulls in a stack that isn't (through a shared dataset or an `x-dasbar depends_on`), the run refuses and names it. Silently pausing a stack you didn't opt in, or silently leaving it out of the snapshot, would each break a guarantee.
- A stack table only specifies what differs from the defaults (`retention` merges key by key over `[retention].default`).
- A local repo needs no special mode: restic accepts a plain directory path as the repo location. The password file is still required. When dasbar runs in a container, the directory must be bind-mounted into it.
- Nothing here duplicates state that restic/ZFS/Docker already own — this file is exclusively dasbar's own operating parameters, per **Local state & configuration** in `architecture.md`.

## CLI command reference

Global flags on every command: `--config PATH` (default `/etc/dasbar/config.toml`), `-v/--verbose`, `--version`.

| Command | Args | Key flags | What it does | Modules touched |
|---|---|---|---|---|
| `dasbar backup <stack>` | stack name | `--dry-run`, `--confirm-group-size` | Resolves the stack's BackupGroup, pauses+snapshots it atomically, backs up each member via restic, prunes | config, discovery, groups, docker_ctl, state, snapshot/zfs_backend, backup, manifest, retention |
| `dasbar restore <stack>` | stack name | `--snapshot ID` \| `--latest` (default) \| `--at TIMESTAMP`, `--dry-run`, `--yes` | Restores a stack — and its whole group, if the chosen backup was a group backup — from its manifest | config, backup, manifest, snapshot/zfs_backend, docker_ctl, restore |
| `dasbar list [stack]` | optional stack filter | `--json`, `--group GROUP_ID` | Lists backups, queried live from restic (tags + manifest sidecars) — never a local index | config, backup |
| `dasbar verify <stack>` | stack name | `--snapshot ID`, `--deep` | `restic check` + manifest schema validation; `--deep` adds a scratch restore-and-boot | config, backup, manifest, restore |
| `dasbar inspect <stack>` | stack name | `--json` | Read-only: shows the resolved StackDescriptor, dataset mapping, and computed BackupGroup — no pause, no snapshot | config, discovery, groups |
| `dasbar recover` | none | `--dry-run`, `--yes` | Finds orphaned journal entries, unpauses the containers they name, destroys orphaned snapshots | state, docker_ctl, snapshot/zfs_backend |
| `dasbar config validate` | none | — | Loads config.toml against the schema, reports errors, no side effects | config |

## End-to-end flows

### `dasbar backup <stack>`

```mermaid
flowchart TD
    A["dasbar backup &lt;stack&gt;"] --> B[Load + validate config.toml]
    B --> B2{"Stack has a\n[stacks.&lt;name&gt;] table?"}
    B2 -- No --> B3["Refuse: stack is not enabled in config"]
    B2 -- Yes --> C["Discover stack via Compose labels\n(or its compose_path) → StackDescriptor"]
    C --> D[Resolve each volume's real host path]
    D --> E{Path is exactly\na ZFS dataset mountpoint?}
    E -- No --> E1["Fail loudly:\npath is a subdirectory of a shared dataset"]
    E -- Yes --> F["groups.py: scan host for dataset-sharing\n+ declared x-dasbar depends_on"]
    F --> G[Compute BackupGroup transitive closure]
    G --> G2{Every group member\nenabled in config?}
    G2 -- No --> G3["Refuse: name the members\nthat are not enabled"]
    G2 -- Yes --> H{Group size over\nconfig threshold?}
    H -- "Yes, no --confirm-group-size" --> H1["Abort:\nrerun with --confirm-group-size"]
    H -- "No / confirmed" --> I["state.py: write journal entry\n(pre-pause)"]
    I --> J["docker_ctl: pause every container\nin every group member"]
    J --> K["zfs snapshot ds1@tag ds2@tag ...\n(single atomic call)"]
    K --> L["docker_ctl: unpause everything\n(guaranteed via finally)"]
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
    A["dasbar restore &lt;stack&gt; [--snapshot/--latest/--at]"] --> B[Load config.toml]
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
    K --> L["Stack-level topo sort\nby x-dasbar depends_on\n(group restores only)"]
    L --> M["Per stack: service-level topo sort\nby depends_on"]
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

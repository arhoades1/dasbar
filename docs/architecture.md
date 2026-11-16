# Whole-stack Docker backup/recovery tool — architecture & implementation plan

See `cli-and-config.md` for the full config schema, CLI command reference, and end-to-end flow charts for each command.

## Scope

- Target host: Linux, Docker Engine (not Docker Desktop — see filesystem note below)
- Target filesystem for full functionality: ZFS (homelab/TrueNAS SCALE)
- Consistency model: L2 (whole-stack pause + atomic copy-on-write snapshot), with L3 app-aware hooks as a stretch goal
- Unit of operation: one Docker Compose stack — or, when stacks share a ZFS dataset or declare a dependency on each other, the coordinated group they form — backed up as a single atomic unit. Stacks outside any such group remain fully isolated from each other. See **Coordinated backup groups** below.
- The tool needs host-level access it cannot get from inside an unprivileged container: the host's `zfs` binary and the Docker socket. See **Packaging & host access** below for how that's reconciled with "ships as a container image."

## Consistency & safety model

This is the part most likely to cause real damage if under-specified, so it's called out on its own rather than left to fall out of the phase plan.

- **Pause the whole stack, not just the containers with volumes.** L2 consistency means "as if the whole stack lost power at the same instant." If only the DB container is paused while the app container keeps running, the app's requests to the DB will hang or error mid-snapshot — that's a partial outage, and it also means the app's own state (e.g., in-memory caches, session data written elsewhere) is no longer necessarily consistent with the DB snapshot. Pause every container in the stack for the duration of the snapshot window.
- **The pause window is short and bounded; the backup window is not.** Sequence is: pause stack → take snapshot(s) → **unpause stack immediately** → run `restic backup` against the frozen snapshot. Downtime is bounded by snapshot creation time (near-instant on ZFS), not by data size or network speed. Never hold the pause through the restic run — that would erase the entire benefit of using COW snapshots.
- **Unpause is guaranteed, not best-effort.** The pause/snapshot step must be wrapped so that any exception (snapshot failure, disk full, process crash) still unpauses the stack before propagating. This is a context manager in `docker_ctl.py` (`with paused_stack(stack): ...`), not a hope that every call site remembers a try/finally.
- **What L2 does and doesn't guarantee.** A post-pause ZFS snapshot gives crash-consistency, equivalent to the stack having lost power at that instant — not application-level consistency. This is fine for anything designed to survive a crash (a WAL-based database), and fine for most stateless/file-based apps. It is *not* a substitute for L3 hooks where an app has known crash-unsafe write patterns; note this explicitly rather than silently assuming every workload is safe.

## Volume-to-dataset mapping

Rather than requiring a fixed naming/layout convention, derive each volume's real host path from Docker/Compose itself, then check the filesystem to see whether that path is independently snapshottable. The tool detects the layout; it doesn't dictate one — this works with volumes that already exist, on whatever pool layout the host happens to have.

- Discovery resolves each volume's host path depending on how it's declared:
  - Named volume (`local` driver, no bind): `docker volume inspect <name>` (or docker-py `volumes.get(name).attrs["Mountpoint"]`) gives the real path.
  - Bind-mounted volume (`type: bind`, or `driver_opts: {type: none, o: bind, device: ...}`): the host path is already in the compose file/driver_opts — no Docker API round-trip needed.
- Build a `mountpoint → dataset` map from `zfs list -H -o name,mountpoint -t filesystem` and match each volume's resolved path against it.
- **The catch**: ZFS snapshot granularity is a whole dataset, not an arbitrary subdirectory. If a volume's path is merely *inside* a larger dataset shared with other volumes — which is exactly what happens with the vanilla `local` driver, where every volume lives under one shared `/var/lib/docker/volumes/` dataset — it can't be snapshotted independently: snapshotting "it" snapshots everything else on that dataset too.
- **Validation rule discovery must enforce**: a volume is usable by this tool only if its resolved path is *exactly* a ZFS dataset's mountpoint — a path that's merely a subdirectory inside a larger dataset can never be independently snapshotted, full stop, so that case still fails loudly with the offending path. But a dataset that *is* exactly one volume's mountpoint and is *also* used by another volume (same stack or a different one) is not an error — it means those containers must be paused and snapshotted together. That case is handled by forming a **coordinated backup group** (below), not by refusing to proceed.
- Practically, this means volumes this tool manages need `driver_opts` pointing the `local` driver at a dedicated dataset mountpoint, or a compose bind mount straight to one. How those datasets are named/organized is entirely up to you; the tool only checks whether a path is exactly a dataset root, it doesn't require a naming scheme.
- **Atomicity across a stack's volumes** still works exactly as before, and never actually depended on a shared naming convention: pass every dataset discovered for the stack to a single `zfs snapshot ds1@tag ds2@tag ...` invocation, which ZFS performs as one atomic operation regardless of how the datasets are named or organized. This is required whenever a stack has more than one volume that must be mutually consistent (e.g., a DB data dir and its WAL dir on separate volumes) — snapshotting them sequentially reopens the exact consistency hole the pause was meant to close.
- **Snapshot access**: ZFS filesystem-dataset snapshots are readable directly at `<dataset>/.zfs/snapshot/<tag>/` with no mount or clone step. `SnapshotBackend` should expose a `resolve_path()` that returns this path, not a `mount()` that implies extra work. (A `mount`/clone step is only relevant if volumes are ever backed by zvols instead of filesystem datasets — out of scope unless that need shows up.)

## Coordinated backup groups

Two independent things can force stacks to be backed up together instead of separately; both feed into the same `BackupGroup` concept.

- **Detected**: two or more containers — possibly in different stacks — resolve to the same ZFS dataset (per the exclusivity check above). Found by scanning *every* container/volume on the host at discovery time, not just the target stack, for a mountpoint collision.
- **Declared**: a stack depends on another for consistency reasons that no filesystem introspection can see — e.g., an app stack calling a shared Postgres stack over the network. This is stated explicitly in the compose file as a container label on any service of the stack (comma-separated stack names, merged across the stack's containers):
  ```yaml
  services:
    app:
      labels:
        dasbar.depends_on: "postgres-shared"
  ```
  This is required rather than inferred from connection strings or shared networks. A missed auto-detected dependency is a silent correctness bug (an inconsistent joint backup); a required explicit declaration only costs one line in the compose file. Heuristic inference isn't trustworthy enough to build the consistency guarantee on.
  It is a label rather than a top-level `x-dasbar` block on purpose: labels are baked into the container and read through the Docker API, like every other input to discovery, so dasbar never has to open a compose file. A compose file's path is only meaningful from the point of view of whatever deployed it (a stack manager's container, another host), so reading files would tie dasbar to each manager's layout. The trade-off is that a changed label takes effect only when the stack's containers are recreated, which also means it always matches what is actually running.
  A dependency that names a stack with no containers on the host is a hard error, not a warning: a group silently missing a member is an inconsistent backup.
- Membership is transitive: A shares a dataset with B, B declares a dependency on C ⇒ the group is `{A, B, C}`. Compute the closure once at discovery time into one `BackupGroup`.
- **Backing up a group**: pause every container in every member stack → one atomic `zfs snapshot` across every dataset touched by the group → unpause everything immediately → run `restic backup` per stack from its own subpath of the shared snapshot → once every member's restic backup has finished (success or terminal failure), destroy the shared ZFS snapshot. Each stack still gets its own manifest and restic snapshot ID, but every manifest from the same run carries a shared `group_id` and ZFS snapshot tag, so it's traceable later which backups were captured at the exact same instant.
- **Safety valve on group size**: because the tool will pause every container it finds sharing a dataset, a host where everything happens to sit on one big default dataset (e.g., stock `/var/lib/docker`) could compute a group that's effectively "the whole machine." Warn loudly and require explicit confirmation (e.g. `--confirm-group-size`) before backing up a group above a small default size, rather than silently pausing every container on the host.
- **CLI surface**: `dasbar backup <stack>` computes the stack's group and backs up the whole group in one invocation. Document this for whoever sets up the schedule: cron one representative member per group, not every member independently, or you'll get redundant (harmless but wasteful) group backups.
- **Retention**: the shared ZFS snapshot can't be pruned until every group member's restic backup step has completed — not just the member that triggered the run. Each stack's own restic-level retention (`forget --prune`) still runs independently per stack.
- **Restore**: bring stacks up in the stack-level layer order first, then each stack's own services in service-level layer order; see **Dependency ordering** below.

## Dependency ordering

Pausing, unpausing and restoring have to happen in dependency order, and dasbar needs to know what can run in parallel. That is computed in two passes with the same algorithm (`graph.py`, pure functions with no Docker access): first over the **stacks** of the backup group, then over the **services** inside each stack.

- **Edges.** Stack to stack: `dasbar.depends_on` labels. Service to service inside a stack: Compose's own `com.docker.compose.depends_on` label on each container (`db:service_healthy:false,cache:service_started:false`, i.e. `service:condition:restart`), read through the Docker API like everything else, so no compose file is needed. Shared-dataset links put stacks in the same group but impose **no order**, so such stacks are simply independent roots.
- **Tree.** A virtual `dasbar` root has one child per group member (the closure `groups.py` computes), so no stack can be left out. Each node's children are the things it depends on, recursively, with duplicates kept: three stacks depending on stack A give four instances of A (A itself, plus one under each dependent). The service pass does the same inside each stack, with every service a root.
- **Loops fail loudly, while the tree is built.** Adding a dependency that is the node itself or any of its ancestors raises an error naming the cycle (`a -> b -> c -> a`); the dry run reports it as a blocker and a real run refuses. The same dependency appearing in different branches is normal, not a loop. Compose rejects service cycles itself, so in practice this guards the stack level.
- **Layers.** Leaf stripping: a node's height is 0 for a leaf, otherwise 1 + its tallest child. Every instance of a node has an identical subtree, so every instance has the same height, and merging the duplicates is unambiguous. Names grouped by height, lowest first, are the layers: dependencies before dependents. Everything inside one layer is independent and runs in parallel. (The flattened result is layers, not a tree: a stack with several dependents cannot be a de-duplicated tree.)
- **Orders derived from the layers.**
  - **Start and restore:** ascending, dependencies first; between layers, wait for the readiness the label's condition names (`service_healthy` or `service_started`).
  - **Pause:** the reverse, dependents first, then their dependencies, so nothing running is left talking to a frozen dependency.
  - **Unpause:** ascending, like start.
  - The passes nest: for each stack layer, every stack in it runs its own service layers, in parallel with the others in that layer. The ordering costs a slightly wider pause window than freezing everything at once, which the pause-duration timing (Phase 4) will show.
- **What it does not cover yet.** Implicit start-up dependencies that Compose adds without a `depends_on` entry (`network_mode: service:x`, `volumes_from`); replicas of one service are one node, paused together; services with no container (disabled by a profile) are ignored; stopped containers keep their place in the ordering but are not paused.

## Local state & configuration

dasbar's own bookkeeping — configs, backup history, container/discovery info — gets very different treatment depending on the category. Guiding rule: persist only what can't be safely recomputed, and never duplicate what restic/ZFS/Docker already authoritatively track. A local index that can drift from reality is worse than no index.

- **Global settings** — repo location and password source, default retention, the group-size confirmation threshold, and a few others: small, validated with the same Pydantic approach as every other schema in this tool, and set through **environment variables** (restic's own `RESTIC_REPOSITORY` / `RESTIC_PASSWORD_FILE` / `RESTIC_PASSWORD_COMMAND` for the repo, `DASBAR_*` for the rest), which suits a container and works in any stack manager's env editor. An **optional** `/etc/dasbar/config.toml` can hold the same settings; environment variables override it, and dasbar runs with no file at all. Secrets are never inline — the password is a file path or a command, the same pattern restic uses, and `RESTIC_PASSWORD` (inline) is deliberately not supported. The repo location is any restic repository string, so a plain directory path gives a local repo (useful for testing) with no extra mechanism.
- **Per-stack settings** — opt-in, retention overrides, and dependencies — are **labels on the stack's own containers**, not entries in a central file:
  ```yaml
  services:
    db:
      labels:
        dasbar.enable: "true"                # opt this stack in to backups
        dasbar.depends_on: "postgres-shared" # see Coordinated backup groups
        dasbar.retention.keep_daily: "14"    # overrides the default; also keep_weekly / keep_monthly
  ```
  They are read through the Docker API like everything else in discovery, so they work identically under any stack manager, live next to the thing they configure (so they can't drift from it), and sidestep project-name mismatches between a manager and a central list. Values merge across a stack's containers, so a label can go on any one service. Stacks are **opt-in**: without `dasbar.enable: "true"` a stack is never touched, and because a group must be backed up jointly, every member of a computed group has to be enabled; if one isn't, the run refuses and names it rather than pausing a stack the user never opted in or leaving it out of the snapshot. Any other `dasbar.*` label is rejected, so a typo (`dasbar.depend_on`) can't silently drop a dependency, and an unparsable or conflicting value is an error. Labels are set when a container is created, so a change takes effect on redeploy, which also means they always describe what is actually running. `dasbar stacks` lists every stack on the host and whether it is enabled, since there is no single file that says so.
- **Backup history** — not a separate local database. restic's own repo, queried via `restic snapshots --tag <stack> --json`, is the source of truth for "what backups exist"; the manifest sidecar (Phase 7) makes any individual backup self-describing without needing dasbar's index at all. A local index would inevitably drift from reality the first time someone runs `restic forget` by hand, restores the repo from elsewhere, or the tool crashes mid-write — so don't build one. If `list`'s performance against a remote repo ever actually becomes a problem, add a rebuildable cache then (`dasbar reindex` regenerates it straight from restic) — not speculatively now.
- **Discovery/runtime state** (`StackDescriptor`, volume→dataset resolution, computed `BackupGroup`, live container state) — never persisted, always recomputed at the start of every command. Caching this is actively dangerous: a stale cached group would silently under-pause a newly-shared dataset or a newly-declared `dasbar.depends_on`, reintroducing exactly the consistency bug the grouping mechanism exists to prevent.
- **In-flight operation journal** — the one thing that genuinely needs durable local state, because `paused_stack()`'s try/finally (Phase 4) only protects against an ordinary exception, not the process getting killed outright (OOM, power loss, `kill -9`). Before pausing, write a small journal entry (`/var/lib/dasbar/state/<run-id>.json`: which containers got paused, the ZFS snapshot tag in progress, a timestamp); update it as each phase completes; delete it on clean exit. Every command checks for a leftover journal at startup and refuses to start new operations on the affected stack until `dasbar recover` (a new subcommand) unpauses it and cleans up the orphaned snapshot — the alternative is a stack silently left paused indefinitely because the process that would've unpaused it no longer exists.

## Tech stack

| Concern | Choice | Why |
|---|---|---|
| Language | Python 3.11+ | Fast to iterate, strong ecosystem for CLI/subprocess/YAML work, easy to containerize |
| CLI framework | [Typer](https://typer.tiangolo.com) | Type-hint-driven commands double as documentation; thin wrapper over Click |
| Data validation | [Pydantic](https://docs.pydantic.dev) | Manifest schema, stack descriptor, config validation with almost no boilerplate |
| Docker control | [docker-py](https://docker-py.readthedocs.io) | Native Python SDK for pause/unpause/inspect; avoids shelling out for container control |
| Snapshotting | `zfs` CLI via `subprocess` | No mature Python ZFS binding is worth the dependency risk — shell out and parse output |
| Backup/storage engine | [restic](https://restic.readthedocs.io) via `subprocess`, JSON output mode ([scripting docs](https://restic.readthedocs.io/en/latest/075_scripting.html)) | Dedup, encryption, incremental snapshots — don't rebuild this |
| Compose parsing | PyYAML + the [Compose file spec](https://docs.compose-spec.io/) | Parse services, volumes, `depends_on` for restore ordering |
| Testing | pytest | Standard, works cleanly with the module boundaries below |
| Packaging | Dockerfile, multi-stage build | Ships as a container image per your stated deliverable goal — see host-access requirements below |

## Packaging & host access

The tool needs the host's `zfs` binary and the Docker socket, which an ordinary container doesn't have. Running it as a container requires (document this in the Dockerfile/README, don't leave it as tribal knowledge):

- `-v /var/run/docker.sock:/var/run/docker.sock` for Docker control
- Either `--privileged` + bind-mounting the host's ZFS device nodes/binary, or (cleaner) requiring the `zfs` userspace tools be present in the image and the container run with the host's PID/mount namespace (`--pid=host`, plus the relevant `/dev/zfs` bind mount) so `zfs` subcommands act on the host pool
- `-v /etc/dasbar:/etc/dasbar` and `-v /var/lib/dasbar:/var/lib/dasbar` for config and the in-flight operation journal (**Local state & configuration**) — the journal in particular must survive container recreation, or a crash mid-run leaves an orphaned pause with nothing able to detect and recover it on the next scheduled invocation. Keep `/var/lib/dasbar` outside any dataset dasbar itself manages, so its own state never gets recursively swept into a backup it's tracking.
- Document the exact `docker run` invocation as part of Phase 13 — this is a real deliverable, not a footnote

If this proves too fiddly to get right, the fallback is: ship the container image as the packaging deliverable, but run the tool from the host's Python environment during actual development/evaluation, and treat the container as the "install artifact" rather than the execution environment. Decide this once Phase 0 environment setup makes the tradeoff concrete.

## Reference documentation to keep open while building

- OpenZFS snapshot/clone admin docs: https://openzfs.github.io/openzfs-docs/
- restic design/architecture doc (explains the content-addressed store — useful context for your write-up): https://restic.readthedocs.io/en/latest/100_references.html
- Docker Compose file reference (for `depends_on`, secrets, volumes schema): https://docs.docker.com/reference/compose-file/
- docker-py API reference (containers.pause/unpause, low-level API): https://docker-py.readthedocs.io/en/stable/containers.html
- Typer tutorial (subcommands, options, testing CLIs): https://typer.tiangolo.com/tutorial/

## Module architecture

```
toolname/
  pyproject.toml
  Dockerfile
  src/toolname/
    cli.py              # Typer app: backup, restore, list, verify, inspect, stacks, recover,
                          # config validate — see cli-and-config.md for the full reference
    config.py            # Global settings (Pydantic): environment variables over an optional
                          # /etc/dasbar/config.toml — repo location, default retention,
                          # group-size threshold
    state.py             # In-flight operation journal: write before pause, update per phase,
                          # delete on clean exit; startup check for orphaned journals
    models.py           # Pydantic models: StackDescriptor, SnapshotHandle, Manifest, BackupGroup
    discovery.py         # Parses compose file + .env + secrets into a StackDescriptor;
                          # resolves each volume's real host path (docker volume inspect, or
                          # bind-mount driver_opts) and validates exact-mountpoint against ZFS,
                          # fails loudly if a path is merely inside a dataset rather than its root
    groups.py            # Computes BackupGroup closures: host-wide dataset-sharing detection
                          # + declared dasbar.depends_on labels, merged transitively
    docker_ctl.py         # Thin docker-py wrapper: paused_stack() context manager (guarantees
                          # unpause on any exception) that accepts one or many stacks, up/down,
                          # ordered pause/unpause using graph.py's layers
    graph.py             # Pure ordering: dependency forest -> layers, at stack and service level;
                          # loop detection; tree rendering (see Dependency ordering)
    snapshot/
      __init__.py        # SnapshotBackend ABC + backend registry/selection
      zfs_backend.py      # ZFSBackend: atomic multi-dataset snapshot, resolve_path(), cleanup()
      copy_backend.py      # CopyBackend fallback (stretch goal)
    backup.py            # restic wrapper: backup, list, restore subprocess calls
    manifest.py           # Builds/embeds/reads the manifest; restic tag + sidecar JSON;
                          # carries group_id + shared snapshot tag when part of a BackupGroup
    retention.py          # Prunes old ZFS snapshots (group-aware: waits for every member's
                          # restic backup to finish first) and applies `restic forget --prune`
    restore.py            # Orchestrates the restore pipeline end-to-end, stack-level then
                          # service-level ordering
  tests/
    test_config.py
    test_state.py
    test_discovery.py
    test_groups.py
    test_snapshot_zfs.py
    test_manifest.py
    test_backup.py
    test_retention.py
    test_restore.py
  docs/
    evaluation.md         # Your quantitative results go here as you generate them
```

**Design rule carried through every module:** `discovery.py`, `backup.py`, `manifest.py`, and `restore.py` never call `zfs` directly — they only ever talk to a `SnapshotBackend` instance. This is what makes the ZFS-specificity swappable later and keeps each module independently testable with a fake/mock backend.

## Implementation order

Build bottom-up: shared contracts and models first, then leaf modules you can unit-test in isolation, then orchestration last. Don't start on `cli.py` until the pieces it wires together already work standalone — that ordering will save you from debugging the whole pipeline every time you change one piece.

**Phase 0 — Environment setup**
- Stand up 2-3 representative Compose stacks (stateless web app, Postgres-backed app, Redis-backed app) with volumes bound to dedicated ZFS datasets (via `driver_opts` bind or a direct compose bind mount) — include at least one stack with multiple volumes on separate datasets, one deliberately misconfigured case (a volume living inside a shared, non-exclusive dataset) to exercise the mountpoint check in Phase 3, and two stacks that intentionally share a dataset plus one pair with a declared `dasbar.depends_on` to exercise grouping in Phase 5
- Scaffold the repo structure above; get a trivial Typer `--version` command working in a container
- Settle the host-access question from **Packaging & host access** now, while it's cheap to change

**Phase 1 — Core data models & config**
- `models.py`: `StackDescriptor` (stack name, resolved volume→dataset map, env/secrets paths, declared `dasbar.depends_on`), `SnapshotHandle` (opaque backend-specific reference, one per dataset, grouped by a shared tag), `Manifest` (stack name, timestamp, restic snapshot ID, ZFS snapshot refs, image digests, compose file hash, optional `group_id`), `BackupGroup` (member stack names, shared snapshot tag)
- `config.py`: Pydantic schema for the global settings (repo location, default retention, group-size threshold), loaded from environment variables over an optional `/etc/dasbar/config.toml` per **Local state & configuration** — secrets referenced by path, never inline. Per-stack settings are `dasbar.*` labels parsed in `discovery.py`; a stack must be enabled to be backed up, and every member of its group must be too
- These are the contracts everything else is built against — get them right before writing logic that depends on them

**Phase 2 — SnapshotBackend interface + ZFS implementation**
- Define the abstract `SnapshotBackend` (`is_available`, `snapshot` — atomic across all of a stack's datasets, `resolve_path`, `cleanup`)
- Implement `ZFSBackend` against your real homelab dataset; unit-test against a scratch ZFS dataset you can safely destroy/recreate
- Test the atomic multi-dataset case explicitly (a fake stack with 2+ volumes) — this is the part most likely to be silently wrong if skipped

**Phase 3 — Discovery module**
- Build a `StackDescriptor` from the Docker API (Compose labels on each container): services, volumes resolved to real host paths (`docker volume inspect` for named volumes, driver_opts/bind source for bind mounts) and validated for exact-mountpoint against ZFS, `.env` location, Docker secrets referenced, declared `dasbar.depends_on`
- Test against your 2-3 representative stacks, including one with multiple volumes on separate datasets, and confirm the deliberately-misconfigured (subdirectory-of-a-shared-dataset) case fails discovery with a clear, actionable error rather than proceeding at the wrong granularity

**Phase 4 — Docker control & the operation journal**
- `state.py`: journal read/write helpers — write an entry before pausing (paused containers, snapshot tag in progress, timestamp), update per phase, delete on clean exit; a startup check that finds orphaned journals
- `docker_ctl.py`: a `paused_stack(stacks)` context manager (accepts one stack or a list) that writes the journal entry, pauses every container across all of them via docker-py, and guarantees unpause in a `finally`, even if the caller's body raises; pausing in the reverse-layer order and unpausing in layer order from `graph.py` (see **Dependency ordering**), which restore bring-up reuses
- This is also where you start instrumenting pause-duration timing — wire the metric collection in now, not retroactively later
- Test the in-process guarantee directly: force an exception inside the context manager body and assert every stack passed in is unpaused afterward. Separately, test the journal path: simulate a killed process (write a journal entry, don't clean it up) and confirm the startup check detects it and blocks new operations on that stack.

**Phase 5 — Coordinated backup groups**
- `groups.py`: scan every container/volume on the host (not just the target stack) to detect dataset-sharing, merge with declared `dasbar.depends_on` edges from Phase 3, and compute the transitive closure into a `BackupGroup`
- Implement the group-size safety valve (warn + require explicit confirmation above a small default threshold)
- Test with the two intentionally-grouped stack pairs from Phase 0: one via shared dataset, one via declared dependency, and confirm both resolve to the same group when they're supposed to (e.g., dataset-shared with declared-dependent transitively pulled into one group)

**Phase 6 — Backup engine (restic wrapper)**
- Wrap `restic backup --json` against `resolve_path()` from the (already-unpaused-since) snapshot; parse the JSON output for the resulting snapshot ID
- Wire in image digest resolution here (`docker inspect --format '{{.RepoDigests}}'`); default to archiving each unique image (`docker save`) into the backup for restore reliability, since a registry can GC a digest out from under you — restic's dedup means repeated images across backups cost near-nothing extra. Digest-only (skip archiving) can be an opt-in flag for large images once you trust your registry's retention.

**Phase 7 — Manifest writer**
- Build the `Manifest` object from the outputs of phases 3-6. Tag the restic snapshot with a compact stack/timestamp identifier for fast `restic snapshots --tag` lookups, *and* back up the full manifest JSON as a sidecar file alongside the stack's data — the tag gives you cheap listing, the sidecar gives you a complete, self-contained record if you ever need to inspect a backup without this tool's index. When the stack is part of a `BackupGroup`, stamp every member's manifest with the shared `group_id` and snapshot tag.
- Add a `list` CLI command early here — it's low effort and gives you a way to visually confirm backups are being recorded correctly as you build the rest

**Phase 8 — CLI: backup command end-to-end**
- Wire discovery → group resolution (Phase 5) → `paused_stack()` over the whole group (pause → one atomic snapshot across every group dataset → unpause) → restic backup per group member from its own snapshot subpath → manifest write per member → retention/pruning into the `backup` Typer subcommand
- Retention: once *every* group member's restic backup has completed, prune the shared ZFS snapshot; separately, run `restic forget --prune` per stack per its own policy. Do this every run, not as an afterthought — otherwise the pool fills silently during Phase 10's repeated-run evaluation.
- Add the `recover` subcommand here too: reads any journal `state.py` finds at startup, unpauses the containers it names, destroys the orphaned ZFS snapshot, and clears the journal entry
- This is your first real milestone demo: run it against a live stack, confirm a restorable snapshot exists, run it against a grouped pair and confirm both manifests share a `group_id`, confirm old snapshots actually get pruned on the next run, and confirm `dasbar recover` cleans up after a simulated killed process

**Phase 9 — Restore pipeline**
- *As built:* restore is in place, not into fresh datasets. It stops the group's existing containers, takes a ZFS safety snapshot of each dataset, `restic restore`s over it, and starts the same containers again in layer order; any dataset failure rolls every dataset back. Containers are never created, because dasbar reads stacks only through the Docker API and has no Compose CLI, so a stack that no longer exists must be redeployed by whatever manages it before restoring. Image archiving (Phase 6) and rebuilding containers from the manifest remain open. See `cli-and-config.md` for the flow as implemented; the plan below is kept for reference.
- `restore.py`: manifest lookup → `restic restore` into a fresh ZFS dataset → reconstruct compose file/`.env`/secrets from the manifest → resolve images (archived tar or digest pull per Phase 6's choice) → stack layers from declared `dasbar.depends_on` (for a group restore) → per-stack `docker compose up` by service layers, waiting on each dependency's condition between layers (see **Dependency ordering**)
- Note the limitation up front rather than discovering it mid-debug: plain `depends_on` orders container *start*, not readiness. If your representative stacks don't declare `condition: service_healthy` healthchecks, a DB-dependent app may start before the DB is ready to accept connections. Either require/add healthchecks on your test stacks, or have restore poll for basic readiness (e.g., port open) before considering bring-up complete.
- Test against deliberately broken stacks (corrupt a volume, remove a stack) and against a full group restore, to validate real recovery, not just "the command exits 0"

**Phase 10 — Verify command**
- `verify`: `restic check` against the repo, manifest schema validation, and (optional deeper check) a scratch restore into a throwaway dataset to confirm the stack actually comes up
- This was listed in `cli.py`'s subcommands from the start — give it an explicit phase so it doesn't stay a stub

**Phase 11 — Evaluation harness**
- Script to run backup/restore repeatedly under idle vs. active-write-load conditions, logging pause duration, snapshot time, restore success/integrity, and pruning correctness per run — include at least one grouped-stack scenario so group pause overhead shows up in the numbers
- Feed results into `docs/evaluation.md` as you go, not all at once at the end

**Phase 12 — Stretch goals (time-boxed, in priority order)**
1. `CopyBackend` fallback (filesystem-agnostic path, easiest stretch item)
2. L3 app-aware hooks (Postgres first — best documented `pg_start_backup`-equivalent)
3. Web dashboard for browsing/restoring snapshots

**Phase 13 — Packaging & write-up**
- Finalize the Dockerfile and the documented `docker run` invocation from **Packaging & host access**, write usage docs, assemble the final report from your evaluation data and demo scenarios

## Open design decisions to revisit as you build

- Whether `CopyBackend` is worth building at all, given your test environment is ZFS-only — a reasonable call to make around Phase 9 based on remaining time budget
- Exact readiness-polling mechanism for restore bring-up (Phase 9): the `service_healthy`/`service_started` condition on each dependency is available from the Compose label, so this only needs a fallback for services that declare `service_healthy` without a healthcheck
- Whether the packaged container needs `--privileged` or the narrower `--pid=host` + `/dev/zfs` bind-mount is sufficient — resolve once Phase 0 gives you a real environment to test against
- The exact group-size threshold that triggers the `--confirm-group-size` safety valve (Phase 5) — pick a starting number (e.g., 2 stacks / 5 containers) and adjust once you see how your real homelab layout groups things
- Whether a group should ever support "ordering-only" restore without joint-timing backup (e.g., an app with retry logic that tolerates its DB being from a slightly different instant) — default here is always joint pause+snapshot for correctness; a looser opt-out mode is a reasonable Phase 12 stretch item, not a default

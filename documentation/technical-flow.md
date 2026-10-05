# Technical Flow
## Purpose

This document walks through exactly what happens, step by step, when using DASBAR.

## Glossary

A few technical words, tools, and concepts come up throughout this document. They're collected here, in alphabetical order, for quick reference.

- **Atomic / atomicity** — happening as a single, indivisible action, so there's no in-between state where only part of it has occurred; here, every piece of storage in a group is captured at exactly the same instant.
- **Backup group** — a set of stacks that must always be backed up together, because their storage or their behavior depends on one another.
- **Container** — a single, isolated running copy of an application; the basic unit Docker manages.
- **Copy-on-write (COW)** — a technique for creating a snapshot without copying any data up front, by marking the existing version as preserved and sending any new writes elsewhere.
- **Dataset** — a unit of storage on a ZFS filesystem that can be snapshotted on its own, independent of anything else stored on the same pool.
- **Dependency** — a relationship where one stack or service needs another to already be running, or already paused, before it can proceed.
- **Docker** — the software that runs and manages containers on a host machine.
- **Docker Compose / stack** — a group of related containers (for example, a web server and its database) that are defined, deployed, and managed together as one declaritive unit.
- **JSON** — a structured text format that's easy for other programs to read; offered as an alternative to DASBAR's plain-text output.
- **Label** — a small piece of metadata attached to a container, which DASBAR reads to learn whether to back it up and how.
- **Restic** — the backup tool DASBAR hands frozen data off to for the actual transfer, deduplication, and encryption.
- **Snapshot** — a frozen, read-only copy of storage as it existed at one specific instant in time.
- **Volume** — the place on disk where a container's persistent data (anything that should survive a restart) actually lives.
- **ZFS** — a common filesystem capable of taking fast, space-efficient, copy-on-write snapshots, which this tool relies on to freeze data without meaningful downtime.

## Usage

DASBAR is organized around a handful of distinct operations. What follows describes each one in terms of what it does, not how it's invoked; several are still being built and are marked as such.

- **List stacks** — `dasbar stacks`. Shows every stack DASBAR can currently see on the host, and whether each one has opted in to being backed up.

- **Inspect** — `dasbar inspect <stack>`. Shows everything DASBAR has worked out about a single stack — its storage, its dependencies, and the other stacks it would be grouped with — without taking any action.

- **Check configuration** — `dasbar config validate`. Confirms that DASBAR's settings — where backups are sent, how long they're kept, and so on — are valid and complete, without changing or backing up anything. Working today — the other of the two smaller checks described above.

- **Backup** — `dasbar backup <stack>`. Pauses the stack — and anything grouped with it — takes the snapshot, resumes immediately, and sends the frozen copy off to the backup destination. The flag `--dry-run` shows which other stacks would be swept in, the order everything would be paused and resumed, which parts of their storage are actually safe to snapshot, and anything that would stop it from proceeding — all without actually modifying anything.

- **List backups** — `dasbar list <stack>`. Would show what backups exist for a stack, read directly from the backup destination.

- **Verify** — `dasbar verify <stack>`. Would check that a backup is intact, and optionally go a step further by actually restoring it into a scratch area to confirm the stack comes back up.

- **Restore** — `dasbar restore <stack>`. Would bring a stack — and anything that was backed up together with it — back from a previous backup.

- **Recover** — `dasbar recover`. Would clean up after a backup that was interrupted partway through — for example if DASBAR was killed while a stack was still paused — by resuming anything left paused and discarding any snapshot that never got used.

### Implementation Status

- [x] List stacks (`dasbar stacks`)
- [x] Inspect (`dasbar inspect <stack>`)
- [x] Check configuration (`dasbar config validate`)
- [x] Run a backup dry-run (`dasbar backup <stack> --dry-run`)
- [ ] Run a backup (`dasbar backup <stack>`)
- [ ] List backups (`dasbar list <stack>`)
- [ ] Verify (`dasbar verify <stack>`)
- [ ] Restore (`dasbar restore <stack>`)
- [ ] Recover (`dasbar recover`)

Let's look into these processes in further detail.

## Backups

This section walks through what actually happens, end to end, when a backup is run for a stack — using the project's own small set of test stacks as a concrete example instead of describing it in the abstract.

### The Example Stacks

Four stacks are used throughout this section:

- **dasbar-test-cache** — a small cache service, on its own dedicated piece of storage.
- **dasbar-test-sibling** — an unrelated stack that happens to store its own data in that exact same piece of storage as the cache.
- **dasbar-test-app** — a web server and a database, which explicitly states that it must always be backed up together with the cache.
- **dasbar-test-subdir** — set up incorrectly on purpose, so it can show what happens when a stack can't be backed up safely at all.

### Taking a fresh look at every container on the host

Before DASBAR can decide which stacks need to be backed up together, it first needs an accurate, live picture of everything running on the host — not just the stack that was asked for. It gets this by communicating with Docker directly for the full list of containers on the machine, along with the information attached to each one. This includes which stack and service it belongs to, where its data actually lives on disk, and any backup-related settings that are explicitly configured.

A few things about this matter:

- **Refreshed Every Run:** DASBAR never keeps its own saved copy of this information between runs. Anything it learned the last time a command ran is thrown away, and the full picture is rebuilt from scratch at the start of the next one. A saved copy could easily go stale — a stack could be redeployed with a new setting, or a volume could move — and acting on stale information is exactly the kind of mistake that would undermine the whole point of the tool.
- **It looks at every container on the host, not just the one that was asked about:** Working out whether a stack shares storage with another stack, or has something depending on it, is only possible by seeing the whole host at once; looking only at the target stack would miss exactly the kind of link that forces two stacks into one group.
- **It only ever reads information Docker already has:** DASBAR doesn't need to open a compose file, know which tool deployed a stack, or keep a list of its own — everything it needs is already attached to each container by whatever deployed it, so this works the same way no matter how a stack got there.

Everything that follows — spotting links between stacks, grouping them, and working out an order — works entirely off this freshly gathered picture.

### Resolving Backup Dependencies

With that full picture in hand, DASBAR looks across every stack on the host and finds two kinds of link between them: stacks that store data in the same place, and stacks that explicitly say they depend on another one. Either kind of link means those stacks can't be captured separately without risking an inconsistent result, so they're folded into one group.

```mermaid
graph LR
    cache([dasbar-test-cache])
    sibling([dasbar-test-sibling])
    app([dasbar-test-app])

    cache <-->|"store data in the same place"| sibling
    app -->|"declares it depends on"| cache

    subgraph group["Backup group for dasbar-test-app"]
        cache
        sibling
        app
    end
```

Asking to back up any one of these three stacks pulls in the other two — the group, not the individual stack, is what actually gets backed up.

### Determining Pause Order

Everything in the group has to be frozen at the same instant, but it still matters which order things are paused and resumed in. For example, the cache is a dependency of the app, so the app has to be paused before the cache is touched, and the app can't resume until the cache is resumed first. The cache and the sibling stack have no such relationship with each other, so they can be handled concurrently.

DASBAR then determines the pause order by drawing the group as a tree: a stack that depends on nothing sits on its own, and a stack that depends on something else is drawn underneath the thing it depends on, so dependencies always end up below the things that rely on them.

```mermaid
graph TD
    root([dasbar])
    root --> app([dasbar-test-app])
    root --> sibling([dasbar-test-sibling])
    app --> cache([dasbar-test-cache])
```

The cache doesn't get its own separate branch here even though nothing stops it from standing alone — it already appears under the app, and that's enough to place it correctly. The sibling stack, meanwhile, has no dependency relationship with anything (its link to the cache is a shared-storage one, which groups it in but doesn't impose any order), so it sits on its own.

Reading the tree bottom-up gives the order things are paused and resumed in: whatever has nothing underneath it (the cache and the sibling) forms one step, and whatever sits above something else (the app) forms the next step up. Pausing runs top-down — the app first, then the cache and sibling together — and resuming runs the opposite way, exactly as the timeline below shows:

```mermaid
flowchart LR
    A["Pause the app"]
    B1["Pause the cache"]
    B2["Pause the sibling"]
    C["Ready to snapshot"]
    D1["Resume the cache"]
    D2["Resume the sibling"]
    E["Resume the app"]

    A --> B1 --> C
    A --> B2 --> C
    C --> D1 --> E
    C --> D2 --> E
```

### Snapshots

This backup method relies on a technique called copy-on-write, or COW. Rather than copying any data, it simply marks the current state as a version that must be preserved; nothing is physically duplicated. From then on, any new write goes to a fresh location instead of overwriting the preserved data, so that version stays completely intact. This is a sharp contrast to a traditional backup, which copies every file and so takes time in direct proportion to the amount of data involved.

Since no data is copied during this process, creating the snapshot is extremely fast — typically on the order of milliseconds. Unlike a traditional copy, its speed does not scale with the amount of data present. Snapshots are also the basis for this tool's atomicity guarantee: because the snapshot covers every piece of storage in the group in a parallel, near-instant operation, there is no window in which one stack's data could drift out of sync with another's. Instead of migrating the data after this stage, we instead resume the containers to minimize downtime and then back up the frozen copies.

### Data Transfer

At this point the stack is already running again, so the backup itself proceeds without causing any further downtime. Each stack's snapshot is handed off to a tool called Restic which deduplicates the data, encrypts it, and transfers only what has changed since the previous backup — minimizing the amount of storage needed along with less data traffic and less processing time. The local snapshot is discarded after every stack in the group has finished its backup.

### Limitation

This process depends on a stack's storage being mounted as a ZFS dataset, which is generally industry best practice. **dasbar-test-subdir** is deliberately set up in violation of this, where its data lives inside a larger shared piece of storage, rather than occupying a dataset of its own.

```mermaid
graph TD
    subgraph unsafe["Incorrect Dataset Example"]
        D2[ZFS Dataset] --> V2[dasbar-test-subdir data]
        D2 --> V3[Unrelated Data]
    end
```

Freezing the shared storage in the unsafe case would freeze that unrelated data too — and freezing only the subfolder isn't possible at all. Rather than take a backup that looks complete but can't actually be trusted, DASBAR refuses to proceed and explains exactly which stack and which piece of storage is the problem.
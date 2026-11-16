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
- **Docker Compose / stack** — a group of related containers (for example, a web server and its database) that are defined, deployed, and managed together as one declarative unit.
- **Health check** — a test that a container runs on itself at regular intervals to report whether its application is actually able to serve requests, rather than merely running.
- **Journal** — a small record that DASBAR writes to disk before it pauses or stops anything and removes when a backup or restore finishes cleanly; if either is interrupted, the leftover record is what allows the interruption to be detected and undone.
- **JSON** — a structured text format that's easy for other programs to read; offered as an alternative to DASBAR's plain-text output.
- **Label** — a small piece of metadata attached to a container, which DASBAR reads to learn whether to back it up and how.
- **Manifest** — a record stored with each stack's backup that describes what the stack consisted of when it was captured: its containers, their settings, where each piece of data came from, and which backups were captured together.
- **Restic** — the backup tool DASBAR hands frozen data off to for the actual transfer, deduplication, and encryption.
- **Retention** — the rule that decides how many older backups are kept (for example, a number of daily, weekly, and monthly backups) before the oldest are removed.
- **Rollback** — returning a piece of storage to the exact state recorded in an earlier snapshot, discarding every change made since.
- **Safety snapshot** — a snapshot DASBAR takes of the current data immediately before a restore overwrites it, so that the restore can be undone.
- **Snapshot** — a frozen, read-only copy of storage as it existed at one specific instant in time.
- **Volume** — the place on disk where a container's persistent data (anything that should survive a restart) actually lives.
- **ZFS** — a common filesystem capable of taking fast, space-efficient, copy-on-write snapshots, which this tool relies on to freeze data without meaningful downtime.

## Usage

DASBAR is organized around a handful of distinct operations. What follows describes each one in terms of what it does, not how it's invoked.

- **List stacks** — `dasbar stacks`. Shows every stack DASBAR can currently see on the host, and whether each one has opted in to being backed up.

- **Inspect** — `dasbar inspect <stack>`. Shows everything DASBAR has worked out about a single stack — its storage, its dependencies, and the other stacks it would be grouped with — without taking any action.

- **Check configuration** — `dasbar config validate`. Confirms that DASBAR's settings — where backups are sent, how long they're kept, and so on — are valid and complete, without changing or backing up anything.

- **Backup** — `dasbar backup <stack>`. Pauses the stack — and anything grouped with it — takes the snapshot, resumes immediately, and sends the frozen copy off to the backup destination. The flag `--dry-run` shows which other stacks would be swept in, the order everything would be paused and resumed, which parts of their storage are actually safe to snapshot, and anything that would stop it from proceeding — all without actually modifying anything.

- **List backups** — `dasbar list [stack]`. Shows what backups exist, optionally for a single stack, read directly from the backup destination.

- **Restore** — `dasbar restore <stack>`. Brings a stack — and anything that was backed up together with it — back from a previous backup. The flag `--dry-run` shows which backups would be used, which storage would be overwritten, the order containers would be stopped and started in, and anything that would stop it from proceeding, without changing anything.

- **Recover** — `dasbar recover`. Cleans up after a backup or restore that was interrupted partway through — for example if DASBAR was killed while a stack was still paused — by returning the affected stacks to a consistent, running state.

### Implementation Status

- [x] List stacks (`dasbar stacks`)
- [x] Inspect (`dasbar inspect <stack>`)
- [x] Check configuration (`dasbar config validate`)
- [x] Run a backup dry-run (`dasbar backup <stack> --dry-run`)
- [x] Run a backup (`dasbar backup <stack>`)
- [x] List backups (`dasbar list [stack]`)
- [x] Restore (`dasbar restore <stack>`)
- [x] Recover (`dasbar recover`)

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

Only containers that are running are paused. A stopped container is not changing its data, so it is left as it is, and its storage is captured by the snapshot along with everything else.

### Ordering Within a Stack

The same method is applied a second time, inside each stack, to the services it is made of. Here the dependencies come from the stack's own Compose definition rather than from links between stacks. In **dasbar-test-app**, the web server depends on the database, so within that stack the web server is paused before the database and resumed after it.

```mermaid
flowchart LR
    A["Pause the web server"] --> B["Pause the database"]
    B --> C["Ready to snapshot"]
    C --> D["Resume the database"]
    D --> E["Resume the web server"]
```

The two passes are nested. Each step of the stack order from the previous section is carried out by working through that stack's own service order, and stacks that share a step do this concurrently. This widens the pause window slightly compared with freezing everything at once, in exchange for never leaving a service running while something it depends on is frozen.

### Checking Before Changing Anything

Before pausing anything, DASBAR builds a complete plan for the group and checks it. If any of the following are found, the backup does not start, and every problem is reported at once rather than one at a time:

- **A stack in the group has not opted in to being backed up.** Every member must have opted in, because backing up a group without one of its members would produce an inconsistent result.
- **A stack carries an unrecognized or invalid DASBAR setting.** A mistyped setting is treated as an error rather than ignored, so that it cannot silently remove a dependency.
- **A dependency loop.** If one stack depends on another that, directly or indirectly, depends on the first, no valid pause order exists. The same applies to services within a stack.
- **A declared dependency on a stack that is not on the host.** Proceeding without it would produce a group that is missing a member.
- **Storage that cannot be snapshotted on its own.** Storage that is not on ZFS at all, or that sits inside a larger dataset, as described under Limitation below.
- **A leftover journal.** A previous backup or restore of one of these stacks was interrupted and has not yet been recovered.
- **A group larger than the configured limit.** Because one link can pull several stacks into a group, a backup could otherwise pause far more containers than expected. When the group would pause more containers than the configured limit, the backup requires explicit confirmation before it proceeds.

A dry run performs exactly these checks and reports their results, along with the plan itself, without pausing or changing anything.

### Snapshots

This backup method relies on a technique called copy-on-write, or COW. Rather than copying any data, it simply marks the current state as a version that must be preserved; nothing is physically duplicated. From then on, any new write goes to a fresh location instead of overwriting the preserved data, so that version stays completely intact. This is a sharp contrast to a traditional backup, which copies every file and so takes time in direct proportion to the amount of data involved.

Since no data is copied during this process, creating the snapshot is extremely fast — typically on the order of milliseconds. Unlike a traditional copy, its speed does not scale with the amount of data present. Snapshots are also the basis for this tool's atomicity guarantee: because the snapshot covers every piece of storage in the group in a parallel, near-instant operation, there is no window in which one stack's data could drift out of sync with another's. Instead of migrating the data after this stage, we instead resume the containers to minimize downtime and then back up the frozen copies.

### Data Transfer

At this point the stack is already running again, so the backup itself proceeds without causing any further downtime. Each stack's snapshot is handed off to a tool called Restic which deduplicates the data, encrypts it, and transfers only what has changed since the previous backup — minimizing the amount of storage needed along with less data traffic and less processing time. The local snapshot is discarded after every stack in the group has finished its backup.

On the first backup, the backup destination does not exist yet. DASBAR creates it only when explicitly asked to, so that a mistyped destination is reported as an error rather than silently becoming a new, empty one.

### Presenting Snapshots at a Fixed Location

Restic decides what has changed by comparing the data against the previous backup of the same stack, and it recognizes that previous backup by the location the data was read from. A ZFS snapshot is reachable at a location that includes the snapshot's name, and DASBAR gives every snapshot a new name. Without further action, each backup would therefore look unrelated to the one before it, and restic would read and process every file again each time.

To avoid this, DASBAR makes each snapshot visible, as read-only, at a fixed location that depends only on the stack and the storage involved, and hands that location to restic. Once the stack's backup finishes, the fixed location is removed. A similar adjustment applies to the name of the machine: restic records it with each backup, and a container receives a new name whenever it is recreated, so DASBAR records every backup under one constant name.

```mermaid
flowchart LR
    S1["Snapshot from Monday<br/>(name changes every run)"]
    S2["Snapshot from Tuesday<br/>(name changes every run)"]
    F["Fixed read-only location<br/>for the stack"]
    R["Restic compares against<br/>the previous backup"]

    S1 --> F
    S2 --> F
    F --> R
```

In testing, the first backup of **dasbar-test-app** transferred its full data (roughly 15 MB), while the following backup transferred only what had changed (roughly 30 KB).

### The Manifest

The backed-up data alone is not enough to rebuild a stack. A restore also needs to know which containers existed, how they were configured, which versions of their software they used, and which backed-up folder belongs to which volume. DASBAR therefore stores a manifest with each stack's data, inside the same backup, containing:

- **The group:** a unique identifier shared by every stack backed up in the same run, the names of those stacks, and the name of the snapshot they were captured in. This is what makes it possible to tell later which backups were captured at the same instant.
- **The volumes:** where each volume originally lived, where its container expected to find it, and where its data sits inside the backup.
- **The containers:** each container's full configuration as Docker reports it, and the identity of the software image it was created from.
- **The Compose files:** the stack's Compose file and its `.env` file, when DASBAR is able to read them. When it cannot, the manifest records that they were unavailable.

The manifest is stored inside the encrypted backup. Container configuration can include passwords supplied to the container as settings, so the backup destination should be treated as holding sensitive information.

If the manifest for a stack cannot be built, that stack's backup is reported as failed, because a backup that cannot be restored properly is not considered a valid one.

### Retention and Cleanup

After every stack in the group has been sent to the backup destination, whether successfully or not, the shared snapshot is discarded. It is not needed any longer, and leaving it in place would use storage space indefinitely.

Next, DASBAR applies the retention rule to each stack that was backed up successfully: only the configured number of daily, weekly, and monthly backups are kept, and older ones are removed. The rule can be overridden for an individual stack with a label. A stack whose backup failed is not cleaned up, so a failure never reduces the number of good backups available. A failure in one stack also does not prevent the others in the group from being backed up.

### Interrupted Backups and Recovery

Resuming the containers is guaranteed whenever DASBAR itself is able to act: if anything goes wrong while the containers are paused, they are resumed before the error is reported. The one situation this cannot cover is DASBAR being stopped outright, such as by a power loss or the process being forcibly ended, because nothing is left running to resume the containers.

The journal exists for that case. Before pausing anything, DASBAR writes down which containers it is about to pause and the name of the snapshot it is about to create. It removes the record only when the backup has finished cleanly.

```mermaid
flowchart TD
    A["Write the journal"] --> B["Pause, snapshot, resume,<br/>back up, clean up"]
    B --> C["Remove the journal"]
    B -.->|"DASBAR is stopped outright"| D["Journal remains"]
    D --> E["Later backups of the affected<br/>stacks refuse to start"]
    E --> F["Recovery resumes any paused containers<br/>and discards the unused snapshot"]
    F --> G["Journal removed"]
```

While a leftover record exists, DASBAR will not start a new backup of any stack named in it, and a dry run reports this as something that would stop the backup. Recovery resumes the containers that are still paused, discards the snapshot if one was created, and removes the record only if every one of those steps succeeded, so an incomplete recovery can simply be run again.

### Measuring the Pause

The time that containers are paused is the one cost this approach imposes on running services, so DASBAR reports it after every backup, divided into three parts: pausing the containers, taking the snapshot, and resuming them. In testing, the total was typically well under one second. The snapshot step occasionally took longer, which is consistent with the storage being busy at that moment, since a snapshot must wait for pending writes to be committed. The report makes such variation visible instead of leaving it unnoticed.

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

## Listing Backups

The list of existing backups is never stored by DASBAR itself. It is read from the backup destination each time it is requested, because a separate copy could drift from reality, for example after an old backup is removed by hand. For each backup, the list shows the stack, the time it was taken, the identifier of the group it belongs to, the number of folders it contains, and the name of the snapshot it was captured from. Backups from the same run share a group identifier, and the list can be narrowed to a single stack or a single group.

## Restores

This section walks through what happens when a stack is restored from a backup, using the same example stacks as the Backups section.

### Choosing a Backup

By default, DASBAR restores the most recent backup of the requested stack. A specific backup can be chosen instead, either by its identifier as shown in the list of backups, or by a point in time, in which case the most recent backup taken at or before that time is used.

### Restoring the Whole Group

A backup of **dasbar-test-app** was taken together with **dasbar-test-cache** and **dasbar-test-sibling**, at the same instant. Restoring only one of them would leave the group in a combination that never existed, such as an app whose database refers to cache entries from a different point in time. DASBAR therefore restores every stack in the group from the same run, which it identifies using the group identifier recorded in each manifest.

```mermaid
graph LR
    req(["Restore requested for<br/>dasbar-test-app"])
    subgraph run["Backups from the same run"]
        app([dasbar-test-app])
        cache([dasbar-test-cache])
        sibling([dasbar-test-sibling])
    end
    req --> app
    app -->|"same group identifier"| cache
    app -->|"same group identifier"| sibling
```

If the backup of any member from that run is no longer available, for example because it was removed by the retention rule, DASBAR refuses to proceed rather than restore an incomplete group. Storage that is shared between stacks, such as the storage used by both the cache and the sibling, is restored only once, since both stacks' copies come from the same snapshot.

### Restoring In Place

DASBAR restores each stack's data back to the storage it originally came from, and it stops and starts the stack's existing containers rather than creating new ones. This follows the same principle as the rest of the tool: DASBAR only works with what Docker already knows, and whatever originally deployed a stack remains responsible for how that stack is defined. As a result, a stack must still exist on the host to be restored. A stack that has been removed must first be deployed again by the tool that manages it; DASBAR names the Compose file recorded in the manifest to assist with this.

### Checking Before Changing Anything

As with a backup, DASBAR builds a full plan before it changes anything, and refuses to proceed if anything in that plan is unsafe. The following prevent a restore:

- **A stack in the group no longer exists on the host.**
- **A container is paused.** Its state is uncertain, so it must be resumed or stopped by hand first.
- **A piece of storage is no longer where it was.** If the location that held a stack's data is no longer the root of its own dataset, a safety snapshot of it cannot be taken.
- **A piece of storage is not visible to DASBAR.** Writing to a location that DASBAR's container cannot see would place the data inside the container rather than on the actual storage, so the restore would appear to succeed while changing nothing.
- **Other storage is mounted inside the restored storage.** Restoring removes files that are not part of the backup, which would include the contents of that other storage.
- **A stack outside the group uses the same storage.** Its data would be overwritten while it is still running.

DASBAR also reports changes since the backup was taken that do not prevent a restore but may deserve attention, such as containers that have been added or removed, or containers now running a different version of their software than the one the data was created with. A dry run shows this full plan without stopping or changing anything. A real restore shows the same plan and asks for confirmation before it continues.

### Order of Operations

Unlike a backup, a restore stops the containers instead of pausing them, since their data is about to be replaced and they must not be running when that happens. The order is the same as the pause order described in the Backups section: dependents first when stopping, and dependencies first when starting. When starting, DASBAR waits for each step to be running before beginning the next one. For a container that has a health check, it also waits until the container reports itself as healthy, so that the app is never started before the cache it depends on is able to serve it.

```mermaid
flowchart LR
    A["Stop the app"]
    B1["Stop the cache"]
    B2["Stop the sibling"]
    C["Safety snapshot,<br/>then restore the data"]
    D1["Start the cache<br/>and wait until ready"]
    D2["Start the sibling<br/>and wait until ready"]
    E["Start the app<br/>and wait until ready"]

    A --> B1 --> C
    A --> B2 --> C
    C --> D1 --> E
    C --> D2 --> E
```

Only containers that were running before the restore are stopped and started again. A container that was already stopped remains stopped.

### The Safety Snapshot

Before any data is replaced, DASBAR takes a snapshot of the current state of every piece of storage it is about to restore, in a single atomic operation, in the same way it does during a backup. This safety snapshot is a complete record of the data as it was immediately before the restore, and it makes the restore reversible.

After a successful restore, the safety snapshot is kept rather than discarded, and DASBAR reports how to roll the storage back to it, as well as how to discard it once it is no longer needed. Because it preserves the data that was replaced, the safety snapshot continues to use storage space until it is discarded.

### Restoring the Data

Each piece of storage is then restored from the backup by restic. Files that are present in the backup are written back, and files that are not present in the backup are removed, so that each piece of storage matches the backup exactly rather than containing a mixture of old and new data.

If restoring any one piece of storage fails, DASBAR rolls every piece of storage in the group back to the safety snapshot and starts the containers again. The stacks are then exactly as they were before the restore began, and the failure is reported.

```mermaid
flowchart TD
    A["Stop the containers"] --> B["Take the safety snapshot"]
    B --> C["Restore each piece of storage"]
    C -->|"All succeed"| D["Start the containers"]
    D --> E["Keep the safety snapshot<br/>so the restore can be undone"]
    C -->|"Any one fails"| F["Roll every piece of storage<br/>back to the safety snapshot"]
    F --> G["Discard the safety snapshot"]
    G --> H["Start the containers;<br/>nothing has changed"]
```

### Containers That Do Not Start

If a container fails to start, stops unexpectedly, reports itself as unhealthy, or does not become ready within the allowed time, DASBAR reports it and does not start the containers within the same stack that depend on it. Other stacks in the group continue to be started. The restored data is left in place in this case, because the restore itself succeeded; the problem lies with the application, and the safety snapshot remains available if the restore needs to be undone.

### Interrupted Restores and Recovery

A restore uses the journal in the same way a backup does. Before stopping anything, DASBAR records which containers it is about to stop, which storage it is about to restore, and the name of the safety snapshot, and it updates the record as the restore progresses. While the record exists, no backup or restore of the affected stacks will start.

If DASBAR is stopped outright partway through a restore, recovery uses the last recorded step to decide how to return the stacks to a consistent state:

```mermaid
flowchart TD
    A["Leftover restore journal"] --> B{"How far did<br/>the restore get?"}
    B -->|"Before any data changed"| C["Start the containers<br/>and discard the safety snapshot"]
    B -->|"While data was being restored"| D["Roll every piece of storage<br/>back to the safety snapshot"]
    D --> C
    B -->|"After all data was restored"| E["Start the containers<br/>and keep the safety snapshot"]
    C --> F["Journal removed"]
    E --> F
```

If the rollback itself fails, recovery leaves the containers stopped rather than starting them on data that may be only partially restored, and the record is kept so that recovery can be run again once the problem is resolved.

## Host Requirements

DASBAR is delivered as a container, but the work it does affects the host that runs it. For a backup or restore to proceed, the container needs the following:

- **Control of Docker.** Access to the host's Docker, in order to find the stacks, to pause and resume their containers during a backup, and to stop and start them during a restore.
- **Access to the storage system.** Access to the host's ZFS devices, so that datasets can be examined and snapshots created and discarded.
- **An elevated permission.** Creating snapshots and presenting them at a fixed location both require an administrative permission that containers do not receive by default. On hosts where Docker applies a default security profile that blocks this kind of operation even when the permission is granted, that profile must be relaxed for the DASBAR container only.
- **A matching view of storage.** The storage must be visible inside the container at the same locations as on the host, because the snapshots are read from the storage's own location, and a restore writes the data back to that same location.
- **A place for the journal.** The directory holding the journal must be kept outside the container, so that it survives the container being recreated. Otherwise, a record left by an interrupted backup or restore could be lost along with the container.
- **Access to the backup destination,** including its password.

Keeping the backup destination on different storage from the data being backed up is strongly recommended. A destination on the same storage offers no protection if that storage fails.

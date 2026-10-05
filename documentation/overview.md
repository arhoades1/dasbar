## Abstract

The DASBAR (**D**ocker **A**tomic **S**napshots, **B**ackups, **A**nd **R**ecovery) tool was created to address the problem of safely creating backups in containerized environments where live-replication isn't possible, dependencies are complex, and high-availability is crucial. This tool also provides fully atomic backups, guaranteeing an exact replica of any affected stacks in the case of a restore event. Lastly, tool is built to be easily deployed and configured, living in the same containerized environment.

## Industry Problem

Backing up a containerized stack safely — without downtime, without corrupting its data, and without leaving a dependent service's state behind — is harder than it looks, and the common approaches each fall short in a different way.

**Container Backup Chaos:** The common way to back up a containerized environment is container by container, or volume by volume. This system is fragile, and there's no single mechanism that covers every stack the same way, so coverage gaps tend to go unnoticed until a restore is actually needed.

**Downtime:** The safe way to get a clean copy of a running service's data is to completely stop it first, copy the data, and start it again. While this method does work, critical services cannot be accessed for minutes, hindering uptime. While live-replication exists for some services today, not everything is covered.

**Truly Atomic Backups:** A backup that only covers one container's volume while a dependent container keeps changing its own state at the same time can look fine right up until a restore shows the pieces never actually agreed with each other. Getting a truly atomic copy of everything the stack, and anything it depends on, touches, at one exact instant is typically very complex. This same gap shows up a second way, independent of live writes. A compose file is typically tracked in git while the actual data those containers write to is backed up separately. Nothing keeps the two in sync. A compose file could change between data backups, so restoring an old data backup against whatever compose file happens to be checked out at the time can reconstruct a stack that never actually existed in that combination.

## High-Level Solutions

DASBAR is built to close each of those gaps at once, rather than trading one off against another, through three design choices that work together.

**Stack-first approach:** DASBAR treats the whole compose stack as the unit of backup, not one container or one volume in isolation, and extends that same boundary across stacks wherever they share storage or declare a dependency on each other. Capturing everything a stack depends on at once, instead of volume by volume or stack by stack, is what makes the result genuinely atomic rather than merely consistent-looking.

**Pause + Snapshot:** Rather than fully stopping containers, DASBAR pauses every containerized process in the stack by order of dependency, creates a ZFS snapshot on all of them concurrently, and resumes in reverse-order. This operation takes milliseconds to perform instead of minutes since containers don't need to re-initialize. After the containers are resumed, the snapshots are then backed up.

**Simplicity:** DASBAR ships as a container image, so it drops into the same environment it backs up instead of needing a separate host install. The tool is declarativly configured, can be run either automatically or by-hand, and ships with an intuitive CLI.

## The idea

ZFS can snapshot a dataset, creating a copy-on-write, point-in-time copy that takes milliseconds, regardless of how much data is on it. That snapshot creation is the only part of the backup process that is near instant, so DASBAR only takes down services for that operation.

```mermaid
flowchart LR
    subgraph fast["Bounded by snapshot time (milliseconds)"]
        direction LR
        A["Pause stack"] --> B["Take snapshot"] --> C["resume stack"]
    end
    subgraph slow["Not time critical"]
        direction LR
        D["Back up frozen snapshot"]
    end
    C --> D
```

Downtime is bounded by how fast ZFS can snapshot a dataset, not by how much data is in it or how fast the backup destination is. The actual upload is handled by restic, which utilizes deduplication, encryption, and incremental storage so DASBAR doesn't have to reinvent the wheel. This runs afterward against the frozen snapshot, with the stack already back online.

This single-operation design is also what makes the result genuinely atomic, not just fast. ZFS can snapshot several datasets in parallel while the containers are paused, so every volume in a stack — and every stack in a backup group — is captured at the exact same instant, rather than through a sequence of separate copies that could each land moments apart.

## Why pause the whole stack

It's tempting to only pause the containers that own a volumes and leave the rest of the stack running. If an app container keeps running while a database is paused, its requests will hang or fail mid-snapshot and the app's state can end up inconsistent with the database. Pausing every container in the stack for the snapshot window makes "crash consistency" actually true of the whole stack, not just one service in it.

## Why stacks get grouped

- **They share storage.** If two stacks' volumes resolve to the same ZFS dataset, both services that utilize it need to be paused before a snapshot.
- **They're dependent** An app stack calling a separate, shared Postgres stack over the network has no filesystem link for DASBAR to detect, so this is declared explicitly with a `dasbar.depends_on` label. DASBAR treats a missed automatic detection as a correctness bug worth guarding against with code, but treats cross-stack dependency as something only a human can reliably state — a label costs one line in a compose file; a wrong heuristic costs a silently inconsistent backup.

Either kind of link pulls both stacks into one backup group: paused together, snapshotted together in one atomic ZFS operation, and restored together.
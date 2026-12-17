# Docker Atomic Snapshots, Backups, And Recovery
Andrew Rhoades  |  Miami University ECE Graduate Student  |  December 2026
<div style="page-break-after: always;"></div>

## Abstract
Applications deployed as Docker Compose stacks spread their data across several containers and storage volumes, and a backup of such an application is only reliable if every volume is captured at the same instant. Existing backup methods force a trade-off. Stopping containers produces a consistent copy but takes services offline for the full length of the backup, copying data while containers run avoids downtime but risks inconsistent or corrupt backups, and mixing per-service procedures is difficult to manage and can easily be done incorrectly. This report presents DASBAR (Docker Atomic Snapshots, Backups, And Recovery), an open-source command-line tool that backs up entire stacks, along with every stack it shares storage with or depends on, as a single atomic unit. DASBAR briefly pauses every container in dependency order, captures all of the stack's data in one ZFS copy-on-write snapshot, and resumes the stack immediately, before transferring the frozen data to an encrypted, deduplicated Restic repository. Service interruption is therefore limited to the time it takes to create a snapshot, regardless of data size or backup destination speed. Dependencies between stacks are detected automatically through shared storage or declared through Docker labels, and dry runs, strict validation, an on-disk operation journal, and safety snapshots ensure that DASBAR refuses to produce an unsafe backup and that an interrupted backup or restore can always be recovered. Packaged as a Docker image, DASBAR runs in the same environment it protects and provides a foundation for future work in container backup and recovery.
<div style="page-break-after: always;"></div>

## Table of Contents
```table-of-contents
```
<div style="page-break-after: always;"></div>

## Introduction and Background
Organizations of every size depend on the data their applications produce, from customer records and financial transactions to internal documents and system configuration. Losing that data, whether to hardware failure, human error, software bugs, or ransomware, can halt operations entirely, and a backup is often the only path to recovery. A backup, however, is only as valuable as its ability to be restored. A backup that was captured incorrectly may appear complete for months, only to fail at the moment it is needed most.

At the same time, the way applications are deployed has changed significantly. Rather than installing software directly onto a server, organizations increasingly run their applications in containers, commonly using Docker [1]. A single application is often split into several cooperating containers, which are defined and managed together as a stack. This approach is common not only in large enterprises, but also in small businesses, development teams, and self-hosted environments, where a single server may run dozens of stacks side by side. Containers make applications easier to deploy, update, and move between machines, but they also spread an application's data across several separate storage volumes, each belonging to a different container. Backing up these environments correctly requires every one of those volumes to be captured at the same moment, which existing approaches struggle to do without taking the application offline.

This report presents DASBAR (Docker Atomic Snapshots, Backups, And Recovery), a tool developed to address this problem. DASBAR backs up an entire Docker Compose [2] stack, along with any other stacks it shares storage with or depends on, as a single atomic unit. It does so by briefly pausing every container in the stack, capturing all of its data at once using ZFS [3] copy-on-write snapshots, and resuming the stack immediately, before transferring the captured data to an encrypted, deduplicated backup repository using Restic [4]. As a result, services are interrupted only for the moment it takes to create a snapshot, regardless of how much data they hold. DASBAR can also restore a stack, and every stack captured with it, to the exact same instant, with safeguards that roll back any restore that fails partway through. It is intended for administrators of Linux servers running Docker with ZFS storage, such as TrueNAS SCALE [5] systems.

## Literature Review and Technical Context
This project builds on several technologies and concepts. This section defines each of them, in the order they build on one another, to provide the background needed for the rest of the report.

#### Containers
Containerization is a way of packaging an application together with everything it needs to run, such as its code, libraries, and settings, into a single self-contained unit. Containers are created from images, which are read-only templates that describe exactly what a container should include, so the same image produces the same container on any machine. Unlike a virtual machine, which emulates an entire computer with its own operating system, a container shares the operating system of the machine it runs on while remaining isolated from the other containers around it, as shown in Figure 1. This makes containers lightweight and quick to start, so a single host can run many of them side by side. Containers are also designed to be stateless. They can be removed and recreated at any time without affecting the application, as long as its data is persisted.

**FIGURE 1 - Virtual Machines Compared with Containers:**

```mermaid
flowchart TB
    subgraph vms["Virtual Machines"]
        direction TB
        va["App A"] --- osa["Guest Operating System"]
        vb["App B"] --- osb["Guest Operating System"]
        osa --- hyp["Hypervisor"]
        osb --- hyp
        hyp --- hw1["Host Hardware"]
    end
    subgraph cts["Containers"]
        direction TB
        ca["App A"] --- eng["Docker Engine"]
        cb["App B"] --- eng
        eng --- hos["Shared Host Operating System"]
        hos --- hw2["Host Hardware"]
    end
```

#### Docker and Docker Compose
Docker is the most widely used platform for building and running containers. It provides the tools to create images, start and stop containers, and connect them to networks and storage, along with an API that other software can use to control containers in the same way. Docker Compose is a companion tool for applications made up of several containers. Instead of starting each container imperatively by hand, an administrator describes the entire application in a single declarative file, listing each container, its image, its settings, its storage, and the containers it depends on. Docker Compose then creates and manages all of them together as one project.

#### Stacks and Microservices
Modern applications are often divided into microservices, where each part of the application runs as its own small, independent service. A typical web application might consist of a web front-end, a database, and a cache, each running in its own container. A group of containers defined together in one compose file is commonly called a stack.

#### Volumes and Persistent Data
Because containers are disposable, any data written inside a container is lost when the container is removed. Data that must be kept is instead stored in persistent volumes, which are locations on the host's storage that are attached to a container. A volume outlives the container that uses it, so a container can be recreated from a newer image while its data stays in place. Volumes therefore hold everything that makes an application's state unique, and are what a backup of a containerized application actually needs to protect.

#### Filesystems and ZFS
A filesystem is what an operating system uses to organize and store files on a disk. ZFS is an advanced filesystem that is widely used in servers and storage appliances such as TrueNAS. ZFS combines one or more physical disks into a storage pool, and divides that pool into datasets, each of which behaves like its own separate filesystem with its own settings. ZFS also checks every piece of data it stores against a checksum, so that corruption on disk is detected rather than silently returned. Because many ZFS operations, including snapshots, work on whole datasets, DASBAR requires each volume to be stored in a dataset of its own.

#### Copy-on-Write and Snapshotting
Traditional filesystems overwrite data in place, so any change replaces the old data permanently. Copy-on-write filesystems such as ZFS instead write every change to a new location on disk and leave the old data untouched, which makes snapshotting possible. A snapshot is a read-only, point-in-time copy of a dataset, created by marking the current data as preserved rather than by copying it. Because no data is copied, a snapshot is created in milliseconds regardless of how much data the dataset holds, and it only begins to use extra space as the live data changes afterward. Figure 2 shows how a snapshot keeps pointing to the original data after the live dataset is changed. ZFS can also snapshot several datasets in the same storage pool in a single atomic operation. Atomic means the operation happens all at once or not at all, so every snapshot reflects the exact same instant, with no gap in which one dataset could change while another is being captured. Other technologies offer snapshots as well, but with different limitations, as shown in Table 1.

**TABLE 1 - Snapshot Technology Comparison:**

| Technology | Snapshot Speed                    | Multiple Volumes at Once               | Data Integrity                   |
| ---------- | --------------------------------- | -------------------------------------- | -------------------------------- |
| ZFS        | ✅ - Near-instant, any data size   | ✅ - Atomic across datasets in one pool | ✅ - Checksums on every block     |
| Btrfs [6]  | ✅ - Near-instant, any data size   | ⚠️ - One subvolume at a time           | ✅ - Checksums on every block     |
| LVM [7]    | ⚠️ - Fast, but slows later writes | ⚠️ - One logical volume at a time      | ⚠️ - Depends on filesystem above |

**FIGURE 2 - Copy-on-Write Snapshot Before and After a Change:**

```mermaid
flowchart LR
    subgraph before["Before a Change"]
        direction TB
        live1["Live Dataset"] --> a1["Block A"]
        live1 --> b1["Block B"]
        snap1["Snapshot"] --> a1
        snap1 --> b1
    end
    subgraph after["After Block B Is Changed"]
        direction TB
        live2["Live Dataset"] --> a2["Block A"]
        live2 --> b2new["Block B' (new location)"]
        snap2["Snapshot"] --> a2
        snap2 --> b2old["Block B (preserved)"]
    end
    before --> after
```

#### Backup Consistency
A backup is consistent if it can be restored to a state the application can actually use. Backups are commonly described at two levels of consistency. A crash-consistent backup captures data exactly as it would be found if the machine had suddenly lost power, with every file frozen at the same instant but without the application being given a chance to finish what it was doing. Many applications, including most databases, are designed to recover from this state on their own, for example by replaying a log of recent changes when they start up. An application-consistent backup goes a step further, where each application is asked to finish its work and save everything to disk before the capture, so no recovery is needed afterward, but every application needs its own procedure to make this happen. DASBAR provides crash consistency across every volume, container, and related stack, which applies to any application without special support.

#### Pausing and Stopping Containers
Docker offers two ways to halt a running container. Stopping a container asks its application to shut down, after which the application must fully start up again, reloading its data and reconnecting to other services, which can take anywhere from seconds to minutes. Pausing a container instead instantly freezes every process inside it in place using a feature of the Linux kernel. A paused container does nothing and writes no data, but it keeps everything held in memory, and when it is resumed, its processes continue exactly where they left off, unaware that they were ever paused.

#### Backup Repositories, Deduplication, and Encryption
A backup repository is the location where backups are stored, such as an external disk, another server, or a cloud storage service. Restic, the backup tool DASBAR uses, stores data in its repository using deduplication: files are split into small chunks, and each unique chunk is stored only once, no matter how many backups contain it. As a result, each backup after the first only adds the data that has changed, making repeated backups fast and space-efficient. Restic also encrypts everything before it is written, so the contents of the repository cannot be read without its password, even if the storage itself is compromised.

#### Retention Policies
Keeping every backup forever would eventually fill any repository or incur large costs, so backups are often pruned according to a retention policy, which decides how many backups to keep. A common approach is to keep a set number of daily, weekly, and monthly backups. For example, a policy might keep the last seven daily backups, four weekly backups, and six monthly backups, providing fine-grained recovery points for recent data and coarser ones further into the past.

## Problem Definition
Locally hosted services are increasingly deployed as Docker Compose stacks, where applications are often composed of microservices. For example, a single application could be composed of a web front-end, a database, and a cache, with each one managed as its own container. Each container writes its persistent state to its own storage volume, but an application backup is only in a correct state when every volume reflects the same moment in time. A backup method for such an environment can be judged against three criteria: safety, speed, and simplicity.

#### Safety
A backup is only useful if it can be restored to a working state, which requires the captured data to be consistent and free of corruption. Consistency must hold at three levels. Within a single service, data that is spread across several volumes must be captured at the same instant, or the volumes may disagree when restored. Across the containers of a stack, every dependent container must stop writing during the capture, including those that don't hold data, because an application that continues to run while its database is stopped will have its requests stall or fail, and any state it records elsewhere will no longer match the captured database. Across stacks, a stack that shares storage with another cannot be backed up in isolation, because restoring it alone would pair its data with another stack's data from a different moment. Figure 3 illustrates all three levels of consistency. Achieving consistent backups is a common challenge, and backup procedures are often implemented incorrectly.

**FIGURE 3 - Consistency Across Volumes, Containers, and Stacks:**

```mermaid
flowchart LR
    subgraph appStack["App Stack"]
        web["Web Front-End"] -->|"sends requests to"| db["Database"]
        db --- data[("Data Volume")]
        db --- log[("Log Volume")]
    end
    subgraph cacheStack["Cache Stack"]
        cache["Cache"] --- shared[("Shared Volume")]
    end
    subgraph siblingStack["Sibling Stack"]
        sibling["Sibling Service"]
    end
    sibling --- shared
    web -->|"depends on"| cache
```

#### Speed
Producing a reliable copy of a service's data generally requires the service to stop completely while the copy is made, and during that time the service is unavailable to its users - potentially costing a company revenue. A suitable backup method keeps this interruption as short as possible.

#### Simplicity
A backup method that requires a separate procedure for each service, a separate installation on the host, or detailed knowledge of each application's internals is difficult to apply consistently, and incorrect implementations tend to go unnoticed until data must be recovered. A suitable method applies the same procedure to every stack, runs within the environment it protects, and is configured through the mechanisms already used to deploy the stacks. Additionally, it should be easy to interface with and have well-written documentation.

#### Where Existing Methods Fall Short
Common methods typically satisfy at most two of these criteria. The most reliable method is to stop every container, copy its data, and start the containers again. This produces a consistent copy, but the services remain unavailable for the full duration of the backup, which can extend to many minutes for large datasets. The opposite approach is to copy the data while the containers continue to run. This avoids the interruption, but files change while they are being read, so the resulting backup may be internally inconsistent, leading to failed restores. In practice, administrators frequently combine several differing methods with application-specific tools, such as a database's own export or replication mechanism, and choosing a different procedure for each container. Such tools can produce consistent copies of the services they support, but the collection of separate procedures that results neither fully atomic backups nor coordinates the capture of related stacks. Table 2 summarizes how each method performs against the three criteria, and Figure 4 illustrates how long services are offline under each approach.

**TABLE 2 - Container Backup Method Comparison:**

| Backup Method      | Safety                                   | Speed                                     | Simplicity               |
| ------------------ | ---------------------------------------- | ----------------------------------------- | ------------------------ |
| Copy While Stopped | ✅ - Perfect consistency                  | ⚠️ - Not good for critical infrastructure | ✅ - Easy to implement    |
| Copy While Running | 🛑 - High chance of data inconsistencies | ✅ - Containers keep running               | ✅ - Easy to implement    |
| Mixed Procedures   | ❓ - Depends on implementation            | ❓ - Depends on implementation             | ⚠️ - Difficult to manage |

**FIGURE 4 - Service Downtime During a Backup (Illustrative):**

```mermaid
gantt
    dateFormat HH:mm
    axisFormat %H:%M
    section Copy While Stopped
    Services offline for the full copy :crit, s1, 00:00, 30m
    section Copy While Running
    Services online, data changing during copy :r1, 00:00, 30m
    section DASBAR
    Pause, snapshot, resume :crit, d1, 00:00, 1m
    Restic transfer, services online :d2, after d1, 29m
```

#### Criteria
The problem addressed by this project is the absence of a single backup method that is simple to use, minimizes downtime, and most importantly enforces data consistency. Such a method must limit the interruption to services to a brief period that does not grow with the size of the data. It must capture every volume of a stack, every container in it, and every stack related to it at a single instant, and restore them all to that same instant. Finally, it must apply one procedure to every stack and run within the same containerized environment it protects.

#### Scope
The scope of the project is limited to Linux hosts running Docker, with applications deployed as Docker Compose stacks and their volumes stored on ZFS datasets. ZFS was chosen because it can create atomic, point-in-time snapshots of several datasets in milliseconds, regardless of the amount of data they contain. The project does not address clustered orchestration platforms such as Kubernetes [8], nor hosts using other filesystems, except to the extent that the tool can inspect and plan for them. The consistency provided is crash consistency, meaning that a restored stack is equivalent to one that lost power at a single instant.

## Methodology/Engineering Approach
DASBAR combines several clever approaches that allow it to achieve atomic and consistent backups while performing quickly and having an intuitive interface.

#### Automatic Dependency Detection
Rather than asking the administrator to list which services and stacks must be backed up together, DASBAR can determine this every time it runs. It scans every container on the host, resolves each volume to the ZFS dataset it is stored on, and identifies any stacks that share a dataset. Within each stack, it reads the dependencies Docker Compose already records between services. From this information, DASBAR builds a dependency tree and arranges it into layers, as shown in Figure 5. These layers decide the order in which services are paused, resumed, and restored. Because this information is recomputed on every run rather than stored, a newly added stack or a changed dependency is picked up automatically, and the backup can never use outdated information.

**FIGURE 5 - Dependency Tree and the Layers Derived from It:**

```mermaid
flowchart LR
    subgraph tree["Dependency Tree"]
        direction TB
        group([Backup Group]) --> app([App Stack])
        group --> sibling([Sibling Stack])
        app --> cache([Cache Stack])
    end
    subgraph layers["Layers"]
        direction TB
        L2["Layer 2: App Stack"]
        L1["Layer 1: Cache Stack, Sibling Stack"]
        L2 -->|"paused first, resumed last"| L1
    end
    tree --> layers
```

#### Container Pausing
Stopping a container shuts its application down, and starting it again means the application has to fully reinitialize, which can take minutes. Pausing instead freezes every process in the container in place, so no further data is written, and resuming lets those processes continue exactly where they left off. DASBAR pauses every container in the stack, including those that don't hold data, so that no running service is left sending requests to a frozen one. Pausing happens in dependency order, starting with the services that depend on others, and resuming happens in the reverse order, so a dependency is always available before anything that relies on it.

#### Copy-on-Write Snapshots
ZFS, the filesystem DASBAR is built on, doesn't overwrite data in place; it writes changes to new blocks instead. This lets it create a snapshot, a read-only, point-in-time copy of a dataset, in milliseconds regardless of how much data the dataset holds, since nothing has to be copied at the time the snapshot is taken. ZFS can also snapshot several datasets in one atomic operation, so every volume in a stack is captured at the exact same instant. Separating the actual migration of data means that the stack can be resumed immediately, leading to a negligible amount of downtime. Figure 6 shows these two phases of a backup.

**FIGURE 6 - Capture Phase and Transfer Phase of a Backup:**

```mermaid
flowchart LR
    subgraph capture["Capture Phase: Services Paused"]
        direction LR
        A["Pause containers<br/>(dependents first)"] --> B["One atomic ZFS snapshot<br/>of every dataset"] --> C["Resume containers<br/>(dependencies first)"]
    end
    subgraph transfer["Transfer Phase: Services Running"]
        direction LR
        D["Restic backs up<br/>the frozen snapshot"] --> E["Snapshot discarded,<br/>retention applied"]
    end
    C --> D
```

#### Restic
Once the stack is running again, DASBAR hands the frozen snapshot to Restic, which copies it to the backup repository. Restic encrypts the data and deduplicates it, so data that hasn't changed since the last backup isn't stored again, and each backup after the first only adds what has changed. Because this transfer happens after the stack has resumed, the time it takes, whether it's writing to a local disk or a remote server, has no effect on how long the services are offline. Restic also handles retention, pruning old backups according to a daily, weekly, and monthly policy.

#### Configuration
Per-stack settings are stored as Docker labels on the stack's own containers, rather than in a central configuration file. A stack is opted in with `dasbar.enable`, can override its retention policy with `dasbar.retention.*`, and can declare a dependency on another stack with `dasbar.depends_on`. Because these labels live in the stack's own compose file, a stack's backup settings are kept alongside the stack itself and are deployed with it, so they can't drift out of sync with what is actually running. DASBAR is also strict about these labels: any unknown `dasbar.*` label is treated as an error, so a typo can't silently remove a dependency.

#### Hosting Location
DASBAR is built to run in the same environment it protects. It ships as a container image, so it can be deployed alongside the stacks it backs up instead of requiring a separate installation on the host. All information about the stacks is read through the Docker API rather than from compose files on disk, so DASBAR works the same way no matter how a stack was deployed, whether by hand with `docker compose` or through a stack manager. Global settings, such as the backup repository and default retention, are set through environment variables, the same way the other containers on the host are configured. DASBAR can be run by hand through its command-line interface or on a schedule, using the same commands either way.

#### Dry Runs
Furthering the commitment to safety, every command that changes the system also offers a dry run. A dry run discovers the stack, works out its backup group, and shows the full plan, including the dependency tree, the order containers would be paused in, each volume's dataset, and every step a real run would take, all without pausing or changing anything. It also reports anything that would block a real run, such as a volume that isn't at the root of its own dataset, a stack in the group that hasn't been enabled, or a dependency loop. Rather than producing a backup that might not restore, DASBAR refuses to run in any of these cases and explains why, and the dry run lets an administrator find and fix these problems ahead of time.

#### Failure Handling
Failure handling was designed on the assumption that a run can be interrupted at any point. While DASBAR is running, the pause is structured so that the containers are always resumed, even if the snapshot fails. That protection is lost if DASBAR itself is killed, for example by a power failure, so before it pauses anything, it writes a small journal to disk and updates it as each step completes. If a later run finds a leftover journal, it refuses to touch the affected stacks until the `recover` command has resumed any paused containers and removed any leftover snapshots. Restores follow the same approach: before any data is overwritten, DASBAR takes a safety snapshot of every affected dataset, and if any part of the restore fails, every dataset is rolled back to that snapshot and the stacks are started again. Figure 7 shows how a backup handles each of these failures.

**FIGURE 7 - Failure Handling and Recovery During a Backup:**

```mermaid
flowchart TD
    J["Write journal to disk"] --> P["Pause containers"]
    P --> S{"Snapshot succeeded?"}
    S -->|"Yes"| R["Resume containers"]
    S -->|"No"| RE["Resume containers and report the error"]
    R --> T["Restic transfer and cleanup"]
    T --> C["Clear journal"]
    P -.->|"DASBAR killed"| K["Journal left on disk"]
    K --> N["Later runs refuse the affected stacks"]
    N --> RC["dasbar recover: resume containers,<br/>remove snapshot, clear journal"]
```

#### Built on Trusted Tools
Finally, DASBAR is built on widely trusted tools. ZFS has been in production use for over two decades and is widely relied on for data integrity in enterprise environments. Restic is a mature open-source backup tool with a well-documented repository format. Docker is the standard platform for running containerized applications. DASBAR's role is to coordinate these tools, deciding what to pause and what to capture together, while leaving snapshotting, storage, and container control to the tools built for them. This keeps DASBAR simple and means its backups can be inspected and restored with Restic directly, even without DASBAR.

## Project Implementation and Work Performed
The work carried out on this project covered the full development of DASBAR, from its initial design through a fully-working tool that has been tested on running stacks. This included writing the design documents that determined the system architecture, implementing the command-line tool, packaging it as a Docker image, building a test environment, and writing documentation for both technical and non-technical readers. Throughout the project, I coordinated with Mike Schuetter at Encore Technologies, who served as my industry advisor, and Dr. Mark Scott at Miami University, who served as my graduate advisor. Development started with the most essential pieces and branched out once that foundation was in place. DASBAR is used entirely through its command-line interface (CLI), which is written in Python [9] using Typer [10]. The commands are summarized in Table 3.

**TABLE 3 - DASBAR CLI Commands:**

| Command            | Purpose                                                                   |
| ------------------ | ------------------------------------------------------------------------- |
| `backup --dry-run` | Shows the backup plan and anything blocking it, without changing anything |
| `backup`           | Pauses the group, snapshots it, resumes it, and backs it up with Restic   |
| `restore`          | Restores a stack and its group in place, with rollback on failure         |
| `recover`          | Cleans up after an interrupted backup or restore                          |
| `list`             | Lists existing backups, read directly from Restic                         |
| `inspect`          | Shows a single stack's containers, labels, datasets, and backup group     |
| `stacks`           | Lists every stack on the host and whether it is enabled for backup        |
| `config validate`  | Checks the global settings, password file, and backup repository location |

#### Implementing the Command-Line Tool
DASBAR is written in Python and is used through its command-line interface, built with Typer. Settings and records, such as the global configuration and each backup's manifest, are validated with Pydantic [11], containers are controlled through docker-py [12], the official Python library for the Docker API, and ZFS and Restic are run as separate programs controlled by DASBAR. Development began with discovery, grouping, and ordering, which were first exposed through the backup dry run, so the planning rules could be tested against real stacks before any command was able to change them. From there, the work branched out to the commands that act on the system: `backup` and `recover`, then `list` along with each backup's manifest, and finally `restore`, alongside the smaller `inspect`, `stacks`, and `config validate` commands. In total, the DASBAR consists of approximately 3,000 lines of application code.

#### Packaging as a Docker Image
DASBAR is packaged as a Docker image so it can run alongside the stacks it protects. The image is built in two stages, keeping build tools out of the final image, and includes the ZFS command-line tools along with a pinned version of Restic, so nothing beyond Docker itself needs to be installed on the host. Because DASBAR controls the host's containers and storage, the container needs more access than a typical application, including the Docker socket to pause and inspect containers, access to the host's ZFS device and processes to create and destroy snapshots, a configuration directory for the repository password, and a directory for the journal which must survive the container being recreated so an interrupted run can still be recovered. Getting this working on a real ZFS host raised several problems that didn't appear in automated testing. Creating a snapshot from inside a container failed with a permission error until the container was granted the `SYS_ADMIN` capability. In addition, ZFS exposes each snapshot at a path that includes its unique name, which kept Restic from recognizing each backup correctly, so DASBAR now mounts each snapshot at a fixed path before backing it up. The image is published to a container registry, from which it can be pulled and deployed as a long-running container through a stack manager.

#### Building a Test Environment
A test environment was built to exercise each scenario DASBAR has to handle and consists of four small stacks - a web server and database spread across several datasets, a Redis [13] cache, a container which shares the cache's dataset, and a deliberately misconfigured stack whose volume sits inside a larger dataset rather than at the root of its own. Because the app stack declares a dependency on the cache, and the sibling shares the cache's dataset, backing up any of the first three produces a single group of all three, covering both automatic detection and declared dependencies, while the fourth is refused. The stacks run on a dedicated set of ZFS datasets on a Dell server running TrueNAS and is deployed through the Arcane [14] stack manager, together with a DASBAR runner container and a local Restic repository, so backups and restores can be tested without touching real data. Alongside this environment, the project has over a hundred automated tests covering each component. These use stand-ins for Docker, ZFS, and Restic, so they can run on any machine.

#### Writing Documentation
All documentation was written in Markdown [15] and stored in the project's repository alongside the code, so it is versioned with the code and readable both as plain text and as formatted pages. Diagrams were written in Mermaid [16], a text-based diagramming language that is rendered into flowcharts directly from the Markdown, so the diagrams can be edited and reviewed in the same way as the text around them. The documentation was written for two audiences. For administrators and developers, the README covers installation, running DASBAR in Docker, each command, configuration, and setting up the test environment on a ZFS host. For non-technical readers, an overview document explains the problem DASBAR solves and the approach it takes, and an extended technical flow document walks through what happens during each backup, restore, and recovery step by step, using the test stacks as running examples and diagrams in place of code, with a glossary of the terms it uses.

## Conclusions and Recommendations for Future Work
#### Conclusion
DASBAR set out to provide a single backup method for containerized environments that is safe, fast, and simple at the same time, rather than trading one of these criteria off against another. By pausing the processes inside each container in a stack, capturing every dataset in one atomic copy-on-write snapshot, and resuming immediately before handing the frozen data to Restic, DASBAR limits the interruption to services to the time it takes to take a snapshot, independent of the size of the data or the speed of the backup destination. Backup groups extend that same guarantee across stacks that share storage or depend on one another, so related stacks are always captured and restored at the same instant. Dry runs, strict validation, the operation journal, and safety snapshots ensure that DASBAR refuses to produce a backup it cannot restore, and that an interrupted run never leaves a stack paused or partially restored. Packaged as a Docker image and configured through environment variables and Docker labels, DASBAR runs in the same environment it protects and applies one procedure to every stack. The result is a foundational tool that addresses numerous problems with existing tools and is easy to build upon.

#### Licensing
DASBAR is released as open-source software under the GNU General Public License (GPLv3) [17]. This means anyone is free to use DASBAR for any purpose, to study and modify its source code, and to share copies of it, whether modified or not. The GPLv3 is a "copyleft" license, which means anyone who distributes a modified version of DASBAR must release it under the same license and make its source code available, so improvements made by others remain open to everyone rather than being folded into a closed product. For administrators, this means DASBAR can be adopted without licensing fees or vendor lock-in, and its behaviour can be inspected or manipulated directly, which matters for a tool trusted with an organization's data. Like most open-source licenses, the GPLv3 provides the software without warranty. The tools DASBAR builds on are run as separate programs and remain under their own licenses, Restic under the BSD 2-Clause license and the ZFS tools under the Common Development and Distribution License (CDDL).

#### Future Work
DASBAR is intended as a foundation to be built upon. Its core, discovering stacks, calculating backup groups, ordering dependencies, and coordinating pauses, snapshots, and Restic, is deliberately separated from the details of any one storage system or application, so new capabilities can be added without changing how the rest of the tool works. Several directions for future work follow naturally from the current design:

- **Evaluation at scale:** a repeatable test harness that measures pause times, backup durations, and restore success across many runs, under both idle and heavy write load, and on a wider range of hosts and stack layouts.

- **Application-aware hooks:** optional steps that run before and after the snapshot, such as asking a database to flush its data, to provide application-level consistency for services that are not safe under a sudden interruption.

- **Full stack reconstruction:** archiving the exact container images with each backup and using the stored compose file and manifest to recreate a stack that no longer exists, rather than requiring it to be redeployed first.

- **Support for more filesystems:** additional snapshot backends for other snapshot-capable storage such as Btrfs or LVM, and a copy-based fallback for hosts without snapshot support.

- **Support for more backup locations:** the ability to send backups over the network to a different host or to a cloud storage provider, such as Backblaze B2 [18] or Amazon S3 [19].

- **A web dashboard:** a graphical interface for browsing backups, viewing backup groups and dependency trees, and starting restores.

- **Scheduling and notifications:** a built-in scheduler and alerts through email or chat services when a backup fails or a pause takes longer than expected.

- **Multi-host environments:** coordinating backups across stacks that span several Docker hosts, and eventually clustered platforms such as Kubernetes.

## Professional and Educational Reflection
This project was completed as an Industrial Practicum for my graduate degree in Engineering at Miami University. The practicum gave me the opportunity to solve a real problem faced in industry and take it through design, implementation, testing, and documentation.

#### Technical Growth
Some of the concepts and technologies I worked with in this project were new to me. Before starting, I had no experience with copy-on-write filesystems, and learning how ZFS preserves data, how snapshots can be created instantly regardless of data size, and how datasets and storage pools determine what can be captured together was central to the entire design. Designing my first CLI meant thinking carefully about how each command should behave, what it should report, and how it should fail, since a command-line tool is often run by a scheduler with no one watching it. Finally, I had never worked with data at this level, where the tool is directly responsible for whether an organization's data can be recovered. Working at this level required me to understand not just how to copy data, but how databases and other applications behave when their data is captured mid-operation, and what it actually takes for a backup to be restorable.

#### Engineering Lessons
One of the most valuable lessons from this project was the importance of testing assumptions against a real environment as early as possible. Several parts of the original design changed once they met a real host. Configuration moved from a central file to Docker labels and restores were redesigned to work in place rather than into new datasets. Running DASBAR inside a container on a real ZFS server also exposed problems with permissions and snapshot paths that no automated test had caught. Each of these changes made the tool simpler and more reliable. I also learned the value of building the safest pieces first. Implementing the dry run before any command that could change the system allowed me to test the planning logic against real stacks without risk, and reinforced a principle that runs throughout the final design: when a tool cannot guarantee a correct result, it should refuse to act and explain why, rather than guess.

#### Professional Reflection
Working on a tool that is trusted with data changed how I think about software reliability. In most applications, a bug produces an error that someone notices, but a bug in a backup tool may go unnoticed until the moment the backup is needed, when it is too late to fix. Designing for that risk meant planning for failure at every step, from guaranteeing that paused containers are always resumed to keeping a journal that allows recovery even if the tool itself is killed. These are the same principles of operational safety and designing for failure that I saw emphasized during my internship at Amazon, and this project gave me hands-on experience applying them to a system of my own design. Writing documentation for both technical and non-technical readers also showed me how differently the same system must be explained to different audiences, a skill that is just as important in industry as writing the code itself.

#### Looking Forward
This practicum has prepared me for my return to Amazon as a full-time Software Engineer by giving me experience owning a project from end to end, including the design decisions, the trade-offs behind them, and the responsibility for getting them right. The technical knowledge I gained in storage systems, containerization, and backup design will carry forward into future work, as will the habits of validating designs early, building in safeguards against failure, and documenting systems so that others can understand and build upon them.

## References
[1] Docker Inc., "Docker," Docker. [Online]. Available: https://www.docker.com/

[2] Docker Inc., "Docker Compose," Docker Docs. [Online]. Available: https://docs.docker.com/compose/

[3] OpenZFS Project, "OpenZFS," openzfs.org. [Online]. Available: https://openzfs.org/

[4] Restic Authors, "Restic," restic.net. [Online]. Available: https://restic.net/

[5] iXsystems, "TrueNAS," truenas.com. [Online]. Available: https://www.truenas.com/

[6] Btrfs Project, "BTRFS Documentation," Read the Docs. [Online]. Available: https://btrfs.readthedocs.io/

[7] LVM2 Project, "LVM2 Resource Page," Sourceware. [Online]. Available: https://sourceware.org/lvm2/

[8] The Kubernetes Authors, "Kubernetes," kubernetes.io. [Online]. Available: https://kubernetes.io/

[9] Python Software Foundation, "Python," python.org. [Online]. Available: https://www.python.org/

[10] S. Ramírez, "Typer," tiangolo.com. [Online]. Available: https://typer.tiangolo.com/

[11] Pydantic Services Inc., "Pydantic Documentation," Pydantic. [Online]. Available: https://docs.pydantic.dev/

[12] Docker Inc., "Docker SDK for Python," Read the Docs. [Online]. Available: https://docker-py.readthedocs.io/

[13] Redis Ltd., "Redis," redis.io. [Online]. Available: https://redis.io/

[14] Arcane Project, "Arcane," getarcane.app. [Online]. Available: https://getarcane.app/

[15] J. Gruber, "Markdown," Daring Fireball. [Online]. Available: https://daringfireball.net/projects/markdown/

[16] Mermaid Project, "Mermaid," mermaid.js.org. [Online]. Available: https://mermaid.js.org/

[17] Free Software Foundation, "GNU General Public License, Version 3," GNU Project, Jun. 29, 2007. [Online]. Available: https://www.gnu.org/licenses/gpl-3.0.html

[18] Backblaze, "B2 Cloud Storage," Backblaze. [Online]. Available: https://www.backblaze.com/cloud-storage

[19] Amazon Web Services, "Amazon S3," AWS. [Online]. Available: https://aws.amazon.com/s3/

## Acknowledgements
I would like to thank Mike Schuetter at Encore Technologies for serving as my industry advisor throughout this practicum. His team's perspective from industry helped ground this project in the real problems organizations face when protecting their data. I would also like to thank Dr. Mark Scott at Miami University for serving as my graduate advisor and for his guidance and support over the course of this project.

I am grateful to Encore Technologies and to Miami University for making this Industrial Practicum possible, and for the opportunity to apply what I have learned in my graduate studies to a problem with real-world impact.

Finally, I would like to acknowledge the developers and communities behind the open-source projects DASBAR is built upon, including OpenZFS, Restic, Docker, and Python, along with its libraries Typer, Pydantic, and the Docker SDK. This project would not have been possible without their work.

## Appendices
- **README.md:** Installation, running DASBAR in Docker, every command, configuration, and setting up the test environment
- **overview.md:** The problem DASBAR solves and the high-level approach it takes
- **technical-flow.md:** A step-by-step walk-through of backups, restores, and recovery, with diagrams and a glossary
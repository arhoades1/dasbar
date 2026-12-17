# Final Report Outline

## Introduction and Background

- What DASBAR is: Docker Atomic Snapshots, Backups, And Recovery
- Context: self-hosted services deployed as Docker Compose stacks (homelab, small-business, TrueNAS SCALE style hosts)
- What a stack is: several containers (application, database, cache) defined and managed as one application, each writing to its own volumes
- Why backups of these environments matter, and why they are commonly done poorly
- Project goal in one or two sentences: whole-stack, atomic, minimal-downtime backup and in-place restore
- Intended users: administrators of single Docker hosts with ZFS storage
- Brief roadmap of the rest of the report

## Problem Definition

- Existing methods force a trade-off between safety, speed, and completeness
  - Stop, copy, and restart: consistent, but downtime grows with data size and destination speed
  - Copy while running: no downtime, but risk of inconsistent backups
  - Application-specific replication or export: only covers some services
- Mixed, per-container procedures leave gaps that are found only during a restore
- Consistency must hold at three levels
  - Across a service's volumes (database data and write-ahead log)
  - Across containers in a stack (a running app talking to a frozen database)
  - Across stacks (shared storage, network dependencies that cannot be inferred)
- Compose file in git and data in backups can drift apart
- Requirements arising from the problem
  - Short interruption that does not grow with data size
  - Correct pause, resume, and restart order
  - Safe handling of interruptions at any stage
  - Simple deployment within the containerized environment
- Scope and constraints: Linux, Docker Engine, ZFS; crash consistency rather than application-level consistency

## Literature Review / Technical Context

- Backup consistency models: crash consistency vs. application consistency
- Copy-on-write filesystems and snapshots
  - ZFS snapshots: near-instant, atomic across multiple datasets in one command, readable via `.zfs/snapshot`
  - Comparison with Btrfs and LVM snapshots
- Deduplicating backup tools: restic (chosen), with Borg and Kopia as alternatives
- Docker container lifecycle: pause (cgroup freezer) vs. stop; Compose projects, labels, and `depends_on`
- Existing container backup approaches and their limitations
  - Volume-by-volume backup containers and scripts
  - Application dump tools (e.g. `pg_dump`)
  - Kubernetes-oriented tools (e.g. Velero) and why they do not fit single-host Compose
- Dependency ordering: directed graphs, cycle detection, layering of dependencies
- Gap in existing work that DASBAR addresses: whole-stack and cross-stack atomic capture on a single Docker host

## Methodology/Engineering Approach

- Core idea: separate the brief capture (pause, snapshot, resume) from the lengthy transfer (restic backup of the frozen snapshot)
- Pause rather than stop; pause every container in the stack, not only those holding data
- One atomic ZFS snapshot across every dataset in the stack
- Backup groups
  - Shared storage detected automatically
  - Network dependencies declared explicitly with a `dasbar.depends_on` label
  - Transitive membership; group-size safety threshold
- Explicit verification over inference: refuse with a clear reason rather than produce a degraded backup
  - Volume must be at the root of its own dataset
  - Opt-in stacks (`dasbar.enable`); every group member must be enabled
  - Unknown labels, missing dependencies, and cycles are errors
  - Dry-run mode for every command that changes the system
- Dependency ordering: layers at stack level and service level; pause dependents first, resume and restore dependencies first
- Failure handling: guaranteed unpause, on-disk operation journal, `recover` command, restore safety snapshot with rollback
- Minimal local state: no local backup index; recompute from Docker and restic on every run; self-describing manifests
- Reuse of established tools: ZFS, restic, Docker API
- Deployment: container image; environment variables for global settings; labels for per-stack settings
- Development method: bottom-up, phased plan; snapshot backend abstraction for testability; dry run built first; purpose-built test stacks

## Project Implementation and Work Performed

- Technology choices: Python 3.11, Typer, Pydantic, docker-py, `zfs` and `restic` via subprocess, pytest
- Module structure (cli, config, discovery, groups, graph, docker_ctl, snapshot backend, backup, manifest, state, recover, restore)
- Timeline of work from git history (September to November 2026)
  - Design documents and scaffolding; dry-run planning
  - Configuration moved to environment variables and labels
  - Dependency ordering at stack and service level
  - Exact-dataset-root rule
  - `inspect` command
  - Pause control, operation journal, and snapshot operations
  - restic wrapper, `backup` and `recover` commands
  - Manifest sidecar and `list` command
  - In-place restore
- Commands delivered: `backup` (with `--dry-run`), `restore`, `list`, `inspect`, `recover`, `stacks`, `config validate`
- Design changes made during implementation, and why
  - Compose-file parsing replaced by label discovery through the Docker API
  - Restore into fresh datasets replaced by in-place restore with a safety snapshot
  - `verify` command dropped in favour of `restore --dry-run` and `restic check`
- Packaging and host-access problems encountered (ZFS device access, `SYS_ADMIN`, AppArmor, host PID, fixed host name for restic)
- Test environment: four test stacks (`dasbar-test-app`, `-cache`, `-sibling`, `-subdir`), Arcane deployment, local restic repository
- Automated tests: about 119 test cases; approximately 3,100 lines of application code
- Documentation produced: README, architecture, CLI and configuration reference, overview, technical flow

## Results and Analysis

- Functional results against each scenario
  - Multi-volume stack captured in one atomic snapshot
  - Shared-dataset stacks grouped automatically
  - Declared dependency pulls the dependent stack into the group
  - Misconfigured stack refused with a clear reason
- Pause window measurements (pause phase, held time, unpause phase, total window), which the tool already records
  - Idle vs. under write load
  - Single stack vs. full group
  - Comparison against a stop-copy-start baseline
- Backup duration and repository growth across repeated runs (deduplication effect)
- Restore results: successful restore, group restore to the same instant, rollback on a forced failure
- Recovery after a simulated killed process
- Retention and pruning behaviour across repeated runs
- Note: real-host evaluation data still needs to be gathered; the README states backup and restore have not yet been verified on a real ZFS host

## Discussion

- How well the results meet the requirements from the Problem Definition
- Trade-offs accepted
  - Crash consistency rather than application consistency
  - ZFS dependence and dataset-per-volume layout requirement
  - Explicit dependency labels as a small administrative cost
  - Ordered pausing slightly widens the pause window compared with freezing everything at once
  - Elevated host access needed by the container
- Limitations
  - Restore requires the stack to still exist (no container recreation)
  - Images not archived; Compose file not captured with the data
  - Implicit Compose dependencies (`network_mode: service:`, `volumes_from`) not ordered
  - Not yet validated at scale or on varied hosts
- Comparison with the alternatives from the Literature Review

## Professional and Educational Reflection

- Skills developed: systems design, Docker internals, ZFS, Python tooling, testing
- Lessons on design under uncertainty: revisions made during implementation and what prompted them
- Value of writing design documentation before implementation
- Use of AI-assisted development tools and how they were managed
- Working with a non-programmer documentation audience in mind
- Professional considerations: data safety, failure handling, avoiding silent errors
- What would be done differently

## Conclusions and Recommendations for Future/Follow-on work

- Summary of what was achieved against the original goal
- Future work
  - Evaluation harness and full real-host evaluation
  - Application-aware hooks (e.g. PostgreSQL) for application-level consistency
  - Archiving container images and capturing Compose definitions with each backup
  - Restoring stacks that no longer exist
  - Copy-based fallback backend for non-ZFS hosts
  - Web dashboard for browsing and restoring backups
  - Optional looser "ordering-only" group mode
  - Support for implicit Compose dependencies

## References

- OpenZFS documentation
- restic documentation (design and scripting/JSON output)
- Docker Engine and docker-py documentation (container pause/unpause)
- Docker Compose file specification
- Typer and Pydantic documentation
- Literature on crash-consistent vs. application-consistent backups
- Sources for alternative tools discussed (Borg, Kopia, Velero, Btrfs, LVM)
- Choose a citation style and apply it consistently

## Acknowledgements

- Advisor or instructor
- Any reviewers, testers, or peers
- Open-source projects relied upon (ZFS, restic, Docker, Python libraries)

## Appendices

- Command reference (from `docs/cli-and-config.md`)
- Configuration example (`examples/config.toml`, `.env.example`, label example)
- Flow diagrams from `documentation/technical-flow.md`
- Test stack definitions and ZFS dataset layout
- Sample dry-run output and sample manifest
- Raw evaluation data
- Test suite summary
- Link to the source repository

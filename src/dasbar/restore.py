"""Restoring a backup in place: stop the group, overwrite its datasets, start it again.

Order of events:
journal -> stop (dependents first) -> one atomic safety snapshot of every
dataset -> restic restore each dataset over its mountpoint -> start
(dependencies first, each layer waiting until it is ready) -> clear the journal.

The stacks must still exist on this host. Containers are stopped and started,
never created, so whatever deployed a stack (Arcane, Portainer, `docker
compose`) stays in charge of its definition; a stack that is gone has to be
redeployed first. A group backup is always restored as a whole, so every
member returns to the same instant.

If any dataset cannot be restored, every dataset is rolled back to the safety
snapshot and the containers are started again, leaving the stacks as they were.
After a successful restore the safety snapshot is kept, so the restore itself
can be undone with `zfs rollback`; it is named in the output.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from dasbar.backup import BackupInfo, Restic, describe_snapshot
from dasbar.config import Config
from dasbar.discovery import PROJECT_LABEL
from dasbar.docker_ctl import start_in_order, stop_in_order
from dasbar.graph import DependencyLoop, Ordering, build_group_ordering
from dasbar.manifest import Manifest, load_manifest
from dasbar.models import StackDescriptor
from dasbar.plan import order_lines
from dasbar.snapshot import SnapshotBackend
from dasbar.staging import STAGING_ROOT
from dasbar.state import (
    OPERATION_RESTORE,
    PHASE_RESTORED,
    PHASE_RESTORING,
    PHASE_STOPPING,
    Journal,
    JournalStore,
)

MOUNTINFO = Path("/proc/self/mountinfo")
# Containers in these states are stopped before the data changes, and started again afterwards.
ACTIVE_STATUSES = ("running", "restarting")


class RestoreRefused(Exception):
    """The restore was not started, so nothing was stopped or changed."""


class RestoreFailed(Exception):
    """The restore started and could not finish; the message says what state it left."""


@dataclass
class MemberBackup:
    stack: str
    info: BackupInfo
    manifest: Manifest


@dataclass
class DatasetRestore:
    dataset: str
    mountpoint: str
    snapshot_id: str  # the restic snapshot it is restored from
    staged_path: str  # its path inside that snapshot
    stacks: list[str]  # group members with a volume on it


@dataclass
class LiveContainer:
    status: str
    image_id: str


@dataclass
class RestorePlan:
    target: str
    group_id: str
    members: list[MemberBackup]
    stacks: dict[str, StackDescriptor]  # as they are now; `running` marks what is stopped and restarted
    datasets: list[DatasetRestore]
    ordering: Ordering | None
    safety_tag: str
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def member_names(self) -> list[str]:
        return [m.stack for m in self.members]

    @property
    def containers(self) -> list[str]:
        return sorted(c.name for s in self.stacks.values() for c in s.containers if c.running)


@dataclass
class RestoreOutcome:
    run_id: str
    safety_tag: str
    datasets: list[str]
    started: list[str] = field(default_factory=list)
    start_failures: dict[str, str] = field(default_factory=dict)
    not_started: list[str] = field(default_factory=list)  # skipped: a dependency failed

    @property
    def ok(self) -> bool:
        return not self.start_failures and not self.not_started


# ---- choosing the backup ---------------------------------------------------


def parse_time(text: str) -> datetime:
    """ISO 8601 date or date-time; without an offset it is taken as UTC.

    restic reports nanoseconds, which `datetime` cannot hold, so extra digits are dropped.
    """
    text = re.sub(r"(\.\d{6})\d+", r"\1", text.strip())
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def select_backup(
    found: Sequence[BackupInfo],
    stack: str,
    snapshot: str | None = None,
    at: datetime | None = None,
) -> BackupInfo:
    """The backup asked for: by ID prefix, the newest at or before `at`, or the newest."""
    backups = sorted((b for b in found if b.stack == stack), key=lambda b: parse_time(b.time))
    if not backups:
        raise RestoreRefused(f"no backups of {stack} found in the repository")
    if snapshot:
        matches = [b for b in backups if b.snapshot_id.startswith(snapshot)]
        if not matches:
            raise RestoreRefused(f"no backup of {stack} has an ID starting with {snapshot!r}")
        if len(matches) > 1:
            raise RestoreRefused(f"{snapshot!r} matches {len(matches)} backups of {stack}; give more of the ID")
        return matches[0]
    if at is not None:
        earlier = [b for b in backups if parse_time(b.time) <= at]
        if not earlier:
            raise RestoreRefused(
                f"no backup of {stack} at or before {at.isoformat()}; "
                f"the earliest is from {backups[0].time[:19]}"
            )
        return earlier[-1]
    return backups[-1]


def resolve_backups(
    restic: Restic,
    stack: str,
    snapshot: str | None = None,
    at: datetime | None = None,
    root: Path = STAGING_ROOT,
) -> tuple[list[MemberBackup], list[str]]:
    """The chosen backup and, for a group backup, its siblings from the same run.

    Returns (members, problems): a sibling whose backup from that run is gone
    is a problem, since the group could then not be restored consistently.
    """
    found = [describe_snapshot(raw) for raw in restic.snapshots(stack)]
    chosen = select_backup(found, stack, snapshot, at)
    manifest = load_manifest(restic, chosen.snapshot_id, stack, root)

    by_stack = {stack: MemberBackup(stack, chosen, manifest)}
    problems: list[str] = []
    for other in manifest.group_members:
        if other == stack:
            continue
        siblings = [
            b
            for b in map(describe_snapshot, restic.snapshots(other))
            if b.stack == other and b.group_id == manifest.group_id
        ]
        if not siblings:
            problems.append(
                f"{other} was backed up together with {stack} (group {manifest.group_id}), "
                "but its backup from that run is not in the repository, so the group cannot "
                "be restored to one instant"
            )
            continue
        by_stack[other] = MemberBackup(
            other, siblings[0], load_manifest(restic, siblings[0].snapshot_id, other, root)
        )
    members = [by_stack[s] for s in manifest.group_members if s in by_stack]
    return members, problems


# ---- the plan ---------------------------------------------------------------


def live_containers(client) -> dict[str, LiveContainer]:
    return {
        c.name: LiveContainer(c.status, c.attrs.get("Image", ""))
        for c in client.containers.list(all=True, filters={"label": PROJECT_LABEL})
    }


def _unescape(path: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), path)


def mount_points(mountinfo: str) -> list[str]:
    points = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) >= 5:
            points.append(_unescape(fields[4]))
    return points


def _below(path: str, points: Sequence[str]) -> list[str]:
    """Mounts strictly inside `path`, ignoring ZFS's own snapshot automounts."""
    prefix = path.rstrip("/") + "/"
    return sorted(
        {p for p in points if p.startswith(prefix) and "/.zfs/" not in "/" + p[len(prefix):]}
    )


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def build_restore_plan(
    target: str,
    members: list[MemberBackup],
    problems: list[str],
    discovered: Mapping[str, StackDescriptor],
    live: Mapping[str, LiveContainer],
    backend: SnapshotBackend,
    config: Config,
    orphans: Sequence[Journal] = (),
    mountinfo: str = "",
    now: datetime | None = None,
) -> RestorePlan:
    blockers = list(problems)
    warnings: list[str] = []
    group_members = members[0].manifest.group_members if members else [target]
    zfs = backend.is_available()
    if not zfs:
        blockers.append("ZFS is not available, so no safety snapshot can be taken")

    for j in orphans:
        if set(j.stacks) & set(group_members):
            blockers.append(
                f"an earlier operation (run {j.run_id}, {j.operation}, phase {j.phase}) did not "
                f"finish on {', '.join(j.stacks)}; run `dasbar recover` first"
            )

    # The stacks as they are now. Only containers that are up get stopped and started again.
    stacks: dict[str, StackDescriptor] = {}
    for m in members:
        current = discovered.get(m.stack)
        if current is None:
            recorded = [f.path for f in m.manifest.compose_files if f.readable]
            hint = f" (the backup recorded {', '.join(recorded)})" if recorded else ""
            blockers.append(
                f"{m.stack} has no containers on this host; redeploy it{hint}, then rerun the restore"
            )
            continue
        containers = []
        for c in current.containers:
            state = live.get(c.name)
            status = state.status if state else ("running" if c.running else "exited")
            if status == "paused":
                blockers.append(f"{m.stack}: {c.name} is paused; unpause or stop it first")
            containers.append(c.model_copy(update={"running": status in ACTIVE_STATUSES}))
        stacks[m.stack] = current.model_copy(update={"containers": containers})

        backed_up = {r.name: r for r in m.manifest.containers}
        present = {c.name for c in current.containers}
        for name in sorted(set(backed_up) - present):
            warnings.append(f"{m.stack}: {name} was in the backup but does not exist now")
        for name in sorted(present - set(backed_up)):
            warnings.append(f"{m.stack}: {name} exists now but was not in the backup")
        for name in sorted(set(backed_up) & present):
            state = live.get(name)
            if state and state.image_id and state.image_id != backed_up[name].image_id:
                warnings.append(
                    f"{m.stack}: {name} now runs a different image than when the backup was "
                    f"taken ({backed_up[name].image}); its data may need migrating"
                )

    # One restore per dataset, even when several stacks of the group share it:
    # every member's copy comes from the same ZFS snapshot.
    by_dataset: dict[str, DatasetRestore] = {}
    for m in members:
        for v in m.manifest.volumes:
            if not (v.dataset and v.staged_path):
                continue
            existing = by_dataset.get(v.dataset)
            if existing:
                if m.stack not in existing.stacks:
                    existing.stacks.append(m.stack)
                continue
            by_dataset[v.dataset] = DatasetRestore(
                v.dataset, v.source, m.info.snapshot_id, v.staged_path, [m.stack]
            )
    datasets = sorted(by_dataset.values(), key=lambda d: d.dataset)
    if not datasets:
        blockers.append(f"the backup of {target} holds no dataset data to restore")

    points = mount_points(mountinfo)
    for d in datasets:
        if zfs:
            match = backend.find_dataset(d.mountpoint)
            if match is None:
                blockers.append(f"{d.mountpoint} (dataset {d.dataset} in the backup) is not on any ZFS dataset now")
                continue
            if not match.exact:
                blockers.append(
                    f"{d.mountpoint} is now inside dataset {match.name}, not a dataset root, "
                    "so it cannot be given a safety snapshot of its own"
                )
                continue
            if match.name != d.dataset:
                warnings.append(
                    f"{d.mountpoint} was dataset {d.dataset} when backed up and is now "
                    f"{match.name}; restoring into {match.name}"
                )
                d.dataset = match.name
        if d.mountpoint not in points:
            blockers.append(
                f"{d.mountpoint} is not mounted inside the dasbar container, so a restore "
                "would not reach the dataset; bind-mount the pool (see docker-compose.zfs.yml)"
            )
        nested = _below(d.mountpoint, points)
        if nested:
            blockers.append(
                f"{', '.join(nested)} {'is' if len(nested) == 1 else 'are'} mounted inside "
                f"{d.mountpoint}; restoring {d.dataset} would delete {'its' if len(nested) == 1 else 'their'} contents"
            )

    for name, s in discovered.items():
        for v in s.volumes:
            for d in datasets:
                if not _inside(v.source, d.mountpoint):
                    continue
                if name in group_members:
                    break
                blockers.append(
                    f"{name} is not part of this backup but uses {v.source} on {d.dataset}, "
                    "which the restore would overwrite"
                )
            else:
                if name in stacks:
                    warnings.append(f"{name}: {v.source} is not in the backup and is left as it is")

    ordering: Ordering | None = None
    if stacks:
        try:
            ordering = build_group_ordering(list(stacks), stacks)
        except DependencyLoop as exc:
            blockers.append(str(exc))

    when = now or datetime.now(timezone.utc)
    return RestorePlan(
        target=target,
        group_id=members[0].manifest.group_id if members else "",
        members=members,
        stacks=stacks,
        datasets=datasets,
        ordering=ordering,
        safety_tag=f"{config.snapshot.tag_prefix}-pre-restore-{target}-{when:%Y%m%dT%H%M%SZ}",
        blockers=blockers,
        warnings=warnings,
    )


def render_restore_plan(plan: RestorePlan, dry_run: bool, timeout: float) -> str:
    title = f"Restore plan for stack '{plan.target}'"
    lines = [title + (" (dry run: nothing is stopped or changed)" if dry_run else ""), ""]

    lines.append(f"Backup: group {plan.group_id or '-'}, {len(plan.members)} stack(s)")
    for m in plan.members:
        lines.append(f"  - {m.stack}: restic snapshot {m.info.snapshot_id[:8]} taken {m.info.time[:19]}")
    if len(plan.members) > 1:
        lines.append("  (a group backup is restored as a whole, so every stack returns to the same instant)")

    lines += ["", "Datasets to overwrite (files not in the backup are deleted):"]
    if not plan.datasets:
        lines.append("  (none)")
    for d in plan.datasets:
        lines.append(f"  - {d.dataset} at {d.mountpoint} (used by {', '.join(d.stacks)})")

    if plan.ordering:
        lines += ["", "Stop order (dependents first; entries on one line run in parallel):"]
        lines += order_lines(plan.ordering.pause_steps(), plan.stacks) or ["  (nothing is running)"]
        lines += ["", "Start order (dependencies first; each step waits for the one before):"]
        lines += order_lines(plan.ordering.unpause_steps(), plan.stacks) or ["  (nothing to start)"]

    if not plan.blockers:
        refs = " ".join(f"{d.dataset}@{plan.safety_tag}" for d in plan.datasets)
        lines += [
            "",
            "Steps" + (" that a real run would perform:" if dry_run else ":"),
            "  1. write in-flight journal entry",
            f"  2. stop {len(plan.containers)} container(s), in the stop order above",
            f"  3. zfs snapshot {refs}   (safety copy of the current data)",
            "  4. restic restore each dataset from its backup",
            f"  5. start the containers in the start order above, waiting up to {timeout:.0f}s for "
            "each to run (and be healthy, if it has a healthcheck)",
            "  6. clear the journal entry; the safety snapshot is kept so the restore can be undone",
        ]

    if plan.warnings:
        lines += ["", "Warnings:"] + [f"  ! {w}" for w in plan.warnings]
    if plan.blockers:
        lines += ["", "Refusing to restore:" if not dry_run else "A real run would refuse to proceed:"]
        lines += [f"  x {b}" for b in plan.blockers]
    else:
        lines += ["", "No blockers found."]
    return "\n".join(lines)


# ---- the run ----------------------------------------------------------------


def run_restore(
    plan: RestorePlan,
    *,
    client,
    backend: SnapshotBackend,
    restic: Restic,
    store: JournalStore,
    timeout: float = 300,
    start=start_in_order,
    log: Callable[[str], None] = lambda _: None,
) -> RestoreOutcome:
    if plan.blockers:
        raise RestoreRefused("; ".join(plan.blockers))
    assert plan.ordering is not None  # no blockers implies an ordering
    store.ensure_clear(plan.member_names)

    datasets = [d.dataset for d in plan.datasets]
    journal = store.start(
        plan.target, plan.member_names, plan.containers, datasets, operation=OPERATION_RESTORE
    )
    # Recorded before anything changes, so a killed run still names its safety snapshot.
    store.update(journal, snapshot_tag=plan.safety_tag, phase=PHASE_STOPPING)
    outcome = RestoreOutcome(journal.run_id, plan.safety_tag, datasets)

    def start_again(reason: str) -> RestoreFailed:
        """Bring the stacks back up after an abort; the journal goes only if that worked."""
        log("starting the containers again")
        _, failures = start(client, plan.ordering, plan.stacks, timeout=timeout)
        if failures:
            names = ", ".join(sorted(failures))
            return RestoreFailed(
                f"{reason}; {names} could not be started again. Run `dasbar recover` once fixed"
            )
        store.delete(journal)
        return RestoreFailed(reason)

    log(f"stopping {len(plan.containers)} container(s)")
    _, failures = stop_in_order(client, plan.ordering, plan.stacks)
    if failures:
        detail = "; ".join(f"{n}: {e}" for n, e in sorted(failures.items()))
        raise start_again(f"could not stop {detail}; nothing was restored")

    try:
        backend.snapshot(datasets, plan.safety_tag)
    except Exception as exc:  # noqa: BLE001
        _destroy_quietly(backend, datasets, plan.safety_tag)
        raise start_again(f"safety snapshot failed ({exc}); nothing was restored") from exc
    log(f"safety snapshot {plan.safety_tag} taken")
    store.update(journal, phase=PHASE_RESTORING)

    for d in plan.datasets:
        log(f"{d.dataset}: restoring from restic snapshot {d.snapshot_id[:8]}")
        try:
            summary = restic.restore(d.snapshot_id, d.staged_path, d.mountpoint)
        except Exception as exc:  # noqa: BLE001
            log(f"{d.dataset}: FAILED: {exc}; rolling every dataset back")
            try:
                backend.rollback(datasets, plan.safety_tag)
            except Exception as rb:  # noqa: BLE001
                raise RestoreFailed(
                    f"restoring {d.dataset} failed ({exc}), and rolling back to "
                    f"{plan.safety_tag} failed too ({rb}). The stacks are still stopped; "
                    "run `dasbar recover` to roll back and start them"
                ) from exc
            _destroy_quietly(backend, datasets, plan.safety_tag)
            raise start_again(
                f"restoring {d.dataset} failed ({exc}); every dataset was rolled back"
            ) from exc
        restored = summary.get("files_restored", summary.get("total_files"))
        if restored is not None:
            log(f"{d.dataset}: {restored} file(s) restored")
    store.update(journal, phase=PHASE_RESTORED)

    log(f"starting {len(plan.containers)} container(s)")
    ready, failures = start(client, plan.ordering, plan.stacks, timeout=timeout)
    outcome.started = sorted(ready)
    outcome.start_failures = {n: str(e) for n, e in sorted(failures.items())}
    outcome.not_started = [c for c in plan.containers if c not in ready and c not in failures]
    # The data is restored either way; a container that will not start is for the user to look at.
    store.delete(journal)
    return outcome


def _destroy_quietly(backend: SnapshotBackend, datasets: list[str], tag: str) -> None:
    try:
        backend.destroy(datasets, tag)
    except Exception:  # noqa: BLE001 - the original error matters more
        pass

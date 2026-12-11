"""Builds and renders the backup plan; used by `dasbar backup --dry-run`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from dasbar.config import Config, RetentionPolicy
from dasbar.graph import (
    DependencyLoop,
    Ordering,
    build_group_ordering,
    render_tree,
    sequence,
)
from dasbar.groups import compute_group
from dasbar.models import BackupGroup, StackDescriptor, VolumeMount
from dasbar.snapshot import DatasetMatch, SnapshotBackend
from dasbar.state import Journal


@dataclass
class DatasetResolution:
    zfs_checked: bool
    matches: dict[str, DatasetMatch | None]
    share_key: Callable[[str], str]
    warnings: list[str] = field(default_factory=list)


def resolve_datasets(stacks: dict[str, StackDescriptor], backend: SnapshotBackend) -> DatasetResolution:
    """Check ZFS once, then resolve every volume on the host to its dataset.

    Shared by `build_plan` and `dasbar inspect`, which both need to see every
    stack's volumes (not just the target's) to detect dataset sharing.
    """
    warnings: list[str] = []
    zfs_checked = False
    try:
        zfs_checked = backend.is_available()
        if zfs_checked:
            backend.find_dataset("/")
    except Exception as exc:
        zfs_checked = False
        warnings.append(f"ZFS check failed ({exc}); treating ZFS as unavailable")

    matches: dict[str, DatasetMatch | None] = {}
    if zfs_checked:
        for stack in stacks.values():
            for v in stack.volumes:
                matches.setdefault(v.source, backend.find_dataset(v.source))
    else:
        warnings.append(
            "ZFS is not available here: dataset checks skipped, and stacks sharing a dataset "
            "are only detected when they share an identical host path"
        )

    def share_key(source: str) -> str:
        # Any volume on a dataset is keyed by it, root or subdirectory alike: snapshotting
        # the dataset captures both, so their stacks must be paused together. A
        # subdirectory volume is still a blocker; grouping makes that visible at backup
        # time rather than only when a restore finds the other stack in the way.
        match = matches.get(source)
        return f"dataset {match.name}" if match else f"path {source}"

    return DatasetResolution(zfs_checked, matches, share_key, warnings)


def volume_status(match: DatasetMatch | None, zfs_checked: bool) -> str:
    """ok | inside-dataset | no-dataset | unchecked, for a volume's dataset match."""
    if not zfs_checked:
        return "unchecked"
    if match is None:
        return "no-dataset"
    if not match.exact:
        return "inside-dataset"
    return "ok"


@dataclass
class VolumePlan:
    stack: str
    volume: VolumeMount
    match: DatasetMatch | None
    status: str  # ok | inside-dataset | no-dataset | unchecked


@dataclass
class BackupPlan:
    target: str
    group: BackupGroup
    stacks: dict[str, StackDescriptor]
    volumes: list[VolumePlan]
    zfs_checked: bool
    tag: str
    retention: dict[str, RetentionPolicy]
    ordering: Ordering | None
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def running_containers(self) -> list[str]:
        return [
            c.name for m in self.group.members for c in self.stacks[m].containers if c.running
        ]

    @property
    def datasets(self) -> list[str]:
        return sorted({v.match.name for v in self.volumes if v.match and v.status == "ok"})


def build_plan(
    target: str,
    stacks: dict[str, StackDescriptor],
    backend: SnapshotBackend,
    config: Config,
    confirm_group_size: bool = False,
    orphans: list[Journal] | None = None,
) -> BackupPlan:
    resolution = resolve_datasets(stacks, backend)
    zfs_checked, matches, warnings = (
        resolution.zfs_checked,
        resolution.matches,
        list(resolution.warnings),
    )

    group = compute_group(target, stacks, resolution.share_key)

    volumes: list[VolumePlan] = []
    blockers: list[str] = list(group.missing_dependencies)
    for m in group.members:
        blockers += stacks[m].label_problems
        if not stacks[m].enabled:
            blockers.append(
                f'{m} is not enabled (add the label dasbar.enable: "true" to one of its services)'
            )
    for j in orphans or []:
        if set(j.stacks) & set(group.members):
            blockers.append(
                f"an earlier operation (run {j.run_id}, phase {j.phase}) did not finish on "
                f"{', '.join(j.stacks)}; run `dasbar recover` first"
            )
    ordering: Ordering | None = None
    try:
        ordering = build_group_ordering(group.members, stacks)
    except DependencyLoop as exc:
        blockers.append(str(exc))

    for member in group.members:
        for v in stacks[member].volumes:
            match = matches.get(v.source)
            status = volume_status(match, zfs_checked)
            if status == "no-dataset":
                blockers.append(f"{member}: {v.source} is not on any ZFS dataset")
            elif status == "inside-dataset":
                blockers.append(
                    f"{member}: {v.source} is a subdirectory of dataset {match.name} "
                    f"({match.mountpoint}), not a dataset root, so it cannot be snapshotted "
                    "independently"
                )
            volumes.append(VolumePlan(member, v, match, status))

    plan = BackupPlan(
        target=target,
        group=group,
        stacks=stacks,
        volumes=volumes,
        zfs_checked=zfs_checked,
        tag=f"{config.snapshot.tag_prefix}-{target}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}",
        retention={m: config.retention_for(stacks[m].retention_overrides) for m in group.members},
        ordering=ordering,
        blockers=blockers,
        warnings=warnings,
    )
    size_threshold = config.groups.confirm_size_threshold
    if len(plan.running_containers) > size_threshold and not confirm_group_size:
        plan.blockers.append(
            f"group would pause {len(plan.running_containers)} containers (threshold "
            f"{size_threshold}); rerun with --confirm-group-size"
        )
    return plan


def render_plan(plan: BackupPlan) -> str:
    lines = [f"Backup plan for stack '{plan.target}' (dry run: nothing is paused or changed)", ""]

    lines.append(f"Group: {len(plan.group.members)} stack(s), "
                 f"{len(plan.running_containers)} running container(s)")
    for member in plan.group.members:
        s = plan.stacks[member]
        running = sum(c.running for c in s.containers)
        r = plan.retention[member]
        lines.append(
            f"  - {member} ({running}/{len(s.containers)} containers running; "
            f"keep daily={r.keep_daily} weekly={r.keep_weekly} monthly={r.keep_monthly})"
        )
    for link in plan.group.links:
        lines.append(f"      linked: {link}")

    if plan.ordering:
        o = plan.ordering
        lines += ["", "Dependency tree:"] + [f"  {line}" for line in render_tree(o.forest)]
        for member in plan.group.members:
            inner = o.stacks[member]
            if len(inner.layers) > 1:
                lines.append(f"  services of {member}:")
                lines += [f"    {line}" for line in render_tree(inner.forest, root=member)]
        lines += ["", "Pause order (dependents first; entries on one line run in parallel):"]
        lines += order_lines(o.pause_steps(), plan.stacks)

    lines += ["", "Volumes:"]
    if not plan.volumes:
        lines.append("  (none)")
    for vp in plan.volumes:
        where = {
            "ok": f"dataset {vp.match.name}" if vp.match else "",
            "inside-dataset": f"INSIDE dataset {vp.match.name}" if vp.match else "",
            "no-dataset": "NOT on a ZFS dataset",
            "unchecked": "ZFS not checked",
        }[vp.status]
        lines.append(
            f"  - {vp.stack}/{vp.volume.service}: {vp.volume.source} -> "
            f"{vp.volume.destination}  [{where}]"
        )

    if not plan.blockers:
        datasets = " ".join(f"{d}@{plan.tag}" for d in plan.datasets) or "<one ref per dataset>"
        stacks = ", ".join(plan.group.members)
        lines += [
            "",
            "Steps that a real run would perform:",
            "  1. write in-flight journal entry",
            f"  2. pause {len(plan.running_containers)} running container(s), in the pause order above",
            f"  3. zfs snapshot {datasets}   (single atomic call)",
            "  4. unpause in the unpause order above, then update the journal",
            f"  5. restic backup, per stack, from the snapshot: {stacks}",
            "  6. write a manifest per stack"
            + (" (shared group_id)" if len(plan.group.members) > 1 else ""),
            "  7. destroy the shared snapshot, then restic forget --prune per stack",
            "  8. clear the journal entry",
        ]

    if plan.warnings:
        lines += ["", "Warnings:"] + [f"  ! {w}" for w in plan.warnings]
    if plan.blockers:
        lines += ["", "A real run would refuse to proceed:"] + [f"  x {b}" for b in plan.blockers]
    else:
        lines += ["", "No blockers found."]
    return "\n".join(lines)


def order_lines(
    steps: list[list[tuple[str, list[list[str]]]]], stacks: dict[str, StackDescriptor]
) -> list[str]:
    """Numbered steps naming the running containers; stopped ones are never touched."""
    lines: list[str] = []
    for step in steps:
        entries = []
        for stack, service_layers in step:
            container_layers = [
                sorted(
                    c.name
                    for c in stacks[stack].containers
                    if c.running and c.service in layer
                )
                for layer in service_layers
            ]
            container_layers = [layer for layer in container_layers if layer]
            if container_layers:
                entries.append(f"{stack} [{sequence(container_layers)}]")
        if entries:
            lines.append(f"  {len(lines) + 1}. " + " | ".join(entries))
    return lines

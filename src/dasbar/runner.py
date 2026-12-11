"""The real backup run: pause and snapshot a group, then back each member up.

Order of events (docs/architecture.md, "Coordinated backup groups"):
journal -> pause -> one atomic snapshot -> unpause -> restic per member from
the frozen snapshot -> forget per member -> destroy the snapshot -> clear the
journal. Downtime ends at "unpause"; everything after runs against the snapshot.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from dataclasses import dataclass, field

from dasbar.backup import BackupResult, Restic, ResticError, stack_tag
from dasbar.config import Config
from dasbar.manifest import build_manifest, remove_manifest, write_manifest
from dasbar.docker_ctl import PauseTiming, UnpauseError, paused_stack
from dasbar.plan import BackupPlan
from dasbar.snapshot import SnapshotBackend
from dasbar.staging import STAGING_ROOT, Runner, StagingError, run_command, staged_snapshots
from dasbar.state import PHASE_SNAPSHOTTED, JournalStore


class BackupRefused(Exception):
    """The run was not started, so nothing was paused or changed."""


@dataclass
class BackupOutcome:
    group_id: str
    tag: str
    timing: PauseTiming
    results: dict[str, BackupResult] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)  # stack -> why its backup failed
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


def run_backup(
    plan: BackupPlan,
    *,
    client,
    backend: SnapshotBackend,
    restic: Restic,
    store: JournalStore,
    config: Config,
    init_repo: bool = False,
    stage_run: Runner | None = None,
    staging_root: Path = STAGING_ROOT,
    log: Callable[[str], None] = lambda _: None,
) -> BackupOutcome:
    if plan.blockers:
        raise BackupRefused("; ".join(plan.blockers))
    if plan.ordering is None or not plan.datasets:
        raise BackupRefused(f"{plan.target}: no ZFS datasets to snapshot")
    store.ensure_clear(plan.group.members)

    if not restic.repo_exists():
        if not init_repo:
            raise BackupRefused(
                f"no restic repository at {config.repo.location}; "
                "rerun with --init-repo to create it"
            )
        log(f"initialising restic repository at {config.repo.location}")
        restic.init()

    members = plan.group.members
    datasets = plan.datasets
    journal = store.start(plan.target, members, plan.running_containers, datasets)
    # Recorded before anything is paused, so a killed run still names what to destroy.
    store.update(journal, snapshot_tag=plan.tag)
    log(f"pausing {len(plan.running_containers)} container(s) in {len(members)} stack(s)")

    try:
        with paused_stack(client, plan.ordering, plan.stacks, store, journal) as paused:
            backend.snapshot(datasets, plan.tag)
            store.update(journal, phase=PHASE_SNAPSHOTTED)
    except UnpauseError:
        raise  # containers may still be paused: keep the journal for `dasbar recover`
    except Exception:
        _discard_snapshot(backend, datasets, plan.tag)
        store.delete(journal)  # everything was resumed, and no snapshot remains
        raise

    outcome = BackupOutcome(journal.run_id, plan.tag, paused.timing)
    t = paused.timing
    log(
        f"snapshot {plan.tag} taken; containers were paused for {t.window:.2f}s "
        f"(pause {t.pause_phase:.2f}s, snapshot {t.held:.2f}s, unpause {t.unpause_phase:.2f}s)"
    )

    for member in members:
        sources = {
            vp.match.name: backend.resolve_path(vp.match, plan.tag)
            for vp in plan.volumes
            if vp.stack == member and vp.match is not None and vp.status == "ok"
        }
        # A member without datasets still gets a snapshot holding its manifest, so a
        # restore can find every member of the group and bring it back to one instant.
        if sources:
            log(f"{member}: backing up {len(sources)} dataset(s)")
        else:
            log(f"{member}: no datasets; recording its manifest only")
        try:
            manifest = build_manifest(member, plan, client, journal.run_id, staging_root)
            sidecar = write_manifest(manifest, staging_root)
            with staged_snapshots(
                member, sources, root=staging_root, run=stage_run or run_command
            ) as paths:
                outcome.results[member] = restic.backup(
                    [*paths, str(sidecar)],
                    tags=[stack_tag(member), f"group:{journal.run_id}", f"zfs:{plan.tag}"],
                )
        except Exception as exc:  # noqa: BLE001 - one stack's failure must not stop the others
            outcome.failures[member] = str(exc)
            log(f"{member}: FAILED: {exc}")
            continue
        finally:
            remove_manifest(member, staging_root)
        r = outcome.results[member]
        log(f"{member}: restic snapshot {r.snapshot_id} ({r.data_added} bytes added)")

    for member in outcome.results:
        try:
            restic.forget(member, plan.retention[member])
        except (ResticError, ValueError) as exc:
            outcome.warnings.append(f"{member}: retention could not be applied: {exc}")

    # The snapshot has served every member, whether its backup succeeded or not.
    try:
        backend.destroy(datasets, plan.tag)
    except Exception as exc:  # noqa: BLE001
        outcome.warnings.append(
            f"snapshot {plan.tag} was not destroyed ({exc}); `dasbar recover` will remove it"
        )
        return outcome  # journal kept, so recover can finish the job
    store.delete(journal)
    return outcome


def _discard_snapshot(backend: SnapshotBackend, datasets: list[str], tag: str) -> None:
    try:
        backend.destroy(datasets, tag)
    except Exception:  # noqa: BLE001 - the original error matters more
        pass

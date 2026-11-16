"""Clean up after a run that was killed partway.

A backup: resume its paused containers and drop its snapshot. A restore: put
the data back the way the journal's phase says (roll an unfinished restore back
to its safety snapshot), then start the containers it stopped.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from dasbar.snapshot import SnapshotBackend
from dasbar.state import OPERATION_RESTORE, PHASE_RESTORED, PHASE_RESTORING, Journal, JournalStore


@dataclass
class RecoveryReport:
    journal: Journal
    unpaused: list[str] = field(default_factory=list)
    snapshot_destroyed: list[str] = field(default_factory=list)
    started: list[str] = field(default_factory=list)
    rolled_back: list[str] = field(default_factory=list)
    kept_snapshot: str | None = None  # a restore's safety snapshot, kept for undoing it
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def recover_one(
    journal: Journal,
    store: JournalStore,
    client,
    backend: SnapshotBackend,
    log: Callable[[str], None] = lambda _: None,
) -> RecoveryReport:
    """Resume what the journal names, destroy its snapshot, then clear it.

    The entry is cleared only if everything succeeded, so a failure can be retried.
    The journal does not record the pause order, so containers are resumed in
    name order; they were all frozen at once, so none is mid-request.
    """
    if journal.operation == OPERATION_RESTORE:
        return _recover_restore(journal, store, client, backend, log)
    report = RecoveryReport(journal)
    for name in journal.containers:
        try:
            container = client.containers.get(name)
            container.reload()
            if container.status == "paused":
                container.unpause()
                report.unpaused.append(name)
                log(f"resumed {name}")
        except Exception as exc:  # noqa: BLE001 - report and carry on with the rest
            report.errors.append(f"{name}: {exc}")

    if journal.snapshot_tag and journal.datasets:
        try:
            report.snapshot_destroyed = backend.destroy(journal.datasets, journal.snapshot_tag)
            for dataset in report.snapshot_destroyed:
                log(f"destroyed {dataset}@{journal.snapshot_tag}")
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"snapshot {journal.snapshot_tag}: {exc}")

    if report.ok:
        store.delete(journal)
    return report


def _recover_restore(
    journal: Journal,
    store: JournalStore,
    client,
    backend: SnapshotBackend,
    log: Callable[[str], None],
) -> RecoveryReport:
    """Undo a restore that never finished, or finish one whose data is complete.

    Before `restoring` no data changed; during it the datasets may be half
    restored, so they are rolled back first and the containers are only started
    if that worked; after it the data is complete and only the start remains.
    Containers are started in name order, without waiting for readiness.
    """
    report = RecoveryReport(journal)
    tag = journal.snapshot_tag
    if journal.phase == PHASE_RESTORING and tag:
        try:
            backend.rollback(journal.datasets, tag)
            report.rolled_back = list(journal.datasets)
            for dataset in journal.datasets:
                log(f"rolled {dataset} back to {tag}")
        except Exception as exc:  # noqa: BLE001
            report.errors.append(
                f"rollback to {tag}: {exc}; containers left stopped, as their data may be half restored"
            )
            return report

    for name in journal.containers:
        try:
            container = client.containers.get(name)
            container.reload()
            if container.status in ("exited", "created"):
                container.start()
                report.started.append(name)
                log(f"started {name}")
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"{name}: {exc}")

    if tag and journal.phase == PHASE_RESTORED:
        report.kept_snapshot = tag
        log(f"kept safety snapshot {tag}: the restore completed, and this undoes it")
    elif tag and journal.datasets:
        try:
            report.snapshot_destroyed = backend.destroy(journal.datasets, tag)
            for dataset in report.snapshot_destroyed:
                log(f"destroyed {dataset}@{tag}")
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"snapshot {tag}: {exc}")

    if report.ok:
        store.delete(journal)
    return report

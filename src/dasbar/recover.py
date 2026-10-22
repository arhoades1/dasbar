"""Clean up after a run that was killed partway: resume containers, drop the snapshot."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from dasbar.snapshot import SnapshotBackend
from dasbar.state import Journal, JournalStore


@dataclass
class RecoveryReport:
    journal: Journal
    unpaused: list[str] = field(default_factory=list)
    snapshot_destroyed: list[str] = field(default_factory=list)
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

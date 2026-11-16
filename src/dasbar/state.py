"""The in-flight operation journal: dasbar's one piece of durable local state.

`paused_stack()` only protects against an ordinary exception. If the process is
killed outright (OOM, power loss, `kill -9`) nothing unpauses the containers, so
a small JSON file is written before the first pause and removed only on a clean
finish. Whatever is left behind is an orphan: `dasbar recover` resumes what it
names, and until then no new operation may start on the stacks it touches.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Collection
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

DEFAULT_STATE_DIR = Path("/var/lib/dasbar/state")

# Phases, in order. An orphan's phase says how far the run got.
PHASE_STARTED = "started"      # journal written, nothing paused yet
PHASE_PAUSING = "pausing"      # containers may be paused
PHASE_SNAPSHOTTED = "snapshotted"  # the ZFS snapshot exists (containers may still be paused)
PHASE_UNPAUSED = "unpaused"    # every container resumed; the snapshot may still exist

# A restore stops containers instead of pausing them, and its snapshot is a safety
# copy of the data it is about to overwrite, so it moves through its own phases.
OPERATION_BACKUP = "backup"
OPERATION_RESTORE = "restore"
PHASE_STOPPING = "stopping"    # containers may be stopped; no data changed yet
PHASE_RESTORING = "restoring"  # the safety snapshot exists; datasets may be partly restored
PHASE_RESTORED = "restored"    # every dataset restored; containers may still be stopped


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Journal(BaseModel):
    run_id: str
    operation: str = OPERATION_BACKUP
    target: str
    stacks: list[str]
    containers: list[str]  # every container this run may pause (backup) or stop (restore)
    datasets: list[str] = Field(default_factory=list)
    snapshot_tag: str | None = None
    phase: str = PHASE_STARTED
    started_at: str = Field(default_factory=_now)
    updated_at: str = Field(default_factory=_now)


class JournalError(Exception):
    pass


class OrphanedOperation(JournalError):
    """A previous run left a journal behind on a stack this run needs."""

    def __init__(self, orphans: list[Journal]) -> None:
        self.orphans = orphans
        detail = "; ".join(
            f"run {j.run_id} (stacks {', '.join(j.stacks)}, phase {j.phase}, started {j.started_at})"
            for j in orphans
        )
        super().__init__(
            f"an earlier operation did not finish: {detail}. Run `dasbar recover` first"
        )


class JournalStore:
    def __init__(self, directory: Path = DEFAULT_STATE_DIR) -> None:
        self.directory = Path(directory)

    def _path(self, run_id: str) -> Path:
        return self.directory / f"{run_id}.json"

    def start(
        self,
        target: str,
        stacks: Collection[str],
        containers: Collection[str],
        datasets: Collection[str] = (),
        operation: str = OPERATION_BACKUP,
    ) -> Journal:
        journal = Journal(
            run_id=uuid.uuid4().hex[:12],
            operation=operation,
            target=target,
            stacks=sorted(stacks),
            containers=sorted(containers),
            datasets=sorted(datasets),
        )
        self.save(journal)
        return journal

    def save(self, journal: Journal) -> None:
        """Atomic replace, so a crash never leaves a half-written entry."""
        journal.updated_at = _now()
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = self._path(journal.run_id).with_suffix(".tmp")
        with open(tmp, "w") as fh:
            fh.write(journal.model_dump_json(indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path(journal.run_id))

    def update(self, journal: Journal, **changes) -> None:
        for key, value in changes.items():
            setattr(journal, key, value)
        self.save(journal)

    def delete(self, journal: Journal) -> None:
        self._path(journal.run_id).unlink(missing_ok=True)

    def orphans(self) -> list[Journal]:
        """Every journal on disk. An unreadable one is an error, never skipped."""
        if not self.directory.is_dir():
            return []
        found: list[Journal] = []
        for path in sorted(self.directory.glob("*.json")):
            try:
                found.append(Journal.model_validate(json.loads(path.read_text())))
            except (OSError, ValueError, ValidationError) as exc:
                raise JournalError(f"unreadable journal entry {path}: {exc}") from exc
        return found

    def blocking(self, stacks: Collection[str]) -> list[Journal]:
        wanted = set(stacks)
        return [j for j in self.orphans() if wanted & set(j.stacks)]

    def ensure_clear(self, stacks: Collection[str]) -> None:
        blocked = self.blocking(stacks)
        if blocked:
            raise OrphanedOperation(blocked)

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class DatasetMatch:
    name: str
    mountpoint: str
    exact: bool


class SnapshotBackend(ABC):
    @abstractmethod
    def is_available(self) -> bool: ...

    @abstractmethod
    def find_dataset(self, path: str) -> DatasetMatch | None:
        """Return the dataset containing `path` (exact=True if it is the dataset root)."""

    @abstractmethod
    def snapshot(self, datasets: Sequence[str], tag: str) -> None:
        """Snapshot every dataset in one atomic operation, all under `tag`."""

    @abstractmethod
    def destroy(self, datasets: Sequence[str], tag: str) -> list[str]:
        """Destroy `tag` on each dataset that has it; returns the datasets it was removed from."""

    @abstractmethod
    def rollback(self, datasets: Sequence[str], tag: str) -> None:
        """Return each dataset to its `tag` snapshot, discarding every change made since."""

    @abstractmethod
    def resolve_path(self, match: DatasetMatch, tag: str) -> str:
        """Read-only path of the snapshot's contents; needs no mount or clone step."""

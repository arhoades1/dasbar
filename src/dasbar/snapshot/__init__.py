from __future__ import annotations

from abc import ABC, abstractmethod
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

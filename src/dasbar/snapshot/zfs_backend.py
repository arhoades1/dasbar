from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Sequence

from dasbar.snapshot import DatasetMatch, SnapshotBackend

_NO_MOUNTPOINT = {"none", "legacy", "-"}


class ZFSBackend(SnapshotBackend):
    def __init__(self) -> None:
        self._datasets: list[tuple[str, str]] | None = None

    def is_available(self) -> bool:
        return shutil.which("zfs") is not None and os.path.exists("/dev/zfs")

    def _load(self) -> list[tuple[str, str]]:
        if self._datasets is None:
            out = subprocess.run(
                ["zfs", "list", "-H", "-o", "name,mountpoint", "-t", "filesystem"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            rows = (line.split("\t") for line in out.splitlines() if line)
            self._datasets = [(n, mp) for n, mp in rows if mp not in _NO_MOUNTPOINT]
        return self._datasets

    def find_dataset(self, path: str) -> DatasetMatch | None:
        best: tuple[str, str] | None = None
        for name, mountpoint in self._load():
            inside = path == mountpoint or path.startswith(mountpoint.rstrip("/") + "/")
            if inside and (best is None or len(mountpoint) > len(best[1])):
                best = (name, mountpoint)
        if best is None:
            return None
        return DatasetMatch(name=best[0], mountpoint=best[1], exact=path == best[1])

    def snapshot(self, datasets: Sequence[str], tag: str) -> None:
        if not datasets:
            raise ValueError("no datasets to snapshot")
        # One invocation is one ZFS transaction group: every dataset is captured at the same instant.
        subprocess.run(
            ["zfs", "snapshot", *(f"{d}@{tag}" for d in datasets)],
            capture_output=True,
            text=True,
            check=True,
        )

    def destroy(self, datasets: Sequence[str], tag: str) -> list[str]:
        existing = subprocess.run(
            ["zfs", "list", "-H", "-o", "name", "-t", "snapshot"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        removed: list[str] = []
        for dataset in datasets:
            ref = f"{dataset}@{tag}"
            if ref in existing:
                subprocess.run(["zfs", "destroy", ref], capture_output=True, text=True, check=True)
                removed.append(dataset)
        return removed

    def resolve_path(self, match: DatasetMatch, tag: str) -> str:
        return f"{match.mountpoint.rstrip('/')}/.zfs/snapshot/{tag}"

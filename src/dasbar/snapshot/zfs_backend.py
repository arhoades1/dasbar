from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Sequence

from dasbar.snapshot import DatasetMatch, SnapshotBackend

_NO_MOUNTPOINT = {"none", "legacy", "-"}


class ZFSError(Exception):
    pass


def _zfs(args: list[str]) -> str:
    """Run `zfs`; a failure carries zfs's own message, which CalledProcessError drops."""
    result = subprocess.run(["zfs", *args], capture_output=True, text=True)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "no output"
        raise ZFSError(f"zfs {' '.join(args)} failed (exit {result.returncode}): {detail}")
    return result.stdout


class ZFSBackend(SnapshotBackend):
    def __init__(self) -> None:
        self._datasets: list[tuple[str, str]] | None = None

    def is_available(self) -> bool:
        return shutil.which("zfs") is not None and os.path.exists("/dev/zfs")

    def _load(self) -> list[tuple[str, str]]:
        if self._datasets is None:
            out = _zfs(["list", "-H", "-o", "name,mountpoint", "-t", "filesystem"])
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
        _zfs(["snapshot", *(f"{d}@{tag}" for d in datasets)])

    def destroy(self, datasets: Sequence[str], tag: str) -> list[str]:
        existing = _zfs(["list", "-H", "-o", "name", "-t", "snapshot"]).split()
        removed: list[str] = []
        for dataset in datasets:
            ref = f"{dataset}@{tag}"
            if ref in existing:
                _zfs(["destroy", ref])
                removed.append(dataset)
        return removed

    def rollback(self, datasets: Sequence[str], tag: str) -> None:
        # Without -r, zfs refuses when a newer snapshot exists rather than destroying it.
        for dataset in datasets:
            _zfs(["rollback", f"{dataset}@{tag}"])

    def resolve_path(self, match: DatasetMatch, tag: str) -> str:
        return f"{match.mountpoint.rstrip('/')}/.zfs/snapshot/{tag}"

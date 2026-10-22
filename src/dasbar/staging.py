"""Stable paths for snapshots, so restic can find its parent snapshot.

A ZFS snapshot is readable at `<mountpoint>/.zfs/snapshot/<tag>`, but that path
changes every run. restic picks the previous backup to compare against by
matching paths, so with a new path each time it would find none and re-read all
the data on every run. Each snapshot is therefore bind-mounted, read-only, at a
fixed path per stack and dataset, and restic is pointed at that.

Needs CAP_SYS_ADMIN (see docker-compose.zfs.yml).
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

STAGING_ROOT = Path("/run/dasbar")

Runner = Callable[[list[str]], None]


class StagingError(Exception):
    pass


def run_command(cmd: list[str]) -> None:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise StagingError(f"{' '.join(cmd)} failed: {result.stderr.strip() or result.stdout.strip()}")


def staged_name(dataset: str) -> str:
    return dataset.replace("/", "--")


@contextmanager
def staged_snapshots(
    stack: str,
    sources: Mapping[str, str],
    root: Path = STAGING_ROOT,
    run: Runner = run_command,
) -> Iterator[list[str]]:
    """Mount each `{dataset: snapshot path}` read-only under `root/<stack>/`; yield the paths.

    Whatever was mounted is unmounted on the way out, including after a failure
    partway through.
    """
    mounted: list[Path] = []
    try:
        for dataset, source in sorted(sources.items()):
            target = root / stack / staged_name(dataset)
            target.mkdir(parents=True, exist_ok=True)
            run(["mount", "--bind", source, str(target)])
            mounted.append(target)
            run(["mount", "-o", "remount,bind,ro", str(target)])
        yield [str(p) for p in mounted]
    finally:
        errors = []
        for target in reversed(mounted):
            try:
                run(["umount", str(target)])
                target.rmdir()
            except (StagingError, OSError) as exc:
                errors.append(str(exc))
        if errors:
            raise StagingError("could not unmount: " + "; ".join(errors))

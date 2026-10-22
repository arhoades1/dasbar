"""The manifest: a self-describing record stored inside every stack's restic snapshot.

A backup holds only data. To rebuild the stack around it, a restore also needs
to know which containers ran, with what configuration and images, and which
backed-up path belongs to which volume (the paths restic stores are staging
paths, not the volumes' original ones). That is written as a JSON sidecar and
backed up in the same restic snapshot as the data.

Everything comes from the Docker API, as in discovery. The one exception is the
Compose file and `.env` named by Compose's own labels: they are read when this
container can see them, and recorded as unreadable when it cannot. The
container inspect data is stored as Docker reports it, which includes any
environment variables set on the containers, so the repository must be treated
as holding secrets (it is encrypted).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from dasbar import __version__
from dasbar.backup import Restic
from dasbar.plan import BackupPlan
from dasbar.staging import STAGING_ROOT, staged_name

SCHEMA_VERSION = 1
MANIFEST_NAME = "dasbar-manifest.json"
MAX_FILE_BYTES = 1024 * 1024

CONFIG_FILES_LABEL = "com.docker.compose.project.config_files"
WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"


class VolumeRecord(BaseModel):
    container: str
    service: str
    type: str
    source: str  # the original host path
    destination: str  # where the container mounts it
    dataset: str | None
    staged_path: str | None  # where this data sits inside the restic snapshot


class ContainerRecord(BaseModel):
    name: str
    service: str
    image: str  # the reference the container was created from
    image_id: str
    repo_digests: list[str] = Field(default_factory=list)
    was_running: bool
    inspect: dict[str, Any] = Field(default_factory=dict)


class FileRecord(BaseModel):
    path: str
    readable: bool
    sha256: str | None = None
    content: str | None = None


class Manifest(BaseModel):
    schema_version: int = SCHEMA_VERSION
    dasbar_version: str = __version__
    stack: str
    created_at: str
    group_id: str
    group_members: list[str]
    declared_depends_on: list[str] = Field(default_factory=list)
    zfs_snapshot_tag: str
    zfs_snapshots: list[str]  # dataset@tag, for this stack's datasets
    volumes: list[VolumeRecord]
    containers: list[ContainerRecord]
    compose_files: list[FileRecord] = Field(default_factory=list)


def manifest_path(stack: str, root: Path = STAGING_ROOT) -> Path:
    return root / ".manifests" / stack / MANIFEST_NAME


def read_text_file(path: str) -> FileRecord:
    try:
        p = Path(path)
        if p.stat().st_size > MAX_FILE_BYTES:
            return FileRecord(path=path, readable=False)
        data = p.read_bytes()
        return FileRecord(
            path=path,
            readable=True,
            sha256=hashlib.sha256(data).hexdigest(),
            content=data.decode("utf-8", errors="replace"),
        )
    except OSError:
        return FileRecord(path=path, readable=False)


def build_manifest(
    stack: str,
    plan: BackupPlan,
    client,
    group_id: str,
    staging_root: Path = STAGING_ROOT,
    read_file: Callable[[str], FileRecord] = read_text_file,
) -> Manifest:
    descriptor = plan.stacks[stack]
    volumes = [
        VolumeRecord(
            container=vp.volume.container,
            service=vp.volume.service,
            type=vp.volume.type,
            source=vp.volume.source,
            destination=vp.volume.destination,
            dataset=vp.match.name if vp.match and vp.status == "ok" else None,
            staged_path=(
                str(staging_root / stack / staged_name(vp.match.name))
                if vp.match and vp.status == "ok"
                else None
            ),
        )
        for vp in plan.volumes
        if vp.stack == stack
    ]

    containers: list[ContainerRecord] = []
    labels: dict[str, str] = {}
    for info in descriptor.containers:
        attrs = client.containers.get(info.name).attrs
        labels.update(attrs.get("Config", {}).get("Labels") or {})
        image_id = attrs.get("Image", "")
        containers.append(
            ContainerRecord(
                name=info.name,
                service=info.service,
                image=attrs.get("Config", {}).get("Image", ""),
                image_id=image_id,
                repo_digests=_repo_digests(client, image_id),
                was_running=info.running,
                inspect=attrs,
            )
        )

    paths = [p.strip() for p in labels.get(CONFIG_FILES_LABEL, "").split(",") if p.strip()]
    working_dir = labels.get(WORKING_DIR_LABEL, "")
    if working_dir:
        paths.append(str(Path(working_dir) / ".env"))

    datasets = sorted({v.dataset for v in volumes if v.dataset})
    return Manifest(
        stack=stack,
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        group_id=group_id,
        group_members=list(plan.group.members),
        declared_depends_on=list(descriptor.declared_depends_on),
        zfs_snapshot_tag=plan.tag,
        zfs_snapshots=[f"{d}@{plan.tag}" for d in datasets],
        volumes=volumes,
        containers=containers,
        compose_files=[read_file(p) for p in paths],
    )


def _repo_digests(client, image_id: str) -> list[str]:
    """Best effort: an image that is gone locally, or built locally, has none."""
    try:
        return list(client.images.get(image_id).attrs.get("RepoDigests") or [])
    except Exception:  # noqa: BLE001
        return []


def write_manifest(manifest: Manifest, root: Path = STAGING_ROOT) -> Path:
    path = manifest_path(manifest.stack, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(manifest.model_dump_json(indent=2))
    return path


def remove_manifest(stack: str, root: Path = STAGING_ROOT) -> None:
    path = manifest_path(stack, root)
    path.unlink(missing_ok=True)
    try:
        path.parent.rmdir()
    except OSError:
        pass


def parse_manifest(data: bytes | str) -> Manifest:
    raw = json.loads(data)
    version = raw.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(
            f"manifest schema version {version!r} is not supported (this dasbar reads {SCHEMA_VERSION})"
        )
    return Manifest.model_validate(raw)


def load_manifest(restic: Restic, snapshot_id: str, stack: str, root: Path = STAGING_ROOT) -> Manifest:
    """Read the manifest back out of a restic snapshot."""
    return parse_manifest(restic.dump(snapshot_id, str(manifest_path(stack, root))))

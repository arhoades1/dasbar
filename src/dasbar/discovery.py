"""Discovers Compose stacks from running/stopped containers via Docker labels."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from dasbar.models import ContainerInfo, StackDescriptor, VolumeMount

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
CONFIG_FILES_LABEL = "com.docker.compose.project.config_files"

IGNORED_SOURCES = {"/var/run/docker.sock", "/run/docker.sock"}


def discover_all(
    client: Any, compose_paths: dict[str, str] | None = None
) -> dict[str, StackDescriptor]:
    compose_paths = compose_paths or {}
    by_project: dict[str, list[Any]] = {}
    for container in client.containers.list(all=True, filters={"label": PROJECT_LABEL}):
        by_project.setdefault(container.labels[PROJECT_LABEL], []).append(container)
    return {
        name: _describe(name, cs, compose_paths.get(name))
        for name, cs in sorted(by_project.items())
    }


def _describe(name: str, containers: list[Any], compose_path: str | None) -> StackDescriptor:
    infos: list[ContainerInfo] = []
    volumes: list[VolumeMount] = []
    for c in sorted(containers, key=lambda c: c.name):
        service = c.labels.get(SERVICE_LABEL, c.name)
        infos.append(ContainerInfo(name=c.name, service=service, running=c.status == "running"))
        for m in c.attrs.get("Mounts", []):
            source = m.get("Source")
            if m.get("Type") not in ("bind", "volume") or not source or source in IGNORED_SOURCES:
                continue
            volumes.append(
                VolumeMount(
                    container=c.name,
                    service=service,
                    type=m["Type"],
                    source=source,
                    destination=m.get("Destination", ""),
                    name=m.get("Name"),
                )
            )

    if compose_path:
        files = [compose_path]
    else:
        files = [f for f in containers[0].labels.get(CONFIG_FILES_LABEL, "").split(",") if f]
    depends_on, warnings = _declared_depends_on(files)
    return StackDescriptor(
        name=name,
        compose_files=files,
        containers=infos,
        volumes=volumes,
        declared_depends_on=depends_on,
        warnings=warnings,
    )


def _declared_depends_on(files: list[str]) -> tuple[list[str], list[str]]:
    depends_on: list[str] = []
    warnings: list[str] = []
    for f in files:
        path = Path(f)
        if not path.is_file():
            warnings.append(
                f"compose file {f} is not readable from here; "
                "x-dasbar depends_on was not checked for this stack"
            )
            continue
        data = yaml.safe_load(path.read_text())
        ext = data.get("x-dasbar") if isinstance(data, dict) else None
        for dep in (ext or {}).get("depends_on", []):
            if dep not in depends_on:
                depends_on.append(dep)
    return depends_on, warnings

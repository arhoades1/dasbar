"""Discovers Compose stacks and their dasbar settings, using only the Docker API.

Per-stack settings are `dasbar.*` labels on any of the stack's containers,
merged across the stack:

  dasbar.enable: "true"                  opt the stack in to backups
  dasbar.depends_on: "stack-a,stack-b"   stacks that must be backed up jointly
  dasbar.retention.keep_daily: "14"      per-stack retention override
                                         (also keep_weekly, keep_monthly)
"""

from __future__ import annotations

from typing import Any

from dasbar.models import ContainerInfo, ServiceDependency, StackDescriptor, VolumeMount

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
COMPOSE_DEPENDS_ON_LABEL = "com.docker.compose.depends_on"

LABEL_PREFIX = "dasbar."
ENABLE_LABEL = "dasbar.enable"
DEPENDS_ON_LABEL = "dasbar.depends_on"
RETENTION_PREFIX = "dasbar.retention."
RETENTION_KEYS = ("keep_daily", "keep_weekly", "keep_monthly")

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}

IGNORED_SOURCES = {"/var/run/docker.sock", "/run/docker.sock"}


def discover_all(client: Any) -> dict[str, StackDescriptor]:
    by_project: dict[str, list[Any]] = {}
    for container in client.containers.list(all=True, filters={"label": PROJECT_LABEL}):
        by_project.setdefault(container.labels[PROJECT_LABEL], []).append(container)
    return {name: _describe(name, cs) for name, cs in sorted(by_project.items())}


def _describe(name: str, containers: list[Any]) -> StackDescriptor:
    infos: list[ContainerInfo] = []
    volumes: list[VolumeMount] = []
    depends_on: list[str] = []
    enable_votes: list[bool] = []
    retention: dict[str, int] = {}
    service_deps: dict[str, list[ServiceDependency]] = {}
    problems: list[str] = []

    for c in sorted(containers, key=lambda c: c.name):
        service = c.labels.get(SERVICE_LABEL, c.name)
        infos.append(ContainerInfo(name=c.name, service=service, running=c.status == "running"))

        raw_deps = c.labels.get(COMPOSE_DEPENDS_ON_LABEL, "")
        if raw_deps.strip():
            parsed = _parse_service_dependencies(raw_deps)
            if parsed is None:
                problems.append(
                    f"{name}: cannot read {COMPOSE_DEPENDS_ON_LABEL} on {c.name}: {raw_deps!r}"
                )
            else:
                known = service_deps.setdefault(service, [])
                known += [d for d in parsed if d.service not in {k.service for k in known}]

        for key, value in c.labels.items():
            if not key.startswith(LABEL_PREFIX):
                continue
            if key == ENABLE_LABEL:
                flag = value.strip().lower()
                if flag in _TRUE:
                    enable_votes.append(True)
                elif flag in _FALSE:
                    enable_votes.append(False)
                else:
                    problems.append(
                        f"{name}: {key} on {c.name} has invalid value {value!r} "
                        '(use "true" or "false")'
                    )
            elif key == DEPENDS_ON_LABEL:
                for dep in (part.strip() for part in value.split(",")):
                    if dep and dep != name and dep not in depends_on:
                        depends_on.append(dep)
            elif key.startswith(RETENTION_PREFIX) and key[len(RETENTION_PREFIX):] in RETENTION_KEYS:
                setting = key[len(RETENTION_PREFIX):]
                try:
                    number = int(value.strip())
                    if number < 0:
                        raise ValueError
                except ValueError:
                    problems.append(
                        f"{name}: {key} on {c.name} has invalid value {value!r} "
                        "(use a whole number, 0 or more)"
                    )
                    continue
                if retention.setdefault(setting, number) != number:
                    problems.append(
                        f"{name}: {key} is set to conflicting values across its containers"
                    )
            else:
                problems.append(
                    f"{name}: unknown label '{key}' on {c.name} (known: {ENABLE_LABEL}, "
                    f"{DEPENDS_ON_LABEL}, {RETENTION_PREFIX}keep_daily/keep_weekly/keep_monthly)"
                )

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

    if True in enable_votes and False in enable_votes:
        problems.append(f"{name}: {ENABLE_LABEL} is \"true\" on some containers and false on others")

    return StackDescriptor(
        name=name,
        containers=infos,
        volumes=volumes,
        declared_depends_on=depends_on,
        service_depends_on=service_deps,
        enabled=bool(enable_votes) and all(enable_votes),
        retention_overrides=retention,
        label_problems=sorted(set(problems)),
    )


def _parse_service_dependencies(value: str) -> list[ServiceDependency] | None:
    """Compose's label: 'db:service_healthy:false,cache:service_started:false'."""
    result: list[ServiceDependency] = []
    for item in value.split(","):
        parts = item.strip().split(":")
        if not parts[0] or len(parts) > 3:
            return None
        result.append(ServiceDependency(service=parts[0], condition=parts[1] if len(parts) > 1 else "service_started"))
    return result

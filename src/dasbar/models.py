from __future__ import annotations

from pydantic import BaseModel, Field


class ContainerInfo(BaseModel):
    name: str
    service: str
    running: bool


class VolumeMount(BaseModel):
    container: str
    service: str
    type: str
    source: str
    destination: str
    name: str | None = None


class ServiceDependency(BaseModel):
    service: str
    condition: str = "service_started"


class StackDescriptor(BaseModel):
    name: str
    containers: list[ContainerInfo] = Field(default_factory=list)
    volumes: list[VolumeMount] = Field(default_factory=list)
    declared_depends_on: list[str] = Field(default_factory=list)
    service_depends_on: dict[str, list[ServiceDependency]] = Field(default_factory=dict)
    enabled: bool = False
    retention_overrides: dict[str, int] = Field(default_factory=dict)
    label_problems: list[str] = Field(default_factory=list)


class BackupGroup(BaseModel):
    members: list[str]
    links: list[str] = Field(default_factory=list)
    missing_dependencies: list[str] = Field(default_factory=list)

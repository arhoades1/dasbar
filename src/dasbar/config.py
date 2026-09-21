"""Loads and validates /etc/dasbar/config.toml (schema: docs/cli-and-config.md)."""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class ConfigError(Exception):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RepoConfig(_Strict):
    location: str = Field(min_length=1)
    password_file: Path | None = None
    password_command: str | None = None

    @model_validator(mode="after")
    def _one_password_source(self) -> RepoConfig:
        if (self.password_file is None) == (self.password_command is None):
            raise ValueError("set exactly one of password_file or password_command")
        return self

    @property
    def local_path(self) -> Path | None:
        return Path(self.location) if self.location.startswith("/") else None


class SnapshotConfig(_Strict):
    tag_prefix: str = "dasbar"
    restore_dataset_root: str | None = None


class ImagesConfig(_Strict):
    archive_by_default: bool = True
    archive_size_limit_mb: int = Field(2048, ge=0)


class RetentionPolicy(_Strict):
    keep_daily: int = Field(7, ge=0)
    keep_weekly: int = Field(4, ge=0)
    keep_monthly: int = Field(6, ge=0)


class RetentionOverride(_Strict):
    keep_daily: int | None = Field(None, ge=0)
    keep_weekly: int | None = Field(None, ge=0)
    keep_monthly: int | None = Field(None, ge=0)


class GroupsConfig(_Strict):
    confirm_size_threshold: int = Field(5, ge=1)


class StackConfig(_Strict):
    compose_path: Path | None = None
    retention: RetentionOverride = Field(default_factory=RetentionOverride)


class Config(_Strict):
    repo: RepoConfig
    snapshot: SnapshotConfig = Field(default_factory=SnapshotConfig)
    images: ImagesConfig = Field(default_factory=ImagesConfig)
    retention: RetentionPolicy = Field(default_factory=RetentionPolicy)
    groups: GroupsConfig = Field(default_factory=GroupsConfig)
    stacks: dict[str, StackConfig] = Field(default_factory=dict)

    def retention_for(self, stack: str) -> RetentionPolicy:
        override = self.stacks[stack].retention.model_dump(exclude_none=True)
        return self.retention.model_copy(update=override)

    def compose_paths(self) -> dict[str, str]:
        return {n: str(s.compose_path) for n, s in self.stacks.items() if s.compose_path}


def load_config(path: Path) -> Config:
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from None
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        problems = "\n".join(
            f"  {'.'.join(str(p) for p in e['loc']) or '(config)'}: {e['msg']}"
            for e in exc.errors()
        )
        raise ConfigError(f"invalid config {path}:\n{problems}") from None


def check_config(config: Config, path: Path) -> list[str]:
    """Environment checks beyond schema validation; returns warnings."""
    warnings: list[str] = []
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        warnings.append(f"{path} is accessible by group/others (mode {mode:04o}); expected 0600")
    pw = config.repo.password_file
    if pw is not None and not pw.is_file():
        warnings.append(f"password_file {pw} does not exist")
    local = config.repo.local_path
    if local is not None and not local.is_dir():
        warnings.append(f"local repo directory {local} does not exist")
    if not config.stacks:
        warnings.append("no stacks are enabled: add a [stacks.<name>] table to back one up")
    return warnings

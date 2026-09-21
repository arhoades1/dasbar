"""Global dasbar settings: environment variables over an optional config.toml.

Per-stack settings (opt-in, retention overrides, dependencies) are not here:
they are `dasbar.*` labels on the stack's containers (see discovery.py).
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

DEFAULT_CONFIG_PATH = Path("/etc/dasbar/config.toml")

# config key -> environment variable. restic's own names are used for the repo,
# so an existing restic setup works unchanged. RESTIC_PASSWORD (an inline
# secret) is deliberately not supported.
ENV_VARS: dict[str, str] = {
    "repo.location": "RESTIC_REPOSITORY",
    "repo.password_file": "RESTIC_PASSWORD_FILE",
    "repo.password_command": "RESTIC_PASSWORD_COMMAND",
    "snapshot.tag_prefix": "DASBAR_SNAPSHOT_TAG_PREFIX",
    "snapshot.restore_dataset_root": "DASBAR_RESTORE_DATASET_ROOT",
    "images.archive_by_default": "DASBAR_IMAGES_ARCHIVE_BY_DEFAULT",
    "images.archive_size_limit_mb": "DASBAR_IMAGES_ARCHIVE_SIZE_LIMIT_MB",
    "retention.keep_daily": "DASBAR_RETENTION_KEEP_DAILY",
    "retention.keep_weekly": "DASBAR_RETENTION_KEEP_WEEKLY",
    "retention.keep_monthly": "DASBAR_RETENTION_KEEP_MONTHLY",
    "groups.confirm_size_threshold": "DASBAR_GROUPS_CONFIRM_SIZE_THRESHOLD",
}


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
            raise ValueError(
                "set exactly one of password_file (RESTIC_PASSWORD_FILE) "
                "or password_command (RESTIC_PASSWORD_COMMAND)"
            )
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


class GroupsConfig(_Strict):
    confirm_size_threshold: int = Field(5, ge=1)


class Config(_Strict):
    repo: RepoConfig
    snapshot: SnapshotConfig = Field(default_factory=SnapshotConfig)
    images: ImagesConfig = Field(default_factory=ImagesConfig)
    retention: RetentionPolicy = Field(default_factory=RetentionPolicy)
    groups: GroupsConfig = Field(default_factory=GroupsConfig)

    def retention_for(self, overrides: Mapping[str, int]) -> RetentionPolicy:
        return self.retention.model_copy(update=dict(overrides))


def _overlay_env(raw: dict[str, Any], env: Mapping[str, str]) -> None:
    for key, var in ENV_VARS.items():
        value = env.get(var, "")
        if value == "":
            continue
        section, name = key.split(".")
        raw.setdefault(section, {})[name] = value
    # An env-supplied password source replaces the file's, instead of clashing.
    repo = raw.get("repo", {})
    from_file, from_command = env.get("RESTIC_PASSWORD_FILE"), env.get("RESTIC_PASSWORD_COMMAND")
    if from_file and not from_command:
        repo.pop("password_command", None)
    elif from_command and not from_file:
        repo.pop("password_file", None)


def load_config(
    path: Path, *, must_exist: bool = True, env: Mapping[str, str] | None = None
) -> Config:
    """Read `path` (optional unless `must_exist`), then let environment variables override."""
    raw: dict[str, Any] = {}
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        if must_exist:
            raise ConfigError(f"config file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from None

    _overlay_env(raw, os.environ if env is None else env)
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        problems = []
        for e in exc.errors():
            key = ".".join(str(p) for p in e["loc"]) or "(config)"
            hint = f" (env: {ENV_VARS[key]})" if key in ENV_VARS else ""
            if key == "repo":
                hint = " (set RESTIC_REPOSITORY and one of RESTIC_PASSWORD_FILE / RESTIC_PASSWORD_COMMAND)"
            problems.append(f"  {key}: {e['msg']}{hint}")
        raise ConfigError("invalid configuration:\n" + "\n".join(problems)) from None


def check_config(config: Config, path: Path) -> list[str]:
    """Environment checks beyond schema validation; returns warnings."""
    warnings: list[str] = []
    if path.exists():
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            warnings.append(f"{path} is accessible by group/others (mode {mode:04o}); expected 0600")
    pw = config.repo.password_file
    if pw is not None and not pw.is_file():
        warnings.append(f"password_file {pw} does not exist")
    local = config.repo.local_path
    if local is not None and not local.is_dir():
        warnings.append(f"local repo directory {local} does not exist")
    return warnings

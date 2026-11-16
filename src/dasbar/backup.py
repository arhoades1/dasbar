"""Thin wrapper around the restic CLI: backup, list, forget and restore.

restic does the deduplication, encryption and transfer; this module only builds
its command lines, keeps the repository password out of argv, and parses the
`--json` output it needs (the snapshot ID of a backup, the snapshot listing).
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from dasbar.config import RepoConfig, RetentionPolicy

# restic exit codes (https://restic.readthedocs.io/en/stable/075_scripting.html)
EXIT_INCOMPLETE = 3      # a snapshot was created, but some source files could not be read
EXIT_NO_REPOSITORY = 10  # the repository does not exist


class ResticError(Exception):
    def __init__(self, message: str, returncode: int | None = None, snapshot_id: str | None = None):
        super().__init__(message)
        self.returncode = returncode
        self.snapshot_id = snapshot_id  # set when restic still wrote a (partial) snapshot


@dataclass
class BackupResult:
    snapshot_id: str
    files_new: int = 0
    files_changed: int = 0
    files_unmodified: int = 0
    data_added: int = 0
    total_bytes_processed: int = 0
    duration: float = 0.0


@dataclass
class _Output:
    returncode: int
    messages: list[dict[str, Any]] = field(default_factory=list)
    stderr: str = ""


# restic records the machine's hostname and only compares a backup against an earlier
# one from the same host. In a container the hostname changes whenever the container is
# recreated, so a fixed name is passed instead.
BACKUP_HOST = "dasbar"


def stack_tag(stack: str) -> str:
    return f"stack:{stack}"


@dataclass
class BackupInfo:
    """One restic snapshot as `dasbar list` shows it, read from its tags."""

    snapshot_id: str
    time: str
    stack: str | None
    group_id: str | None
    zfs_tag: str | None
    paths: list[str]


def describe_snapshot(raw: Mapping[str, Any]) -> BackupInfo:
    tags = raw.get("tags") or []

    def tagged(prefix: str) -> str | None:
        return next((t[len(prefix):] for t in tags if t.startswith(prefix)), None)

    return BackupInfo(
        snapshot_id=raw.get("id", ""),
        time=raw.get("time", ""),
        stack=tagged("stack:"),
        group_id=tagged("group:"),
        zfs_tag=tagged("zfs:"),
        paths=list(raw.get("paths") or []),
    )


class Restic:
    def __init__(
        self,
        repo: RepoConfig,
        binary: str = "restic",
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.repo = repo
        self.binary = binary
        self._base_env = dict(os.environ if environ is None else environ)

    def _env(self) -> dict[str, str]:
        env = {
            k: v
            for k, v in self._base_env.items()
            if k not in ("RESTIC_PASSWORD", "RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND")
        }
        env["RESTIC_REPOSITORY"] = self.repo.location
        if self.repo.password_file is not None:
            env["RESTIC_PASSWORD_FILE"] = str(self.repo.password_file)
        if self.repo.password_command is not None:
            env["RESTIC_PASSWORD_COMMAND"] = self.repo.password_command
        env["RESTIC_PROGRESS_FPS"] = "0.2"  # keep --json status chatter small
        return env

    def _run(self, args: Sequence[str]) -> _Output:
        """Run restic, reading its output as it arrives; non-JSON lines are ignored."""
        try:
            proc = subprocess.Popen(
                [self.binary, *args],
                env=self._env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except FileNotFoundError as exc:
            raise ResticError(f"restic binary not found: {self.binary}") from exc
        out = _Output(returncode=0)
        assert proc.stdout is not None and proc.stderr is not None
        stderr: list[str] = []
        # drained concurrently, so a chatty stderr can never block restic on a full pipe
        drain = threading.Thread(target=lambda: stderr.append(proc.stderr.read()), daemon=True)
        drain.start()
        for line in proc.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            # status lines are progress noise; keep everything else
            if isinstance(message, dict) and message.get("message_type") != "status":
                out.messages.append(message)
            elif isinstance(message, list):
                out.messages.append({"message_type": "list", "items": message})
        out.returncode = proc.wait()
        drain.join()
        out.stderr = "".join(stderr).strip()
        return out

    def _fail(self, what: str, out: _Output, snapshot_id: str | None = None) -> ResticError:
        errors = [
            m.get("error", {}).get("message", "") for m in out.messages if m.get("message_type") == "error"
        ]
        detail = "; ".join(e for e in errors if e) or out.stderr or "no output"
        return ResticError(
            f"restic {what} failed (exit {out.returncode}): {detail}", out.returncode, snapshot_id
        )

    def dump(self, snapshot_id: str, path: str) -> bytes:
        """Raw contents of one file in a snapshot (not JSON, so it bypasses `_run`)."""
        try:
            result = subprocess.run(
                [self.binary, "dump", snapshot_id, path],
                env=self._env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
            )
        except FileNotFoundError as exc:
            raise ResticError(f"restic binary not found: {self.binary}") from exc
        if result.returncode != 0:
            detail = result.stderr.decode(errors="replace").strip() or "no output"
            raise ResticError(f"restic dump failed (exit {result.returncode}): {detail}", result.returncode)
        return result.stdout

    def repo_exists(self) -> bool:
        out = self._run(["cat", "config", "--json"])
        if out.returncode == 0:
            return True
        if out.returncode == EXIT_NO_REPOSITORY:
            return False
        raise self._fail("cat config", out)

    def init(self) -> None:
        out = self._run(["init", "--json"])
        if out.returncode != 0:
            raise self._fail("init", out)

    def backup(self, paths: Sequence[str], tags: Sequence[str] = ()) -> BackupResult:
        """One restic snapshot of `paths`. An incomplete snapshot raises, carrying its ID."""
        if not paths:
            raise ValueError("nothing to back up")
        args = ["backup", "--json", "--host", BACKUP_HOST]
        for tag in tags:
            args += ["--tag", tag]
        out = self._run([*args, *paths])

        summary = next((m for m in out.messages if m.get("message_type") == "summary"), None)
        snapshot_id = summary.get("snapshot_id") if summary else None
        if out.returncode != 0:
            raise self._fail("backup", out, snapshot_id)
        if summary is None or not snapshot_id:
            raise ResticError("restic backup finished without reporting a snapshot ID", out.returncode)
        return BackupResult(
            snapshot_id=snapshot_id,
            files_new=summary.get("files_new", 0),
            files_changed=summary.get("files_changed", 0),
            files_unmodified=summary.get("files_unmodified", 0),
            data_added=summary.get("data_added", 0),
            total_bytes_processed=summary.get("total_bytes_processed", 0),
            duration=summary.get("total_duration", 0.0),
        )

    def snapshots(self, stack: str | None = None) -> list[dict[str, Any]]:
        args = ["snapshots", "--json"]
        if stack is not None:
            args += ["--tag", stack_tag(stack)]
        out = self._run(args)
        if out.returncode != 0:
            raise self._fail("snapshots", out)
        listing = next((m for m in out.messages if m.get("message_type") == "list"), None)
        return listing["items"] if listing else []

    def restore(self, snapshot_id: str, path: str, target: str) -> dict[str, Any]:
        """Make `target` hold exactly the contents of `path` in the snapshot.

        Files under `target` that are not in the backup are deleted. Returns
        restic's summary (empty if it printed none).
        """
        out = self._run(
            ["restore", f"{snapshot_id}:{path}", "--target", target, "--delete", "--json"]
        )
        if out.returncode != 0:
            raise self._fail("restore", out)
        return next((m for m in out.messages if m.get("message_type") == "summary"), {})

    def forget(self, stack: str, policy: RetentionPolicy) -> None:
        """Apply `policy` to one stack's snapshots and prune what is no longer referenced.

        Grouping is by host only: the default also groups by path, and a
        backup's paths contain its ZFS snapshot name, so every run would be
        its own group and nothing would ever be forgotten.
        """
        if not (policy.keep_daily or policy.keep_weekly or policy.keep_monthly):
            raise ValueError("retention keeps nothing; refusing to forget every snapshot")
        out = self._run(
            [
                "forget", "--prune", "--json",
                "--tag", stack_tag(stack),
                "--host", BACKUP_HOST,
                "--group-by", "host",
                "--keep-daily", str(policy.keep_daily),
                "--keep-weekly", str(policy.keep_weekly),
                "--keep-monthly", str(policy.keep_monthly),
            ]
        )
        if out.returncode != 0:
            raise self._fail("forget", out)

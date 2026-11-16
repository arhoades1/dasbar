"""Typer entrypoint for dasbar.

Command surface mirrors the reference table in docs/cli-and-config.md. A
subcommand whose implementation phase (see docs/architecture.md,
"Implementation order") has not landed yet exits with "not implemented".
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path

import docker
import typer

from dasbar import __version__
from dasbar.backup import Restic, ResticError, describe_snapshot
from dasbar.config import (
    DEFAULT_CONFIG_PATH,
    Config,
    ConfigError,
    check_config,
    load_config,
)
from dasbar.discovery import discover_all
from dasbar.docker_ctl import UnpauseError
from dasbar.groups import compute_group
from dasbar.models import BackupGroup, StackDescriptor
from dasbar.plan import DatasetResolution, build_plan, render_plan, resolve_datasets, volume_status
from dasbar.recover import recover_one
from dasbar.restore import (
    MOUNTINFO,
    RestoreFailed,
    RestoreRefused,
    build_restore_plan,
    live_containers,
    parse_time,
    render_restore_plan,
    resolve_backups,
    run_restore,
)
from dasbar.runner import BackupRefused, run_backup
from dasbar.snapshot.zfs_backend import ZFSBackend
from dasbar.state import JournalError, JournalStore

app = typer.Typer(
    name="dasbar",
    help="Whole-stack Docker backup/recovery tool (ZFS snapshot + restic).",
    no_args_is_help=True,
)

config_app = typer.Typer(help="Configuration-related commands.")
app.add_typer(config_app, name="config")


def _not_implemented(command: str, phase: str) -> None:
    typer.secho(
        f"'{command}' is not implemented yet (see docs/architecture.md, {phase}).",
        fg=typer.colors.YELLOW,
    )
    raise typer.Exit(code=1)


def _load(ctx: typer.Context) -> Config:
    try:
        return load_config(ctx.obj["config_path"], must_exist=ctx.obj["config_explicit"])
    except ConfigError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"dasbar {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    config: Path = typer.Option(
        None,
        "--config",
        envvar="DASBAR_CONFIG",
        help=f"Optional config.toml (default {DEFAULT_CONFIG_PATH}); environment variables override it.",
    ),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="Enable verbose logging."),
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the dasbar version and exit.",
    ),
) -> None:
    """Global options shared by every subcommand."""
    ctx.obj = {
        "config_path": config or DEFAULT_CONFIG_PATH,
        "config_explicit": config is not None,
        "verbose": verbose,
    }


@app.command()
def backup(
    ctx: typer.Context,
    stack: str = typer.Argument(..., help="Name of the Compose stack to back up."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    confirm_group_size: bool = typer.Option(False, "--confirm-group-size"),
    init_repo: bool = typer.Option(
        False, "--init-repo", help="Create the restic repository if it does not exist yet."
    ),
) -> None:
    """Pause, snapshot, and back up a stack (and its coordinated group)."""
    config = _load(ctx)
    if dry_run:
        _dry_run_backup(config, stack, confirm_group_size)
        return
    _real_backup(config, stack, confirm_group_size, init_repo)


def _connect():
    try:
        client = docker.from_env()
        client.ping()
        return client
    except docker.errors.DockerException as exc:
        typer.secho(f"Cannot talk to Docker: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def _discover_or_exit(stack: str, client=None) -> dict[str, StackDescriptor]:
    try:
        stacks = discover_all(client or docker.from_env())
    except docker.errors.DockerException as exc:
        typer.secho(f"Cannot talk to Docker: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    if stack not in stacks:
        known = ", ".join(stacks) or "none"
        typer.secho(
            f"No Compose stack named '{stack}' found. Discovered stacks: {known}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)
    return stacks


def _dry_run_backup(config: Config, stack: str, confirm_group_size: bool) -> None:
    stacks = _discover_or_exit(stack)
    try:
        orphans = JournalStore().orphans()
    except JournalError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    plan = build_plan(stack, stacks, ZFSBackend(), config, confirm_group_size, orphans)
    typer.echo(render_plan(plan))
    if plan.blockers:
        raise typer.Exit(code=1)


def _real_backup(config: Config, stack: str, confirm_group_size: bool, init_repo: bool) -> None:
    client = _connect()
    stacks = _discover_or_exit(stack, client)
    backend = ZFSBackend()
    store = JournalStore()
    try:
        plan = build_plan(
            stack, stacks, backend, config, confirm_group_size, store.orphans()
        )
        if plan.blockers:
            typer.secho("Refusing to back up:", fg=typer.colors.RED, err=True)
            for blocker in plan.blockers:
                typer.secho(f"  x {blocker}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1)
        outcome = run_backup(
            plan,
            client=client,
            backend=backend,
            restic=Restic(config.repo),
            store=store,
            config=config,
            init_repo=init_repo,
            log=typer.echo,
        )
    except BackupRefused as exc:
        typer.secho(f"Refusing to back up: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    except (JournalError, ResticError, UnpauseError) as exc:
        typer.secho(f"Backup failed: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    except Exception as exc:  # noqa: BLE001 - snapshot/pause failures, already cleaned up
        typer.secho(f"Backup failed: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    for warning in outcome.warnings:
        typer.secho(f"  ! {warning}", fg=typer.colors.YELLOW, err=True)
    if not outcome.ok:
        typer.secho(
            f"{len(outcome.failures)} stack(s) failed: {', '.join(outcome.failures)}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)
    typer.echo(f"Done. Group {outcome.group_id}: {', '.join(outcome.results)}")


@app.command()
def recover(
    dry_run: bool = typer.Option(False, "--dry-run", help="Only list what was left behind."),
) -> None:
    """Clean up after an interrupted backup: resume paused containers, drop its snapshot."""
    store = JournalStore()
    try:
        journals = store.orphans()
    except JournalError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    if not journals:
        typer.echo("Nothing to recover.")
        return
    for j in journals:
        typer.echo(
            f"run {j.run_id} ({j.operation}): stacks {', '.join(j.stacks)}, phase {j.phase}, "
            f"started {j.started_at}, "
            f"{len(j.containers)} container(s), snapshot {j.snapshot_tag or 'none'}"
        )
    if dry_run:
        return
    client, backend, failed = _connect(), ZFSBackend(), False
    for j in journals:
        report = recover_one(j, store, client, backend, log=typer.echo)
        if report.ok:
            typer.echo(f"run {j.run_id}: recovered")
            if report.kept_snapshot:
                typer.echo(
                    f"  the restore had completed; its safety snapshot {report.kept_snapshot} "
                    "was kept and can be destroyed once you are happy with the result"
                )
        else:
            failed = True
            for error in report.errors:
                typer.secho(f"run {j.run_id}: {error}", fg=typer.colors.RED, err=True)
    if failed:
        raise typer.Exit(code=1)


@app.command()
def stacks() -> None:
    """List the Compose stacks on this host and whether each is enabled for backup."""
    try:
        found = discover_all(docker.from_env())
    except docker.errors.DockerException as exc:
        typer.secho(f"Cannot talk to Docker: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    if not found:
        typer.echo("No Compose stacks found.")
        return
    width = max(len(n) for n in found)
    for name, s in found.items():
        running = sum(c.running for c in s.containers)
        state = "enabled " if s.enabled else "disabled"
        extra = f"  depends_on: {', '.join(s.declared_depends_on)}" if s.declared_depends_on else ""
        typer.echo(f"{name:<{width}}  {state}  {running}/{len(s.containers)} running{extra}")
        for problem in s.label_problems:
            typer.secho(f"{'':<{width}}  ! {problem}", fg=typer.colors.YELLOW)


@app.command()
def restore(
    ctx: typer.Context,
    stack: str = typer.Argument(..., help="Name of the Compose stack to restore."),
    snapshot: str = typer.Option(None, "--snapshot", help="Restic snapshot ID (or a unique prefix)."),
    latest: bool = typer.Option(True, "--latest", help="Restore the newest backup (the default)."),
    at: str = typer.Option(
        None, "--at", help="Restore the newest backup at or before this time (ISO 8601; UTC if no offset)."
    ),
    dry_run: bool = typer.Option(False, "--dry-run"),
    yes: bool = typer.Option(False, "--yes", help="Do not ask for confirmation."),
    timeout: int = typer.Option(
        300, "--timeout", help="Seconds to wait for each container to run (and be healthy)."
    ),
) -> None:
    """Restore a stack (and its group, if applicable) from a backup, in place."""
    config = _load(ctx)
    if snapshot and at:
        typer.secho("--snapshot and --at cannot be combined", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    try:
        at_time = parse_time(at) if at else None
    except ValueError:
        typer.secho(f"--at: not an ISO 8601 date or time: {at!r}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    restic = Restic(config.repo)
    try:
        members, problems = resolve_backups(restic, stack, snapshot, at_time)
    except (RestoreRefused, ResticError, ValueError) as exc:
        typer.secho(f"Cannot restore: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    client = _connect()
    backend, store = ZFSBackend(), JournalStore()
    try:
        discovered = discover_all(client)
        live = live_containers(client)
        orphans = store.orphans()
        mountinfo = MOUNTINFO.read_text()
    except (docker.errors.DockerException, JournalError, OSError) as exc:
        typer.secho(f"Cannot restore: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    plan = build_restore_plan(
        stack, members, problems, discovered, live, backend, config, orphans, mountinfo
    )
    typer.echo(render_restore_plan(plan, dry_run, timeout))
    if plan.blockers:
        raise typer.Exit(code=1)
    if dry_run:
        return
    if not yes:
        if not sys.stdin.isatty():
            typer.secho("Not a terminal: rerun with --yes to confirm.", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1)
        if not typer.confirm(
            f"\nOverwrite {len(plan.datasets)} dataset(s) of {', '.join(plan.member_names)}?"
        ):
            raise typer.Exit(code=1)

    try:
        outcome = run_restore(
            plan, client=client, backend=backend, restic=restic, store=store,
            timeout=timeout, log=typer.echo,
        )
    except (RestoreRefused, RestoreFailed, JournalError) as exc:
        typer.secho(f"Restore failed: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    refs = [f"{d}@{outcome.safety_tag}" for d in outcome.datasets]
    typer.echo(f"Restored {', '.join(plan.member_names)}.")
    typer.echo("To undo the restore, stop the stacks, then run:")
    typer.echo("\n".join(f"  zfs rollback {ref}" for ref in refs))
    typer.echo("The safety snapshot holds the data that was replaced; once it is not needed:")
    typer.echo("\n".join(f"  zfs destroy {ref}" for ref in refs))
    for name, error in outcome.start_failures.items():
        typer.secho(f"  x {name} did not start: {error}", fg=typer.colors.RED, err=True)
    for name in outcome.not_started:
        typer.secho(f"  x {name} was not started: a dependency failed", fg=typer.colors.RED, err=True)
    if not outcome.ok:
        raise typer.Exit(code=1)


@app.command(name="list")
def list_backups(
    ctx: typer.Context,
    stack: str = typer.Argument(None, help="Optional stack name filter."),
    json_output: bool = typer.Option(False, "--json"),
    group: str = typer.Option(None, "--group", help="Filter by group ID."),
) -> None:
    """List backups, queried live from restic."""
    config = _load(ctx)
    try:
        found = [describe_snapshot(raw) for raw in Restic(config.repo).snapshots(stack)]
    except ResticError as exc:
        typer.secho(f"Cannot list backups: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    # Only backups made by dasbar carry a stack tag; anything else in the repo is not listed.
    found = [b for b in found if b.stack and (group is None or b.group_id == group)]
    found.sort(key=lambda b: b.time)

    if json_output:
        typer.echo(json.dumps([asdict(b) for b in found], indent=2))
        return
    if not found:
        typer.echo("No backups found.")
        return
    width = max(len(b.stack) for b in found)
    for b in found:
        when = b.time[:19].replace("T", " ")
        typer.echo(
            f"{b.snapshot_id[:8]}  {when}  {b.stack:<{width}}  group {b.group_id or '-'}  "
            f"{len(b.paths)} path(s)  zfs {b.zfs_tag or '-'}"
        )


@app.command()
def verify(
    stack: str = typer.Argument(..., help="Name of the stack to verify."),
    snapshot: str = typer.Option(None, "--snapshot"),
    deep: bool = typer.Option(False, "--deep", help="Also do a scratch restore-and-boot."),
) -> None:
    """Check repo integrity and manifest validity for a stack's backups."""
    _not_implemented("verify", "Phase 10")


@app.command()
def inspect(
    stack: str = typer.Argument(..., help="Name of the stack to inspect."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Show the resolved stack, its dataset mapping, and its backup group. No pause, no snapshot."""
    stacks = _discover_or_exit(stack)
    resolution = resolve_datasets(stacks, ZFSBackend())
    group = compute_group(stack, stacks, resolution.share_key)

    if json_output:
        typer.echo(json.dumps(_inspect_payload(stack, stacks, group, resolution), indent=2))
    else:
        typer.echo(_render_inspect(stack, stacks, group, resolution))


def _inspect_payload(
    stack: str,
    stacks: dict[str, StackDescriptor],
    group: BackupGroup,
    resolution: DatasetResolution,
) -> dict:
    descriptor = stacks[stack]
    volumes = []
    for v in descriptor.volumes:
        match = resolution.matches.get(v.source)
        volumes.append(
            {
                "service": v.service,
                "type": v.type,
                "source": v.source,
                "destination": v.destination,
                "status": volume_status(match, resolution.zfs_checked),
                "dataset": match.name if match else None,
            }
        )
    return {
        "stack": stack,
        "enabled": descriptor.enabled,
        "containers": [c.model_dump() for c in descriptor.containers],
        "declared_depends_on": descriptor.declared_depends_on,
        "retention_overrides": descriptor.retention_overrides,
        "label_problems": descriptor.label_problems,
        "volumes": volumes,
        "zfs_checked": resolution.zfs_checked,
        "group": group.model_dump(),
        "warnings": resolution.warnings,
    }


def _render_inspect(
    stack: str,
    stacks: dict[str, StackDescriptor],
    group: BackupGroup,
    resolution: DatasetResolution,
) -> str:
    descriptor = stacks[stack]
    lines = [f"Stack '{stack}'", f"  enabled: {'yes' if descriptor.enabled else 'no'}", "  containers:"]
    for c in descriptor.containers:
        lines.append(f"    - {c.name} (service: {c.service}, {'running' if c.running else 'stopped'})")
    if descriptor.declared_depends_on:
        lines.append(f"  declared depends_on: {', '.join(descriptor.declared_depends_on)}")
    if descriptor.retention_overrides:
        overrides = ", ".join(f"{k}={v}" for k, v in descriptor.retention_overrides.items())
        lines.append(f"  retention overrides: {overrides}")
    lines.append(f"  label problems: {'; '.join(descriptor.label_problems) or '(none)'}")

    lines += ["", "Volumes:"]
    if not descriptor.volumes:
        lines.append("  (none)")
    for v in descriptor.volumes:
        match = resolution.matches.get(v.source)
        status = volume_status(match, resolution.zfs_checked)
        where = {
            "ok": f"dataset {match.name}" if match else "",
            "inside-dataset": f"INSIDE dataset {match.name}" if match else "",
            "no-dataset": "NOT on a ZFS dataset",
            "unchecked": "ZFS not checked",
        }[status]
        lines.append(f"  - {v.service}: {v.source} -> {v.destination}  [{where}]")

    lines += ["", f"Backup group: {len(group.members)} member(s)"]
    for member in group.members:
        lines.append(f"  - {member}" + ("  (this stack)" if member == stack else ""))
    for link in group.links:
        lines.append(f"      linked: {link}")

    if group.missing_dependencies:
        lines += ["", "Problems:"] + [f"  x {p}" for p in group.missing_dependencies]
    if resolution.warnings:
        lines += ["", "Warnings:"] + [f"  ! {w}" for w in resolution.warnings]
    return "\n".join(lines)


@config_app.command("validate")
def config_validate(ctx: typer.Context) -> None:
    """Check the effective configuration (environment variables over the optional config.toml)."""
    config = _load(ctx)
    path = ctx.obj["config_path"]
    source = str(path) if path.exists() else f"{path} (not present)"
    typer.echo(f"configuration valid; config file: {source}")
    kind = "local" if config.repo.local_path else "remote"
    typer.echo(f"  repo: {config.repo.location} ({kind})")
    typer.echo(f"  group size threshold: {config.groups.confirm_size_threshold}")
    r = config.retention
    typer.echo(f"  default retention: daily={r.keep_daily} weekly={r.keep_weekly} monthly={r.keep_monthly}")
    typer.echo("  stacks are enabled per stack with the dasbar.enable label (see `dasbar stacks`)")
    for warning in check_config(config, path):
        typer.secho(f"  warning: {warning}", fg=typer.colors.YELLOW)


if __name__ == "__main__":
    app()

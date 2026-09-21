"""Typer entrypoint for dasbar.

Command surface mirrors the reference table in docs/cli-and-config.md. Each
subcommand is a stub until its corresponding implementation phase
(see docs/architecture.md, "Implementation order") lands.
"""

from __future__ import annotations

from pathlib import Path

import docker
import typer

from dasbar import __version__
from dasbar.config import (
    DEFAULT_CONFIG_PATH,
    Config,
    ConfigError,
    check_config,
    load_config,
)
from dasbar.discovery import discover_all
from dasbar.plan import build_plan, render_plan
from dasbar.snapshot.zfs_backend import ZFSBackend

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
) -> None:
    """Pause, snapshot, and back up a stack (and its coordinated group)."""
    if dry_run:
        _dry_run_backup(_load(ctx), stack, confirm_group_size)
        return
    _not_implemented("backup", "Phase 8")


def _dry_run_backup(config: Config, stack: str, confirm_group_size: bool) -> None:
    try:
        stacks = discover_all(docker.from_env())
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

    plan = build_plan(stack, stacks, ZFSBackend(), config, confirm_group_size)
    typer.echo(render_plan(plan))
    if plan.blockers:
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
    stack: str = typer.Argument(..., help="Name of the Compose stack to restore."),
    snapshot: str = typer.Option(None, "--snapshot", help="Restic snapshot ID."),
    latest: bool = typer.Option(True, "--latest"),
    at: str = typer.Option(None, "--at", help="Restore as of this timestamp."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    yes: bool = typer.Option(False, "--yes"),
) -> None:
    """Restore a stack (and its group, if applicable) from a backup."""
    _not_implemented("restore", "Phase 9")


@app.command(name="list")
def list_backups(
    stack: str = typer.Argument(None, help="Optional stack name filter."),
    json_output: bool = typer.Option(False, "--json"),
    group: str = typer.Option(None, "--group", help="Filter by group ID."),
) -> None:
    """List backups, queried live from restic."""
    _not_implemented("list", "Phase 7")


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
    """Show the resolved StackDescriptor, dataset mapping, and BackupGroup."""
    _not_implemented("inspect", "Phase 3")


@app.command()
def recover(
    dry_run: bool = typer.Option(False, "--dry-run"),
    yes: bool = typer.Option(False, "--yes"),
) -> None:
    """Unpause containers and clean up snapshots left by a killed run."""
    _not_implemented("recover", "Phase 8")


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

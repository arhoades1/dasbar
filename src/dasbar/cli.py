"""Typer entrypoint for dasbar.

Command surface mirrors the reference table in docs/cli-and-config.md. Each
subcommand is a stub until its corresponding implementation phase
(see docs/architecture.md, "Implementation order") lands.
"""

from __future__ import annotations

import docker
import typer

from dasbar import __version__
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


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"dasbar {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    config: str = typer.Option(
        "/etc/dasbar/config.toml", "--config", help="Path to config.toml."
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


@app.command()
def backup(
    stack: str = typer.Argument(..., help="Name of the Compose stack to back up."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    confirm_group_size: bool = typer.Option(False, "--confirm-group-size"),
) -> None:
    """Pause, snapshot, and back up a stack (and its coordinated group)."""
    if dry_run:
        _dry_run_backup(stack, confirm_group_size)
        return
    _not_implemented("backup", "Phase 8")


def _dry_run_backup(stack: str, confirm_group_size: bool) -> None:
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

    plan = build_plan(stack, stacks, ZFSBackend(), confirm_group_size)
    typer.echo(render_plan(plan))
    if plan.blockers:
        raise typer.Exit(code=1)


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
def config_validate() -> None:
    """Load config.toml against the schema and report errors."""
    _not_implemented("config validate", "Phase 1")


if __name__ == "__main__":
    app()

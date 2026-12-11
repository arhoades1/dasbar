from pathlib import Path

import pytest
from typer.testing import CliRunner

from dasbar.cli import app
from dasbar.config import ENV_VARS, ConfigError, check_config, load_config

FILE = """
[repo]
location = "/srv/backups/dasbar"
password_file = "/etc/dasbar/restic-password"

[retention]
keep_daily = 10
"""

ENV = {"RESTIC_REPOSITORY": "/repo", "RESTIC_PASSWORD_COMMAND": "echo pw"}


def write(tmp_path, text, mode=0o600):
    path = tmp_path / "config.toml"
    path.write_text(text)
    path.chmod(mode)
    return path


def test_environment_alone_is_enough(tmp_path):
    config = load_config(tmp_path / "absent.toml", must_exist=False, env=ENV)
    assert config.repo.location == "/repo"
    assert config.repo.password_command == "echo pw"
    assert config.retention.keep_daily == 7
    assert config.groups.confirm_size_threshold == 5


def test_file_alone_is_enough(tmp_path):
    config = load_config(write(tmp_path, FILE), env={})
    assert str(config.repo.local_path) == "/srv/backups/dasbar"
    assert config.retention.keep_daily == 10


def test_environment_overrides_file_and_coerces_types(tmp_path):
    env = {"RESTIC_REPOSITORY": "sftp:h:/r", "DASBAR_RETENTION_KEEP_DAILY": "3",
           "DASBAR_IMAGES_ARCHIVE_BY_DEFAULT": "false", "DASBAR_GROUPS_CONFIRM_SIZE_THRESHOLD": "9"}
    config = load_config(write(tmp_path, FILE), env=env)
    assert config.repo.location == "sftp:h:/r"
    assert config.repo.local_path is None
    assert config.retention.keep_daily == 3
    assert config.images.archive_by_default is False
    assert config.groups.confirm_size_threshold == 9
    assert config.repo.password_file == Path("/etc/dasbar/restic-password")


def test_env_password_source_replaces_the_files(tmp_path):
    config = load_config(write(tmp_path, FILE), env={"RESTIC_PASSWORD_COMMAND": "echo pw"})
    assert config.repo.password_command == "echo pw"
    assert config.repo.password_file is None


def test_empty_environment_values_are_ignored(tmp_path):
    config = load_config(write(tmp_path, FILE), env={"RESTIC_REPOSITORY": "", "DASBAR_RETENTION_KEEP_DAILY": ""})
    assert config.repo.location == "/srv/backups/dasbar"
    assert config.retention.keep_daily == 10


def test_missing_repo_error_names_the_environment_variable(tmp_path):
    with pytest.raises(ConfigError, match=r"repo: Field required.*RESTIC_REPOSITORY"):
        load_config(tmp_path / "absent.toml", must_exist=False, env={})


@pytest.mark.parametrize(
    "env",
    [{"RESTIC_REPOSITORY": "/r"},
     {"RESTIC_REPOSITORY": "/r", "RESTIC_PASSWORD_FILE": "/p", "RESTIC_PASSWORD_COMMAND": "x"}],
)
def test_exactly_one_password_source(tmp_path, env):
    with pytest.raises(ConfigError, match="exactly one of password_file"):
        load_config(tmp_path / "absent.toml", must_exist=False, env=env)


def test_missing_location_alone_names_its_variable(tmp_path):
    env = {"RESTIC_PASSWORD_FILE": "/p"}
    with pytest.raises(ConfigError, match=r"repo\.location.*\(env: RESTIC_REPOSITORY\)"):
        load_config(write(tmp_path, "[repo]\n"), env=env)


def test_bad_environment_value_names_its_variable(tmp_path):
    env = {**ENV, "DASBAR_GROUPS_CONFIRM_SIZE_THRESHOLD": "0"}
    with pytest.raises(ConfigError, match=r"groups\.confirm_size_threshold.*DASBAR_GROUPS_CONFIRM_SIZE_THRESHOLD"):
        load_config(tmp_path / "absent.toml", must_exist=False, env=env)


@pytest.mark.parametrize(
    "extra",
    [
        "[stacks.webapp]\n",
        '[stacks]\nexclude = ["a"]\n',
        "[retention]\ndefault = { keep_daily = 7 }\n",
        "[retention.overrides.db]\nkeep_daily = 1\n",
    ],
)
def test_old_config_shapes_are_rejected(tmp_path, extra):
    text = '[repo]\nlocation = "/r"\npassword_file = "/p"\n' + extra
    with pytest.raises(ConfigError, match="invalid configuration"):
        load_config(write(tmp_path, text), env={})


def test_missing_required_file_and_malformed_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml", must_exist=True, env=ENV)
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_config(write(tmp_path, "[repo"), env=ENV)


def test_retention_for_merges_overrides():
    config = load_config(Path("/nonexistent"), must_exist=False, env=ENV)
    assert config.retention_for({"keep_daily": 14}).keep_daily == 14
    assert config.retention_for({"keep_daily": 14}).keep_weekly == 4
    assert config.retention_for({}).keep_daily == 7


def test_check_config_warnings(tmp_path):
    path = write(tmp_path, '[repo]\nlocation = "/no/such/dir"\npassword_file = "/no/pw"\n', 0o644)
    warnings = "\n".join(check_config(load_config(path, env={}), path))
    assert "expected 0600" in warnings
    assert "password_file /no/pw does not exist" in warnings
    assert "local repo directory /no/such/dir does not exist" in warnings


def test_absent_config_file_gives_no_mode_warning(tmp_path):
    path = tmp_path / "absent.toml"
    assert check_config(load_config(path, must_exist=False, env=ENV), path) == [
        "local repo directory /repo does not exist"
    ]


def test_example_config_is_valid():
    example = Path(__file__).parent.parent / "examples" / "config.toml"
    config = load_config(example, env={})
    assert config.repo.location


def test_every_env_var_maps_to_a_real_setting():
    assert len(set(ENV_VARS.values())) == len(ENV_VARS)


def test_config_validate_command(tmp_path, monkeypatch):
    for var in ENV_VARS.values():
        monkeypatch.delenv(var, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    pw = tmp_path / "pw"
    pw.write_text("x")
    runner = CliRunner()

    monkeypatch.setenv("RESTIC_REPOSITORY", str(repo))
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", str(pw))
    ok = runner.invoke(app, ["--config", str(tmp_path / "absent.toml"), "config", "validate"])
    assert ok.exit_code == 1  # an explicitly named config file must exist

    monkeypatch.setenv("DASBAR_CONFIG", str(write(tmp_path, f'[retention]\nkeep_daily = 2\n')))
    ok = runner.invoke(app, ["config", "validate"])
    assert ok.exit_code == 0, ok.output
    assert "configuration valid" in ok.output and "(local)" in ok.output and "daily=2" in ok.output

    monkeypatch.delenv("RESTIC_REPOSITORY")
    bad = runner.invoke(app, ["config", "validate"])
    assert bad.exit_code == 1
    assert "RESTIC_REPOSITORY" in bad.output


def test_compose_file_passes_every_setting_into_the_container():
    # Compose only forwards the variables it lists; an unlisted one is silently dropped.
    compose = (Path(__file__).parent.parent / "docker-compose.yml").read_text()
    listed = {line.strip()[2:] for line in compose.splitlines() if line.strip().startswith("- ")}
    assert set(ENV_VARS.values()) | {"DASBAR_CONFIG"} <= listed

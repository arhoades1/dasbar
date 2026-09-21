import pytest
from typer.testing import CliRunner

from dasbar.cli import app
from dasbar.config import Config, ConfigError, check_config, load_config

VALID = """
[repo]
location = "/srv/backups/dasbar"
password_file = "/etc/dasbar/restic-password"

[retention]
default = {}

[stacks.webapp]

[stacks.db]
retention = { keep_daily = 14 }
"""


def write(tmp_path, text, mode=0o600):
    path = tmp_path / "config.toml"
    path.write_text(text)
    path.chmod(mode)
    return path


def test_valid_config_with_local_repo_and_opt_in_stacks(tmp_path):
    config = load_config(write(tmp_path, VALID.replace("[retention]\ndefault = {}\n", "")))
    assert str(config.repo.local_path) == "/srv/backups/dasbar"
    assert set(config.stacks) == {"webapp", "db"}
    assert config.groups.confirm_size_threshold == 5


def test_per_stack_retention_merges_over_default(tmp_path):
    config = load_config(write(tmp_path, VALID.replace("[retention]\ndefault = {}\n", "")))
    assert config.retention_for("db").keep_daily == 14
    assert config.retention_for("db").keep_weekly == 4
    assert config.retention_for("webapp").keep_daily == 7


def test_remote_repo_is_not_local():
    config = Config.model_validate(
        {"repo": {"location": "sftp:host:/r", "password_command": "pass restic"}}
    )
    assert config.repo.local_path is None


@pytest.mark.parametrize(
    "repo",
    [
        {"location": "/r"},
        {"location": "/r", "password_file": "/p", "password_command": "x"},
    ],
)
def test_exactly_one_password_source(repo):
    with pytest.raises(Exception, match="exactly one of password_file or password_command"):
        Config.model_validate({"repo": repo})


@pytest.mark.parametrize(
    "extra",
    [
        '[stacks]\nexclude = ["a"]\n',
        "[stacks.overrides.legacy]\ncompose_path = '/x'\n",
        "[retention.overrides.db]\nkeep_daily = 1\n",
    ],
)
def test_old_config_shapes_are_rejected(tmp_path, extra):
    text = '[repo]\nlocation = "/r"\npassword_file = "/p"\n' + extra
    with pytest.raises(ConfigError, match="invalid config"):
        load_config(write(tmp_path, text))


def test_errors_name_the_offending_key(tmp_path):
    text = '[repo]\nlocation = "/r"\npassword_file = "/p"\n[groups]\nconfirm_size_threshold = 0\n'
    with pytest.raises(ConfigError, match=r"groups\.confirm_size_threshold"):
        load_config(write(tmp_path, text))


def test_missing_and_malformed_files(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_config(write(tmp_path, "[repo"))


def test_check_config_warnings(tmp_path):
    path = write(tmp_path, '[repo]\nlocation = "/no/such/dir"\npassword_file = "/no/pw"\n', 0o644)
    warnings = check_config(load_config(path), path)
    joined = "\n".join(warnings)
    assert "expected 0600" in joined
    assert "password_file /no/pw does not exist" in joined
    assert "local repo directory /no/such/dir does not exist" in joined
    assert "no stacks are enabled" in joined


def test_config_validate_command(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    pw = tmp_path / "pw"
    pw.write_text("x")
    path = write(
        tmp_path,
        f'[repo]\nlocation = "{repo}"\npassword_file = "{pw}"\n[stacks.webapp]\n',
    )
    runner = CliRunner()
    ok = runner.invoke(app, ["--config", str(path), "config", "validate"])
    assert ok.exit_code == 0
    assert "valid" in ok.output and "webapp" in ok.output and "(local)" in ok.output

    bad = runner.invoke(app, ["--config", str(tmp_path / "missing.toml"), "config", "validate"])
    assert bad.exit_code == 1

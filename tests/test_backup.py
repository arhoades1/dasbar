import json
import os
import shutil
import stat
import sys

import pytest

from dasbar.backup import ResticError, Restic, stack_tag
from dasbar.config import RepoConfig, RetentionPolicy


def fake_restic(tmp_path, behaviours):
    """A stand-in `restic` executable.

    `behaviours` maps the restic subcommand to (exit code, stdout lines, stderr).
    The script records its argv and the repo/password environment for assertions.
    """
    log = tmp_path / "calls.jsonl"
    script = tmp_path / "restic"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"behaviours = {json.dumps(behaviours)!r}\n"
        "behaviours = json.loads(behaviours)\n"
        "env = {k: v for k, v in os.environ.items() if k.startswith('RESTIC')}\n"
        f"open({str(log)!r}, 'a').write(json.dumps({{'argv': sys.argv[1:], 'env': env}}) + '\\n')\n"
        "code, lines, err = behaviours[sys.argv[1]]\n"
        "for line in lines:\n"
        "    print(line)\n"
        "sys.stderr.write(err)\n"
        "sys.exit(code)\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()]

    return str(script), calls


def repo(**kw):
    return RepoConfig(location="/repo", password_file="/etc/pw", **kw)


SUMMARY = json.dumps(
    {
        "message_type": "summary",
        "snapshot_id": "abc123",
        "files_new": 3,
        "files_changed": 1,
        "files_unmodified": 9,
        "data_added": 2048,
        "total_bytes_processed": 4096,
        "total_duration": 1.5,
    }
)
STATUS = json.dumps({"message_type": "status", "percent_done": 0.5})


def test_backup_parses_summary_and_passes_tags_and_paths(tmp_path):
    binary, calls = fake_restic(tmp_path, {"backup": (0, [STATUS, "not json", SUMMARY], "")})
    result = Restic(repo(), binary=binary, environ={}).backup(
        ["/a/.zfs/snapshot/t", "/b/.zfs/snapshot/t"], tags=[stack_tag("app"), "group:g1"]
    )
    assert result.snapshot_id == "abc123"
    assert (result.files_new, result.data_added, result.duration) == (3, 2048, 1.5)
    argv = calls()[0]["argv"]
    assert argv[:4] == ["backup", "--json", "--host", "dasbar"]
    assert argv.count("--tag") == 2 and "stack:app" in argv and "group:g1" in argv
    assert argv[-2:] == ["/a/.zfs/snapshot/t", "/b/.zfs/snapshot/t"]


def test_password_source_comes_from_config_and_inline_password_is_dropped(tmp_path):
    binary, calls = fake_restic(tmp_path, {"backup": (0, [SUMMARY], "")})
    environ = {"RESTIC_PASSWORD": "inline", "RESTIC_PASSWORD_COMMAND": "echo old", "PATH": "/x"}
    Restic(repo(), binary=binary, environ=environ).backup(["/p"])
    env = calls()[0]["env"]
    assert env["RESTIC_REPOSITORY"] == "/repo"
    assert env["RESTIC_PASSWORD_FILE"] == "/etc/pw"
    assert "RESTIC_PASSWORD" not in env and "RESTIC_PASSWORD_COMMAND" not in env

    cmd_repo = RepoConfig(location="/repo", password_command="echo pw")
    Restic(cmd_repo, binary=binary, environ={}).backup(["/p"])
    env = calls()[1]["env"]
    assert env["RESTIC_PASSWORD_COMMAND"] == "echo pw" and "RESTIC_PASSWORD_FILE" not in env


def test_incomplete_backup_raises_but_keeps_the_snapshot_id(tmp_path):
    binary, _ = fake_restic(
        tmp_path,
        {
            "backup": (
                3,
                [json.dumps({"message_type": "error", "error": {"message": "permission denied"}}), SUMMARY],
                "warning: incomplete",
            )
        },
    )
    with pytest.raises(ResticError, match="permission denied") as info:
        Restic(repo(), binary=binary, environ={}).backup(["/p"])
    assert info.value.returncode == 3 and info.value.snapshot_id == "abc123"


def test_failure_without_json_reports_stderr(tmp_path):
    binary, _ = fake_restic(tmp_path, {"backup": (1, [], "Fatal: wrong password")})
    with pytest.raises(ResticError, match="wrong password"):
        Restic(repo(), binary=binary, environ={}).backup(["/p"])


def test_success_without_a_snapshot_id_is_an_error(tmp_path):
    binary, _ = fake_restic(tmp_path, {"backup": (0, [STATUS], "")})
    with pytest.raises(ResticError, match="snapshot ID"):
        Restic(repo(), binary=binary, environ={}).backup(["/p"])


def test_missing_binary_and_empty_path_list():
    r = Restic(repo(), binary="/nonexistent/restic", environ={})
    with pytest.raises(ResticError, match="not found"):
        r.backup(["/p"])
    with pytest.raises(ValueError):
        r.backup([])


def test_repo_exists_distinguishes_missing_from_broken(tmp_path):
    binary, _ = fake_restic(tmp_path, {"cat": (0, ['{"id": "x"}'], "")})
    assert Restic(repo(), binary=binary, environ={}).repo_exists() is True
    binary, _ = fake_restic(tmp_path, {"cat": (10, [], "Fatal: repository does not exist")})
    assert Restic(repo(), binary=binary, environ={}).repo_exists() is False
    binary, _ = fake_restic(tmp_path, {"cat": (12, [], "Fatal: wrong password")})
    with pytest.raises(ResticError, match="wrong password"):
        Restic(repo(), binary=binary, environ={}).repo_exists()


def test_snapshots_lists_by_stack_tag(tmp_path):
    listing = json.dumps([{"id": "a", "tags": ["stack:app"]}, {"id": "b", "tags": ["stack:app"]}])
    binary, calls = fake_restic(tmp_path, {"snapshots": (0, [listing], "")})
    found = Restic(repo(), binary=binary, environ={}).snapshots("app")
    assert [s["id"] for s in found] == ["a", "b"]
    assert calls()[0]["argv"] == ["snapshots", "--json", "--tag", "stack:app"]


def test_forget_groups_by_host_only_and_prunes(tmp_path):
    binary, calls = fake_restic(tmp_path, {"forget": (0, ["[]"], "")})
    Restic(repo(), binary=binary, environ={}).forget(
        "app", RetentionPolicy(keep_daily=7, keep_weekly=4, keep_monthly=6)
    )
    argv = calls()[0]["argv"]
    assert "--prune" in argv
    assert argv[argv.index("--group-by") + 1] == "host"
    assert argv[argv.index("--tag") + 1] == "stack:app"
    assert argv[argv.index("--host") + 1] == "dasbar"
    assert argv[argv.index("--keep-weekly") + 1] == "4"


def test_forget_refuses_a_policy_that_keeps_nothing(tmp_path):
    binary, _ = fake_restic(tmp_path, {"forget": (0, [], "")})
    with pytest.raises(ValueError):
        Restic(repo(), binary=binary, environ={}).forget(
            "app", RetentionPolicy(keep_daily=0, keep_weekly=0, keep_monthly=0)
        )


@pytest.mark.skipif(shutil.which("restic") is None, reason="restic is not installed")
def test_against_real_restic(tmp_path):
    (tmp_path / "pw").write_text("pw\n")
    data = tmp_path / "data"
    data.mkdir()
    (data / "f.txt").write_text("hello")
    r = Restic(
        RepoConfig(location=str(tmp_path / "repo"), password_file=tmp_path / "pw"),
        environ=dict(os.environ),
    )
    assert r.repo_exists() is False
    r.init()
    assert r.repo_exists() is True
    first = r.backup([str(data)], tags=[stack_tag("app")])
    (data / "g.txt").write_text("more")
    second = r.backup([str(data)], tags=[stack_tag("app")])
    assert second.snapshot_id != first.snapshot_id
    assert len(r.snapshots("app")) == 2
    r.forget("app", RetentionPolicy(keep_daily=1, keep_weekly=0, keep_monthly=0))
    assert len(r.snapshots("app")) == 1


def test_dump_returns_raw_bytes_and_reports_failures(tmp_path):
    binary, calls = fake_restic(tmp_path, {"dump": (0, ['{"a": 1}'], "")})
    out = Restic(repo(), binary=binary, environ={}).dump("abc", "/p/manifest.json")
    assert out.strip() == b'{"a": 1}'
    assert calls()[0]["argv"] == ["dump", "abc", "/p/manifest.json"]
    binary, _ = fake_restic(tmp_path, {"dump": (1, [], "no such file")})
    with pytest.raises(ResticError, match="no such file"):
        Restic(repo(), binary=binary, environ={}).dump("abc", "/p")


def test_describe_snapshot_reads_dasbar_tags():
    from dasbar.backup import describe_snapshot

    info = describe_snapshot(
        {"id": "abcdef12", "time": "2026-10-22T19:10:55Z", "paths": ["/a", "/b"],
         "tags": ["stack:app", "group:g1", "zfs:snap1"]}
    )
    assert (info.stack, info.group_id, info.zfs_tag, len(info.paths)) == ("app", "g1", "snap1", 2)
    assert describe_snapshot({"id": "x", "tags": ["other"]}).stack is None

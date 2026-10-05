import json
from types import SimpleNamespace

from typer.testing import CliRunner

from dasbar.cli import app
from dasbar.discovery import DEPENDS_ON_LABEL, ENABLE_LABEL, PROJECT_LABEL, SERVICE_LABEL

runner = CliRunner()


def container(name, project, service, sources, status="running", depends_on=None,
              enable="true", labels=None):
    mounts = [
        {"Type": "bind", "Source": s, "Destination": f"/mnt{i}"} for i, s in enumerate(sources)
    ]
    all_labels = {PROJECT_LABEL: project, SERVICE_LABEL: service}
    if depends_on is not None:
        all_labels[DEPENDS_ON_LABEL] = depends_on
    if enable is not None:
        all_labels[ENABLE_LABEL] = enable
    all_labels.update(labels or {})
    return SimpleNamespace(name=name, status=status, labels=all_labels, attrs={"Mounts": mounts})


def test_inspect_unknown_stack_lists_discovered_names(monkeypatch):
    client = SimpleNamespace(containers=SimpleNamespace(list=lambda **kw: [container("a-x-1", "a", "x", [])]))
    monkeypatch.setattr("docker.from_env", lambda: client)
    result = runner.invoke(app, ["inspect", "ghost"])
    assert result.exit_code == 1
    assert "Discovered stacks: a" in result.output


def test_inspect_shows_stack_group_and_label_problems(monkeypatch):
    client = SimpleNamespace(
        containers=SimpleNamespace(
            list=lambda **kw: [
                container("app-web-1", "app", "web", ["/d/html"], depends_on="cache"),
                container("cache-redis-1", "cache", "redis", ["/d/redis"]),
                container("a-x-1", "a", "x", [], labels={"dasbar.typo": "1"}),
            ]
        )
    )
    monkeypatch.setattr("docker.from_env", lambda: client)

    result = runner.invoke(app, ["inspect", "app"])
    assert result.exit_code == 0
    assert "Stack 'app'" in result.output
    assert "enabled: yes" in result.output
    assert "app-web-1 (service: web, running)" in result.output
    assert "declared depends_on: cache" in result.output
    assert "Backup group: 2 member(s)" in result.output
    assert "- app  (this stack)" in result.output
    assert "- cache" in result.output
    assert "/d/html -> /mnt0" in result.output
    assert "ZFS not checked" in result.output
    assert "ZFS is not available here" in result.output
    # the unrelated stack's label problem must not leak into this stack's output
    assert "typo" not in result.output


def test_inspect_json_output(monkeypatch):
    client = SimpleNamespace(
        containers=SimpleNamespace(list=lambda **kw: [container("a-x-1", "a", "x", ["/d/a"])])
    )
    monkeypatch.setattr("docker.from_env", lambda: client)

    result = runner.invoke(app, ["inspect", "a", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["stack"] == "a"
    assert payload["enabled"] is True
    assert payload["group"]["members"] == ["a"]
    assert payload["volumes"][0]["source"] == "/d/a"
    assert payload["volumes"][0]["status"] == "unchecked"


def test_inspect_surfaces_missing_dependency_as_a_problem(monkeypatch):
    client = SimpleNamespace(
        containers=SimpleNamespace(
            list=lambda **kw: [container("a-x-1", "a", "x", [], depends_on="ghost")]
        )
    )
    monkeypatch.setattr("docker.from_env", lambda: client)

    result = runner.invoke(app, ["inspect", "a"])
    assert result.exit_code == 0
    assert "Problems:" in result.output
    assert "no stack named 'ghost' was found" in result.output

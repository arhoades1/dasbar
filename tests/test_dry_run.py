from types import SimpleNamespace

from dasbar.config import Config
from dasbar.discovery import (
    CONFIG_FILES_LABEL,
    PROJECT_LABEL,
    SERVICE_LABEL,
    discover_all,
)
from dasbar.plan import build_plan, render_plan
from dasbar.snapshot import DatasetMatch, SnapshotBackend


def container(name, project, service, sources, status="running", config_files=""):
    mounts = [
        {"Type": "bind", "Source": s, "Destination": f"/mnt{i}"} for i, s in enumerate(sources)
    ]
    return SimpleNamespace(
        name=name,
        status=status,
        labels={PROJECT_LABEL: project, SERVICE_LABEL: service, CONFIG_FILES_LABEL: config_files},
        attrs={"Mounts": mounts},
    )


def cfg(*stacks, threshold=5):
    return Config.model_validate(
        {
            "repo": {"location": "/r", "password_file": "/p"},
            "groups": {"confirm_size_threshold": threshold},
            "stacks": {name: {} for name in stacks},
        }
    )


class FakeClient:
    def __init__(self, containers):
        self.containers = SimpleNamespace(list=lambda **kw: containers)


class FakeZFS(SnapshotBackend):
    def __init__(self, datasets):
        self.datasets = datasets  # {mountpoint: name}

    def is_available(self):
        return True

    def find_dataset(self, path):
        best = None
        for mp, name in self.datasets.items():
            if (path == mp or path.startswith(mp + "/")) and (best is None or len(mp) > len(best)):
                best = mp
        return DatasetMatch(self.datasets[best], best, path == best) if best else None


class NoZFS(SnapshotBackend):
    def is_available(self):
        return False

    def find_dataset(self, path):
        raise AssertionError("must not be called when ZFS is unavailable")


def test_shared_path_and_declared_dependency_form_one_group(tmp_path):
    compose = tmp_path / "compose.yml"
    compose.write_text("x-dasbar:\n  depends_on: [cache]\n")
    client = FakeClient(
        [
            container("app-web-1", "app", "web", ["/d/html"], config_files=str(compose)),
            container("cache-redis-1", "cache", "redis", ["/d/redis"]),
            container("sib-reader-1", "sib", "reader", ["/d/redis"]),
            container("other-x-1", "other", "x", ["/d/other"]),
        ]
    )
    stacks = discover_all(client)
    assert stacks["app"].declared_depends_on == ["cache"]

    plan = build_plan("app", stacks, NoZFS(), cfg("app", "cache", "sib"))
    assert plan.group.members == ["app", "cache", "sib"]
    assert "other" not in plan.group.members
    assert not plan.blockers
    assert any("ZFS is not available" in w for w in plan.warnings)
    assert "dry run" in render_plan(plan)


def test_unreadable_compose_file_warns(tmp_path):
    client = FakeClient(
        [container("a-x-1", "a", "x", ["/d/a"], config_files=str(tmp_path / "missing.yml"))]
    )
    plan = build_plan("a", discover_all(client), NoZFS(), cfg("a"))
    assert any("not readable" in w for w in plan.warnings)


def test_zfs_subdirectory_volume_is_a_blocker():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", ["/pool/a", "/pool/shared/sub"]),
        ]
    )
    zfs = FakeZFS({"/pool/a": "pool/a", "/pool/shared": "pool/shared"})
    plan = build_plan("a", discover_all(client), zfs, cfg("a"))
    assert len(plan.blockers) == 1
    assert "subdirectory of dataset pool/shared" in plan.blockers[0]
    assert "pool/a@" in render_plan(plan)


def test_shared_dataset_groups_stacks_via_zfs():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", ["/pool/one"]),
            container("b-x-1", "b", "x", ["/pool/one"]),
        ]
    )
    plan = build_plan("a", discover_all(client), FakeZFS({"/pool/one": "pool/one"}), cfg("a", "b"))
    assert plan.group.members == ["a", "b"]
    assert "share dataset pool/one" in plan.group.links[0]


def test_group_size_threshold_blocks_without_confirmation():
    client = FakeClient([container(f"a-x-{i}", "a", "x", []) for i in range(3)])
    stacks = discover_all(client)
    config = cfg("a", threshold=2)
    assert build_plan("a", stacks, NoZFS(), config).blockers
    assert not build_plan("a", stacks, NoZFS(), config, confirm_group_size=True).blockers


def test_stacks_must_be_enabled_including_group_members():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", ["/d/shared"]),
            container("b-x-1", "b", "x", ["/d/shared"]),
        ]
    )
    stacks = discover_all(client)
    plan = build_plan("a", stacks, NoZFS(), cfg("a"))
    assert plan.blockers == ["b is not enabled in config (add a [stacks.b] table)"]
    assert build_plan("a", stacks, NoZFS(), cfg()).blockers[0].startswith("a is not enabled")
    assert not build_plan("a", stacks, NoZFS(), cfg("a", "b")).blockers


def test_compose_path_override_replaces_label(tmp_path):
    override = tmp_path / "override.yml"
    override.write_text("x-dasbar:\n  depends_on: [other]\n")
    client = FakeClient([container("a-x-1", "a", "x", [], config_files="/labeled/nope.yml")])
    stack = discover_all(client, {"a": str(override)})["a"]
    assert stack.compose_files == [str(override)]
    assert stack.declared_depends_on == ["other"]
    assert not stack.warnings

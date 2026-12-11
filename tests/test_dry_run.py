from types import SimpleNamespace

import pytest

from dasbar.config import Config
from dasbar.discovery import (
    COMPOSE_DEPENDS_ON_LABEL,
    DEPENDS_ON_LABEL,
    ENABLE_LABEL,
    PROJECT_LABEL,
    SERVICE_LABEL,
    discover_all,
)
from dasbar.plan import build_plan, render_plan
from dasbar.snapshot import DatasetMatch, SnapshotBackend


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


def cfg(threshold=5):
    return Config.model_validate(
        {
            "repo": {"location": "/r", "password_file": "/p"},
            "groups": {"confirm_size_threshold": threshold},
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

    def snapshot(self, datasets, tag):
        raise AssertionError("a dry run must not snapshot")

    def destroy(self, datasets, tag):
        raise AssertionError("a dry run must not destroy")

    def rollback(self, datasets, tag):
        raise AssertionError("a dry run must not roll back")

    def resolve_path(self, match, tag):
        raise AssertionError("a dry run must not resolve snapshot paths")


class NoZFS(SnapshotBackend):
    def is_available(self):
        return False

    def find_dataset(self, path):
        raise AssertionError("must not be called when ZFS is unavailable")

    def snapshot(self, datasets, tag):
        raise AssertionError("a dry run must not snapshot")

    def destroy(self, datasets, tag):
        raise AssertionError("a dry run must not destroy")

    def rollback(self, datasets, tag):
        raise AssertionError("a dry run must not roll back")

    def resolve_path(self, match, tag):
        raise AssertionError("a dry run must not resolve snapshot paths")


def test_shared_path_and_declared_dependency_form_one_group():
    client = FakeClient(
        [
            container("app-web-1", "app", "web", ["/d/html"], depends_on="cache"),
            container("cache-redis-1", "cache", "redis", ["/d/redis"]),
            container("sib-reader-1", "sib", "reader", ["/d/redis"]),
            container("other-x-1", "other", "x", ["/d/other"]),
        ]
    )
    stacks = discover_all(client)
    assert stacks["app"].declared_depends_on == ["cache"]

    plan = build_plan("app", stacks, NoZFS(), cfg())
    assert plan.group.members == ["app", "cache", "sib"]
    assert "other" not in plan.group.members
    assert not plan.blockers
    assert any("ZFS is not available" in w for w in plan.warnings)
    assert "dry run" in render_plan(plan)


def test_zfs_subdirectory_volume_is_a_blocker():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", ["/pool/a", "/pool/shared/sub"]),
        ]
    )
    zfs = FakeZFS({"/pool/a": "pool/a", "/pool/shared": "pool/shared"})
    plan = build_plan("a", discover_all(client), zfs, cfg())
    assert len(plan.blockers) == 1
    assert "subdirectory of dataset pool/shared" in plan.blockers[0]
    assert plan.datasets == ["pool/a"]  # never the dataset a subdirectory merely sits in


def test_blocked_plans_do_not_list_the_steps_or_a_snapshot_call():
    client = FakeClient([container("a-x-1", "a", "x", ["/pool/shared/sub"])])
    plan = build_plan("a", discover_all(client), FakeZFS({"/pool/shared": "pool/shared"}), cfg())
    text = render_plan(plan)
    assert plan.datasets == []
    assert "Steps that a real run would perform" not in text
    assert "zfs snapshot" not in text
    assert "A real run would refuse to proceed" in text


def test_clean_zfs_plan_lists_a_snapshot_of_every_exact_dataset():
    client = FakeClient([container("a-x-1", "a", "x", ["/pool/a", "/pool/b"])])
    zfs = FakeZFS({"/pool/a": "pool/a", "/pool/b": "pool/b"})
    plan = build_plan("a", discover_all(client), zfs, cfg())
    text = render_plan(plan)
    assert not plan.blockers
    assert f"zfs snapshot pool/a@{plan.tag} pool/b@{plan.tag}" in text


def test_snapshot_tag_uses_the_configured_prefix():
    client = FakeClient([container("a-x-1", "a", "x", [])])
    config = Config.model_validate(
        {"repo": {"location": "/r", "password_file": "/p"}, "snapshot": {"tag_prefix": "backup"}}
    )
    assert build_plan("a", discover_all(client), NoZFS(), config).tag.startswith("backup-a-")
    assert build_plan("a", discover_all(client), NoZFS(), cfg()).tag.startswith("dasbar-a-")


def test_shared_dataset_groups_stacks_via_zfs():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", ["/pool/one"]),
            container("b-x-1", "b", "x", ["/pool/one"]),
        ]
    )
    plan = build_plan("a", discover_all(client), FakeZFS({"/pool/one": "pool/one"}), cfg())
    assert plan.group.members == ["a", "b"]
    assert "share dataset pool/one" in plan.group.links[0]


def test_group_size_threshold_blocks_without_confirmation():
    client = FakeClient([container(f"a-x-{i}", "a", "x", []) for i in range(3)])
    stacks = discover_all(client)
    config = cfg(threshold=2)
    assert build_plan("a", stacks, NoZFS(), config).blockers
    assert not build_plan("a", stacks, NoZFS(), config, confirm_group_size=True).blockers


def test_stacks_must_be_enabled_including_group_members():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", ["/d/shared"]),
            container("b-x-1", "b", "x", ["/d/shared"], enable=None),
        ]
    )
    plan = build_plan("a", discover_all(client), NoZFS(), cfg())
    assert plan.blockers == [
        'b is not enabled (add the label dasbar.enable: "true" to one of its services)'
    ]

    only_b = FakeClient([container("b-x-1", "b", "x", [], enable="false")])
    blockers = build_plan("b", discover_all(only_b), NoZFS(), cfg()).blockers
    assert blockers[0].startswith("b is not enabled")


def test_enable_label_merges_across_containers():
    one = FakeClient([container("a-x-1", "a", "x", []), container("a-y-1", "a", "y", [], enable=None)])
    assert discover_all(one)["a"].enabled

    conflict = FakeClient(
        [container("a-x-1", "a", "x", []), container("a-y-1", "a", "y", [], enable="false")]
    )
    stack = discover_all(conflict)["a"]
    assert not stack.enabled
    assert any("true" in p and "false" in p for p in stack.label_problems)


@pytest.mark.parametrize("value", ["TRUE", " yes ", "1", "on"])
def test_truthy_enable_values(value):
    assert discover_all(FakeClient([container("a-x-1", "a", "x", [], enable=value)]))["a"].enabled


def test_invalid_enable_value_is_a_problem_and_a_blocker():
    stacks = discover_all(FakeClient([container("a-x-1", "a", "x", [], enable="maybe")]))
    assert not stacks["a"].enabled
    plan = build_plan("a", stacks, NoZFS(), cfg())
    assert any("invalid value 'maybe'" in b for b in plan.blockers)


def test_retention_labels_override_defaults_and_show_in_the_plan():
    labels = {"dasbar.retention.keep_daily": "14", "dasbar.retention.keep_monthly": "0"}
    stacks = discover_all(FakeClient([container("a-x-1", "a", "x", [], labels=labels)]))
    assert stacks["a"].retention_overrides == {"keep_daily": 14, "keep_monthly": 0}
    plan = build_plan("a", stacks, NoZFS(), cfg())
    assert plan.retention["a"].keep_daily == 14 and plan.retention["a"].keep_weekly == 4
    assert "keep daily=14 weekly=4 monthly=0" in render_plan(plan)


@pytest.mark.parametrize("value", ["-1", "many", "1.5", ""])
def test_invalid_retention_value_is_a_blocker(value):
    labels = {"dasbar.retention.keep_daily": value}
    stacks = discover_all(FakeClient([container("a-x-1", "a", "x", [], labels=labels)]))
    assert any("keep_daily" in b for b in build_plan("a", stacks, NoZFS(), cfg()).blockers)


def test_conflicting_retention_values_are_a_blocker():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", [], labels={"dasbar.retention.keep_daily": "5"}),
            container("a-y-1", "a", "y", [], labels={"dasbar.retention.keep_daily": "6"}),
        ]
    )
    assert any("conflicting" in b for b in build_plan("a", discover_all(client), NoZFS(), cfg()).blockers)


def test_unknown_dasbar_label_is_a_blocker_so_typos_are_not_silent():
    labels = {"dasbar.depend_on": "cache"}
    stacks = discover_all(FakeClient([container("a-x-1", "a", "x", [], labels=labels)]))
    blockers = build_plan("a", stacks, NoZFS(), cfg()).blockers
    assert any("unknown label 'dasbar.depend_on'" in b for b in blockers)


def test_problems_in_unrelated_stacks_are_ignored():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", ["/d/a"]),
            container("b-x-1", "b", "x", ["/d/b"], labels={"dasbar.typo": "1"}),
        ]
    )
    assert not build_plan("a", discover_all(client), NoZFS(), cfg()).blockers


def test_depends_on_label_parsing_and_merging():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", [], depends_on=" b , c ,, "),
            container("a-y-1", "a", "y", [], depends_on="c,d"),
            container("a-z-1", "a", "z", [], depends_on="a"),
            container("a-w-1", "a", "w", []),
        ]
    )
    assert discover_all(client)["a"].declared_depends_on == ["b", "c", "d"]


def test_missing_dependency_is_a_blocker():
    client = FakeClient([container("a-x-1", "a", "x", [], depends_on="ghost")])
    plan = build_plan("a", discover_all(client), NoZFS(), cfg())
    assert plan.blockers == [
        "a declares dasbar.depends_on 'ghost', but no stack named 'ghost' was found"
    ]


def test_missing_dependency_of_unrelated_stack_is_ignored():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", ["/d/a"]),
            container("b-x-1", "b", "x", ["/d/b"], depends_on="ghost"),
        ]
    )
    assert not build_plan("a", discover_all(client), NoZFS(), cfg()).blockers


def test_stopped_stacks_are_still_dependencies():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", [], depends_on="b"),
            container("b-x-1", "b", "x", [], status="exited"),
        ]
    )
    plan = build_plan("a", discover_all(client), NoZFS(), cfg())
    assert plan.group.members == ["a", "b"]
    assert plan.running_containers == ["a-x-1"]
    assert not plan.blockers


def test_compose_depends_on_label_is_parsed_per_service():
    client = FakeClient(
        [
            container(
                "a-web-1", "a", "web", [],
                labels={COMPOSE_DEPENDS_ON_LABEL: "db:service_healthy:false,cache:service_started:true"},
            ),
            container("a-db-1", "a", "db", []),
        ]
    )
    deps = discover_all(client)["a"].service_depends_on
    assert [(d.service, d.condition) for d in deps["web"]] == [
        ("db", "service_healthy"),
        ("cache", "service_started"),
    ]
    assert "db" not in deps


def test_unreadable_compose_depends_on_label_is_a_blocker():
    labels = {COMPOSE_DEPENDS_ON_LABEL: ":::"}
    stacks = discover_all(FakeClient([container("a-web-1", "a", "web", [], labels=labels)]))
    assert any("cannot read" in b for b in build_plan("a", stacks, NoZFS(), cfg()).blockers)


def test_ordering_appears_in_the_rendered_plan():
    client = FakeClient(
        [
            container("app-web-1", "app", "web", ["/d/html"], depends_on="cache",
                      labels={COMPOSE_DEPENDS_ON_LABEL: "db:service_healthy:false"}),
            container("app-db-1", "app", "db", ["/d/db"]),
            container("cache-redis-1", "cache", "redis", ["/d/redis"]),
        ]
    )
    plan = build_plan("app", discover_all(client), NoZFS(), cfg())
    text = render_plan(plan)
    assert not plan.blockers
    assert "Dependency tree:" in text
    assert "services of app:" in text
    assert "1. app [app-web-1, then app-db-1]" in text
    assert "2. cache [cache-redis-1]" in text
    assert "Unpause order" not in text


def test_pause_order_lists_running_containers_only_with_replicas_together():
    client = FakeClient(
        [
            container("a-web-2", "a", "web", [], labels={COMPOSE_DEPENDS_ON_LABEL: "db"}),
            container("a-web-1", "a", "web", [], labels={COMPOSE_DEPENDS_ON_LABEL: "db"}),
            container("a-web-3", "a", "web", [], status="exited"),
            container("a-db-1", "a", "db", []),
            container("b-x-1", "b", "x", [], status="exited", depends_on="a"),
        ]
    )
    plan = build_plan("a", discover_all(client), NoZFS(), cfg())
    text = render_plan(plan)
    assert "1. a [a-web-1 + a-web-2, then a-db-1]" in text
    assert "a-web-3" not in text.split("Pause order")[1]
    assert "2. b" not in text and "b [" not in text.split("Pause order")[1]


def test_dependency_loop_is_a_blocker_not_a_crash():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", [], depends_on="b"),
            container("b-x-1", "b", "x", [], depends_on="a"),
        ]
    )
    plan = build_plan("a", discover_all(client), NoZFS(), cfg())
    assert plan.ordering is None
    assert any("dependency loop between stacks: a -> b -> a" in b for b in plan.blockers)
    assert "Pause order" not in render_plan(plan)


def test_orphaned_journal_on_a_group_member_blocks_the_plan():
    from dasbar.state import Journal

    client = FakeClient([container("app-web-1", "app", "web", ["/d/html"])])
    stacks = discover_all(client)
    orphan = Journal(run_id="abc", target="app", stacks=["app"], containers=["app-web-1"])
    unrelated = Journal(run_id="def", target="x", stacks=["x"], containers=[])
    plan = build_plan("app", stacks, NoZFS(), cfg(), orphans=[orphan, unrelated])
    assert any("run abc" in b and "dasbar recover" in b for b in plan.blockers)
    assert not any("run def" in b for b in plan.blockers)


def test_a_subdirectory_of_another_stacks_dataset_joins_its_group():
    # Snapshotting pool/a also captures b's /pool/a/sub, so b must be paused with a;
    # its subdirectory volume then blocks the backup instead of a restore of a later.
    client = FakeClient(
        [
            container("a-x-1", "a", "x", ["/pool/a"]),
            container("b-x-1", "b", "x", ["/pool/a/sub"]),
        ]
    )
    plan = build_plan("a", discover_all(client), FakeZFS({"/pool/a": "pool/a"}), cfg())
    assert plan.group.members == ["a", "b"]
    assert "share dataset pool/a" in plan.group.links[0]
    assert any("subdirectory of dataset pool/a" in b for b in plan.blockers)


def test_subdirectories_of_different_datasets_stay_separate():
    client = FakeClient(
        [
            container("a-x-1", "a", "x", ["/pool/a"]),
            container("b-x-1", "b", "x", ["/pool/b/sub"]),
        ]
    )
    zfs = FakeZFS({"/pool/a": "pool/a", "/pool/b": "pool/b"})
    assert build_plan("a", discover_all(client), zfs, cfg()).group.members == ["a"]

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from test_dry_run import cfg, container
from test_runner import Backend, Events

from dasbar.backup import BackupInfo, ResticError
from dasbar.discovery import discover_all
from dasbar.docker_ctl import ContainerNotReady, wait_until_ready
from dasbar.manifest import ContainerRecord, Manifest, VolumeRecord
from dasbar.recover import recover_one
from dasbar.restore import (
    LiveContainer,
    RestoreFailed,
    RestoreRefused,
    build_restore_plan,
    mount_points,
    parse_time,
    render_restore_plan,
    resolve_backups,
    run_restore,
    select_backup,
)
from dasbar.state import (
    OPERATION_RESTORE,
    PHASE_RESTORED,
    PHASE_RESTORING,
    JournalStore,
    OrphanedOperation,
)

# ---- fixtures ---------------------------------------------------------------

# app depends on cache; sibling shares cache's dataset (one group of three).
LAYOUT = {
    "/d/html": "tank/html",
    "/d/redis": "tank/redis",
}
GROUP = ["app", "cache", "sibling"]


def raw_containers(**status):
    return [
        container("app-web-1", "app", "web", ["/d/html"], depends_on="cache",
                  status=status.get("app-web-1", "running")),
        container("cache-redis-1", "cache", "redis", ["/d/redis"],
                  status=status.get("cache-redis-1", "running")),
        container("sibling-reader-1", "sibling", "reader", ["/d/redis"],
                  status=status.get("sibling-reader-1", "running")),
    ]


def manifest(stack, volumes, containers, group_id="grp1"):
    return Manifest(
        stack=stack,
        created_at="2026-11-01T10:00:00+00:00",
        group_id=group_id,
        group_members=GROUP,
        zfs_snapshot_tag="dasbar-app-x",
        zfs_snapshots=[],
        volumes=[
            VolumeRecord(
                container=c, service=c.split("-")[1], type="bind", source=src,
                destination="/data", dataset=ds, staged_path=f"/run/dasbar/{stack}/{ds.replace('/', '--')}",
            )
            for c, src, ds in volumes
        ],
        containers=[
            ContainerRecord(name=c, service=c.split("-")[1], image="img:1", image_id="sha256:i",
                            was_running=True)
            for c in containers
        ],
    )


MANIFESTS = {
    "app": manifest("app", [("app-web-1", "/d/html", "tank/html")], ["app-web-1"]),
    "cache": manifest("cache", [("cache-redis-1", "/d/redis", "tank/redis")], ["cache-redis-1"]),
    "sibling": manifest("sibling", [("sibling-reader-1", "/d/redis", "tank/redis")], ["sibling-reader-1"]),
}
IDS = {"app": "aaaa1111", "cache": "cccc2222", "sibling": "ssss3333"}


class FakeRestic:
    """Duck-typed Restic: one group backup of all three stacks, plus an older one of app."""

    def __init__(self, missing=(), fail_restore=None):
        self.missing, self.fail_restore = set(missing), fail_restore
        self.restored: list[tuple[str, str, str]] = []
        self.events = None

    def snapshots(self, stack=None):
        found = [
            {"id": IDS[s], "time": "2026-11-01T10:00:00.123456789Z",
             "tags": [f"stack:{s}", "group:grp1", "zfs:dasbar-app-x"], "paths": []}
            for s in GROUP if s not in self.missing
        ]
        found.append({"id": "0ld00000", "time": "2026-10-01T10:00:00Z",
                      "tags": ["stack:app", "group:grp0"], "paths": []})
        return [f for f in found if stack is None or f"stack:{stack}" in f["tags"]]

    def dump(self, snapshot_id, path):
        stack = next(s for s, i in IDS.items() if i == snapshot_id)
        assert path.endswith(f"/.manifests/{stack}/dasbar-manifest.json")
        return MANIFESTS[stack].model_dump_json().encode()

    def restore(self, snapshot_id, path, target):
        if self.events is not None:
            self.events.append(("restore", target))
        if self.fail_restore == target:
            raise ResticError("disk full")
        self.restored.append((snapshot_id, path, target))
        return {"message_type": "summary", "files_restored": 3}


class Box:
    def __init__(self, name, events, status, health=None, fail=None):
        self.name, self.events, self.status = name, events, status
        self.health, self.fail = health, fail
        self.attrs = {"Image": "sha256:i", "State": {}}

    def reload(self):
        self.attrs["State"] = {"Health": {"Status": self.health}} if self.health else {}

    def stop(self, timeout=10):
        if self.fail == "stop":
            raise RuntimeError("cannot stop")
        self.status = "exited"
        self.events.append(("stop", self.name))

    def start(self):
        if self.fail == "start":
            raise RuntimeError("cannot start")
        self.status = "running"
        self.events.append(("start", self.name))


class Docker:
    def __init__(self, raw, events, **box_kw):
        self.raw = raw
        self.boxes = {
            c.name: Box(c.name, events, c.status, **box_kw.get(c.name, {})) for c in raw
        }
        for c in raw:
            c.attrs["Image"] = "sha256:i"
        self.containers = SimpleNamespace(list=lambda **kw: raw, get=self.boxes.__getitem__)


MOUNTINFO = (
    "36 25 0:32 / /d/html rw - zfs tank/html rw\n"
    "37 25 0:33 / /d/redis rw - zfs tank/redis rw\n"
)


def plan_for(tmp_path, restic=None, raw=None, mountinfo=MOUNTINFO, orphans=(), backend=None,
             events=None, **box_kw):
    events = Events() if events is None else events
    restic = restic or FakeRestic()
    restic.events = events
    client = Docker(raw or raw_containers(), events, **box_kw)
    backend = backend or Backend(events, LAYOUT)
    members, problems = resolve_backups(restic, "app")
    live = {c.name: LiveContainer(c.status, c.attrs["Image"]) for c in client.raw}
    plan = build_restore_plan(
        "app", members, problems, discover_all(client), live, backend, cfg(), orphans, mountinfo,
        now=datetime(2026, 11, 16, tzinfo=timezone.utc),
    )
    store = JournalStore(tmp_path / "state")

    def no_wait_start(client, ordering, stacks, timeout):
        from dasbar.docker_ctl import start_in_order

        return start_in_order(client, ordering, stacks, timeout=timeout, sleep=lambda _: None)

    kw = dict(client=client, backend=backend, restic=restic, store=store, start=no_wait_start)
    return plan, kw, events


# ---- choosing the backup ---------------------------------------------------


def info(id, time, stack="app"):
    return BackupInfo(id, time, stack, None, None, [])


def test_parse_time_handles_restic_nanoseconds_z_and_naive_input():
    assert parse_time("2026-11-01T10:00:00.123456789Z") == datetime(
        2026, 11, 1, 10, 0, 0, 123456, tzinfo=timezone.utc
    )
    assert parse_time("2026-11-01 10:00").tzinfo == timezone.utc
    assert parse_time("2026-11-01T06:00:00-04:00") == parse_time("2026-11-01T10:00Z")


def test_select_backup_newest_by_prefix_and_at():
    found = [info("aaa1", "2026-11-02T00:00:00Z"), info("aab2", "2026-11-01T00:00:00Z"),
             info("zzz9", "2026-11-03T00:00:00Z", stack="other")]
    assert select_backup(found, "app").snapshot_id == "aaa1"
    assert select_backup(found, "app", snapshot="aab").snapshot_id == "aab2"
    assert select_backup(found, "app", at=parse_time("2026-11-01T12:00")).snapshot_id == "aab2"
    with pytest.raises(RestoreRefused, match="matches 2"):
        select_backup(found, "app", snapshot="aa")
    with pytest.raises(RestoreRefused, match="earliest"):
        select_backup(found, "app", at=parse_time("2026-10-01"))
    with pytest.raises(RestoreRefused, match="no backups"):
        select_backup(found, "missing")


def test_resolve_backups_pulls_in_the_whole_group_from_the_same_run():
    members, problems = resolve_backups(FakeRestic(), "app")
    assert [m.stack for m in members] == GROUP and problems == []
    assert {m.info.snapshot_id for m in members} == set(IDS.values())

    members, problems = resolve_backups(FakeRestic(missing={"sibling"}), "app")
    assert [m.stack for m in members] == ["app", "cache"]
    assert "sibling" in problems[0] and "one instant" in problems[0]


# ---- the plan ---------------------------------------------------------------


def test_plan_restores_each_dataset_once_and_orders_stop_and_start(tmp_path):
    plan, _, _ = plan_for(tmp_path)
    assert plan.blockers == []
    assert [(d.dataset, d.stacks) for d in plan.datasets] == [
        ("tank/html", ["app"]), ("tank/redis", ["cache", "sibling"])
    ]
    assert plan.safety_tag == "dasbar-pre-restore-app-20261116T000000Z"
    text = render_restore_plan(plan, dry_run=True, timeout=300)
    assert "dry run" in text and "tank/redis@dasbar-pre-restore-app-" in text
    stop = text.split("Stop order")[1].split("Start order")[0]
    assert stop.index("app-web-1") < stop.index("cache-redis-1")  # dependents first


def test_plan_blocks_on_anything_that_would_make_the_restore_unsafe(tmp_path):
    raw = raw_containers(**{"cache-redis-1": "paused"})
    raw.append(container("other-x-1", "other", "x", ["/d/html/sub"]))
    nested = MOUNTINFO + "40 36 0:40 / /d/html/child rw - zfs tank/html/child rw\n"
    plan, _, _ = plan_for(tmp_path, restic=FakeRestic(missing={"sibling"}), raw=raw, mountinfo=nested)
    text = "\n".join(plan.blockers)
    assert "cache-redis-1 is paused" in text
    assert "other is not part of this backup" in text
    assert "/d/html/child is mounted inside /d/html" in text
    assert "sibling was backed up together" in text


def test_plan_blocks_a_dataset_the_container_cannot_see_and_a_missing_stack(tmp_path):
    raw = [c for c in raw_containers() if c.name != "sibling-reader-1"]
    plan, _, _ = plan_for(tmp_path, raw=raw, mountinfo=MOUNTINFO.splitlines()[0])
    text = "\n".join(plan.blockers)
    assert "/d/redis is not mounted inside the dasbar container" in text
    assert "sibling has no containers on this host" in text


def test_plan_warns_about_a_changed_image_and_ignores_zfs_automounts(tmp_path):
    automount = MOUNTINFO + "50 36 0:50 / /d/html/.zfs/snapshot/s1 ro - zfs tank/html@s1 ro\n"
    plan, kw, _ = plan_for(tmp_path, mountinfo=automount)
    assert plan.blockers == []
    live = {"app-web-1": LiveContainer("running", "sha256:new")}
    members, problems = resolve_backups(FakeRestic(), "app")
    plan = build_restore_plan("app", members, problems, discover_all(kw["client"]), live,
                              kw["backend"], cfg(), mountinfo=MOUNTINFO)
    assert any("different image" in w for w in plan.warnings)


def test_mount_points_unescape_spaces():
    assert mount_points(r"1 2 0:1 / /mnt/my\040pool rw - zfs p rw") == ["/mnt/my pool"]


# ---- the run ----------------------------------------------------------------


def test_restore_stops_snapshots_restores_and_starts_in_order(tmp_path):
    plan, kw, events = plan_for(tmp_path)
    outcome = run_restore(plan, **kw)

    assert outcome.ok and outcome.started == sorted(plan.containers)
    kinds = [e[0] for e in events]
    assert kinds == ["stop"] * 3 + ["snapshot", "restore", "restore"] + ["start"] * 3
    assert events[0] == ("stop", "app-web-1")  # dependents first
    assert events[-1] == ("start", "app-web-1")  # dependencies first
    assert ("snapshot", ("tank/html", "tank/redis"), plan.safety_tag) in events
    assert kw["restic"].restored == [
        ("aaaa1111", "/run/dasbar/app/tank--html", "/d/html"),
        ("cccc2222", "/run/dasbar/cache/tank--redis", "/d/redis"),
    ]
    assert kw["store"].orphans() == []
    assert ("destroy", ("tank/html", "tank/redis"), plan.safety_tag) not in events  # kept for undo


def test_stopped_containers_stay_stopped(tmp_path):
    plan, kw, events = plan_for(tmp_path, raw=raw_containers(**{"sibling-reader-1": "exited"}))
    run_restore(plan, **kw)
    assert ("stop", "sibling-reader-1") not in events and ("start", "sibling-reader-1") not in events


def test_a_failed_dataset_rolls_everything_back_and_starts_the_stacks(tmp_path):
    plan, kw, events = plan_for(tmp_path, restic=FakeRestic(fail_restore="/d/redis"))
    with pytest.raises(RestoreFailed, match="rolled back"):
        run_restore(plan, **kw)
    kinds = [e[0] for e in events]
    assert kinds.index("rollback") < kinds.index("destroy") < kinds.index("start")
    assert kinds.count("start") == 3
    assert kw["store"].orphans() == []


def test_a_failed_rollback_keeps_the_stacks_stopped_and_the_journal(tmp_path):
    events = Events()
    backend = Backend(events, LAYOUT, fail_rollback=True)
    plan, kw, events = plan_for(tmp_path, restic=FakeRestic(fail_restore="/d/redis"),
                                backend=backend, events=events)
    with pytest.raises(RestoreFailed, match="dasbar recover"):
        run_restore(plan, **kw)
    assert "start" not in [e[0] for e in events]
    (journal,) = kw["store"].orphans()
    assert journal.operation == OPERATION_RESTORE and journal.phase == PHASE_RESTORING


def test_a_stop_failure_changes_nothing(tmp_path):
    plan, kw, events = plan_for(tmp_path, **{"cache-redis-1": {"fail": "stop"}})
    with pytest.raises(RestoreFailed, match="nothing was restored"):
        run_restore(plan, **kw)
    assert "snapshot" not in [e[0] for e in events] and kw["store"].orphans() == []


def test_a_container_that_will_not_start_is_reported_and_its_dependents_skipped(tmp_path):
    raw = raw_containers()
    raw.append(container("cache-web-1", "cache", "web", [], depends_on=None,
                         labels={"com.docker.compose.depends_on": "redis:service_started:false"}))
    plan, kw, _ = plan_for(tmp_path, raw=raw, **{"cache-redis-1": {"fail": "start"}})
    outcome = run_restore(plan, **kw)
    assert not outcome.ok
    assert "cache-redis-1" in outcome.start_failures
    assert outcome.not_started == ["cache-web-1"]  # its dependency never came up
    assert "app-web-1" in outcome.started  # other stacks carry on
    assert kw["store"].orphans() == []  # the data was restored


def test_restore_refuses_while_an_earlier_operation_is_unfinished(tmp_path):
    plan, kw, events = plan_for(tmp_path)
    kw["store"].start("cache", ["cache"], [])
    with pytest.raises(OrphanedOperation):
        run_restore(plan, **kw)
    assert events == []


# ---- readiness ----------------------------------------------------------------


def test_wait_until_ready_follows_the_healthcheck():
    box = Box("c", [], "running", health="starting")
    ticks = iter(range(100))
    with pytest.raises(ContainerNotReady, match="health starting"):
        wait_until_ready(box, 5, clock=lambda: next(ticks), sleep=lambda _: None)
    box.health = "unhealthy"
    with pytest.raises(ContainerNotReady, match="unhealthy"):
        wait_until_ready(box, 5, sleep=lambda _: None)
    box.health, box.status = None, "exited"
    with pytest.raises(ContainerNotReady, match="exited"):
        wait_until_ready(box, 5, sleep=lambda _: None)
    box.status, box.health = "running", "healthy"
    wait_until_ready(box, 5, sleep=lambda _: None)


# ---- recovering an interrupted restore ---------------------------------------------------


def restore_journal(store, phase):
    journal = store.start("app", ["app"], ["app-web-1"], ["tank/html"], operation=OPERATION_RESTORE)
    store.update(journal, snapshot_tag="safe1", phase=phase)
    return journal


def test_recover_rolls_back_a_half_done_restore_then_starts_and_cleans_up(tmp_path):
    events = Events()
    client = Docker([container("app-web-1", "app", "web", ["/d/html"], status="exited")], events)
    backend = Backend(events, {})
    backend.existing = {"tank/html@safe1"}
    store = JournalStore(tmp_path)
    report = recover_one(restore_journal(store, PHASE_RESTORING), store, client, backend)
    assert report.ok and report.rolled_back == ["tank/html"] and report.started == ["app-web-1"]
    assert report.snapshot_destroyed == ["tank/html"]
    assert [e[0] for e in events] == ["rollback", "start", "destroy"]
    assert store.orphans() == []


def test_recover_finishes_a_complete_restore_and_keeps_its_safety_snapshot(tmp_path):
    events = Events()
    client = Docker([container("app-web-1", "app", "web", ["/d/html"], status="exited")], events)
    store = JournalStore(tmp_path)
    report = recover_one(restore_journal(store, PHASE_RESTORED), store, client, Backend(events, {}))
    assert report.ok and report.kept_snapshot == "safe1"
    assert [e[0] for e in events] == ["start"]


def test_recover_does_not_start_containers_on_data_it_could_not_roll_back(tmp_path):
    events = Events()
    client = Docker([container("app-web-1", "app", "web", ["/d/html"], status="exited")], events)
    store = JournalStore(tmp_path)
    backend = Backend(events, {}, fail_rollback=True)
    report = recover_one(restore_journal(store, PHASE_RESTORING), store, client, backend)
    assert not report.ok and "start" not in [e[0] for e in events]
    assert len(store.orphans()) == 1


def test_a_member_backed_up_without_datasets_is_stopped_and_started_with_the_group(
    tmp_path, monkeypatch
):
    # sibling has no volumes of its own: its backup holds only its manifest.
    monkeypatch.setitem(MANIFESTS, "sibling", manifest("sibling", [], ["sibling-reader-1"]))
    raw = raw_containers()
    raw[2] = container("sibling-reader-1", "sibling", "reader", [], depends_on="cache")
    plan, kw, events = plan_for(tmp_path, raw=raw)
    assert plan.blockers == [] and plan.member_names == GROUP
    assert [(d.dataset, d.stacks) for d in plan.datasets] == [
        ("tank/html", ["app"]), ("tank/redis", ["cache"])
    ]

    outcome = run_restore(plan, **kw)
    assert outcome.ok and "sibling-reader-1" in outcome.started
    assert ("stop", "sibling-reader-1") in events

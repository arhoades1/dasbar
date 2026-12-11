import json
import sys
from types import SimpleNamespace

import pytest
from test_backup import SUMMARY, fake_restic
from test_dry_run import cfg, container

from dasbar.backup import Restic
from dasbar.config import RepoConfig
from dasbar.discovery import discover_all
from dasbar.plan import build_plan
from dasbar.recover import recover_one
from dasbar.runner import BackupRefused, run_backup
from dasbar.snapshot import DatasetMatch, SnapshotBackend
from dasbar.staging import StagingError, staged_snapshots
from dasbar.state import PHASE_SNAPSHOTTED, JournalStore, OrphanedOperation


class Events(list):
    pass


class Backend(SnapshotBackend):
    """ZFS stand-in recording what was asked of it."""

    def __init__(self, events, datasets, fail_snapshot=False, fail_destroy=False, fail_rollback=False):
        self.events, self.datasets = events, datasets  # datasets: {mountpoint: name}
        self.fail_snapshot, self.fail_destroy = fail_snapshot, fail_destroy
        self.fail_rollback = fail_rollback
        self.existing: set[str] = set()

    def is_available(self):
        return True

    def find_dataset(self, path):
        for mp, name in self.datasets.items():
            if path == mp or path.startswith(mp + "/"):
                return DatasetMatch(name, mp, path == mp)
        return None

    def snapshot(self, datasets, tag):
        self.events.append(("snapshot", tuple(datasets), tag))
        if self.fail_snapshot:
            raise RuntimeError("zfs exploded")
        self.existing |= {f"{d}@{tag}" for d in datasets}

    def destroy(self, datasets, tag):
        self.events.append(("destroy", tuple(datasets), tag))
        if self.fail_destroy:
            raise RuntimeError("busy")
        gone = [d for d in datasets if f"{d}@{tag}" in self.existing]
        self.existing -= {f"{d}@{tag}" for d in datasets}
        return gone

    def rollback(self, datasets, tag):
        self.events.append(("rollback", tuple(datasets), tag))
        if self.fail_rollback:
            raise RuntimeError("newer snapshot exists")

    def resolve_path(self, match, tag):
        return f"{match.mountpoint}/.zfs/snapshot/{tag}"


class Box:
    def __init__(self, name, events, status):
        self.name, self.events, self.status = name, events, status
        self.attrs = {"Image": "sha256:i", "Config": {"Image": "img:1", "Labels": {}}}

    def reload(self):
        pass

    def pause(self):
        self.status = "paused"
        self.events.append(("pause", self.name))

    def unpause(self):
        self.status = "running"
        self.events.append(("unpause", self.name))


class Docker:
    def __init__(self, raw, events):
        self.raw = raw
        self.boxes = {c.name: Box(c.name, events, c.status) for c in raw}
        self.containers = SimpleNamespace(list=lambda **kw: raw, get=self.boxes.__getitem__)


def world(tmp_path, restic_behaviour=None, **backend_kw):
    events = Events()
    raw = [
        container("app-web-1", "app", "web", ["/d/html"], depends_on="cache"),
        container("cache-redis-1", "cache", "redis", ["/d/redis"]),
    ]
    client = Docker(raw, events)
    backend = Backend(events, {"/d/html": "tank/html", "/d/redis": "tank/redis"}, **backend_kw)
    binary, calls = fake_restic(
        tmp_path,
        restic_behaviour
        or {"cat": (0, ["{}"], ""), "backup": (0, [SUMMARY], ""), "forget": (0, ["[]"], ""),
            "init": (0, [], "")},
    )
    restic = Restic(RepoConfig(location="/repo", password_file="/pw"), binary=binary, environ={})
    store = JournalStore(tmp_path / "state")
    config = cfg()
    stacks = discover_all(client)
    plan = build_plan("app", stacks, backend, config)
    mounts = []
    kwargs = dict(
        client=client, backend=backend, restic=restic, store=store, config=config,
        stage_run=lambda cmd: mounts.append(cmd), staging_root=tmp_path / "run", log=lambda _: None,
    )
    return plan, kwargs, events, calls, mounts, store


def kinds(events):
    return [e[0] for e in events]


def test_full_run_orders_everything_and_cleans_up(tmp_path):
    plan, kw, events, calls, mounts, store = world(tmp_path)
    outcome = run_backup(plan, **kw)

    assert outcome.ok and set(outcome.results) == {"app", "cache"}
    seq = kinds(events)
    assert seq[:2] == ["pause", "pause"]
    assert seq.index("snapshot") == 2  # after every pause, before any unpause
    assert seq[3:5] == ["unpause", "unpause"]
    assert ("snapshot", ("tank/html", "tank/redis"), plan.tag) in events
    assert seq[-1] == "destroy"  # the snapshot is destroyed last
    assert events[0] == ("pause", "app-web-1")  # dependents first
    assert store.orphans() == []  # journal cleared

    backups = [c for c in calls() if c["argv"][0] == "backup"]
    assert len(backups) == 2
    for call in backups:
        assert f"zfs:{plan.tag}" in call["argv"]
        assert any(t.startswith("group:") for t in call["argv"])
    stacks_tagged = {a for c in backups for a in c["argv"] if a.startswith("stack:")}
    assert stacks_tagged == {"stack:app", "stack:cache"}
    # restic reads the stable staging path, never the changing .zfs path
    assert all(str(tmp_path / "run") in c["argv"][-1] for c in backups)
    assert [c["argv"][0] for c in calls()].count("forget") == 2
    # snapshot mounted read-only, then unmounted
    assert ["mount", "--bind", f"/d/html/.zfs/snapshot/{plan.tag}",  str(tmp_path / "run/app/tank--html")] in mounts
    assert any(cmd[0] == "umount" for cmd in mounts)


def test_snapshot_failure_resumes_everything_and_clears_journal(tmp_path):
    plan, kw, events, calls, mounts, store = world(tmp_path, fail_snapshot=True)
    with pytest.raises(RuntimeError, match="zfs exploded"):
        run_backup(plan, **kw)
    assert kw["client"].boxes["app-web-1"].status == "running"
    assert kw["client"].boxes["cache-redis-1"].status == "running"
    assert store.orphans() == []
    assert not any(c["argv"][0] == "backup" for c in calls())


def test_one_stack_failing_does_not_stop_the_others_and_snapshot_is_still_destroyed(tmp_path):
    # the fake restic keys on subcommand only, so every backup fails; both must be attempted
    plan, kw, events, calls, mounts, store = world(
        tmp_path,
        {"cat": (0, ["{}"], ""), "backup": (1, [], "Fatal: disk full"), "forget": (0, [], "")},
    )
    outcome = run_backup(plan, **kw)
    assert not outcome.ok and set(outcome.failures) == {"app", "cache"}
    assert "disk full" in outcome.failures["app"]
    assert kinds(events)[-1] == "destroy"
    assert not any(c["argv"][0] == "forget" for c in calls())  # no pruning after a failed backup
    assert store.orphans() == []


def test_destroy_failure_keeps_the_journal_for_recover(tmp_path):
    plan, kw, events, calls, mounts, store = world(tmp_path, fail_destroy=True)
    outcome = run_backup(plan, **kw)
    assert outcome.ok and any("dasbar recover" in w for w in outcome.warnings)
    (left,) = store.orphans()
    assert left.snapshot_tag == plan.tag and left.phase == "unpaused"


def test_refuses_without_a_repo_unless_asked_to_init(tmp_path):
    behaviour = {"cat": (10, [], "no repo"), "init": (0, [], ""), "backup": (0, [SUMMARY], ""),
                 "forget": (0, [], "")}
    plan, kw, events, calls, mounts, store = world(tmp_path, behaviour)
    with pytest.raises(BackupRefused, match="--init-repo"):
        run_backup(plan, **kw)
    assert events == [] and store.orphans() == []  # nothing was paused
    outcome = run_backup(plan, init_repo=True, **kw)
    assert outcome.ok
    assert "init" in [c["argv"][0] for c in calls()]


def test_refuses_with_blockers_or_an_orphaned_journal(tmp_path):
    plan, kw, events, calls, mounts, store = world(tmp_path)
    plan.blockers.append("something is wrong")
    with pytest.raises(BackupRefused, match="something is wrong"):
        run_backup(plan, **kw)
    plan.blockers.clear()
    store.start("app", ["cache"], [])
    with pytest.raises(OrphanedOperation):
        run_backup(plan, **kw)
    assert events == []


def test_recover_resumes_containers_destroys_snapshot_and_clears_journal(tmp_path):
    events = Events()
    client = Docker(
        [container("app-web-1", "app", "web", ["/d/html"], status="paused"),
         container("cache-redis-1", "cache", "redis", ["/d/redis"], status="running")],
        events,
    )
    backend = Backend(events, {})
    backend.existing = {"tank/html@snap1"}
    store = JournalStore(tmp_path)
    journal = store.start("app", ["app", "cache"], ["app-web-1", "cache-redis-1"], ["tank/html", "tank/redis"])
    store.update(journal, snapshot_tag="snap1", phase=PHASE_SNAPSHOTTED)

    report = recover_one(journal, store, client, backend)
    assert report.ok and report.unpaused == ["app-web-1"]  # the running one is left alone
    assert report.snapshot_destroyed == ["tank/html"]  # only the one that exists
    assert store.orphans() == []


def test_recover_keeps_the_journal_when_something_fails(tmp_path):
    events = Events()
    client = Docker([container("app-web-1", "app", "web", ["/d/html"], status="paused")], events)
    backend = Backend(events, {}, fail_destroy=True)
    store = JournalStore(tmp_path)
    journal = store.start("app", ["app"], ["app-web-1"], ["tank/html"])
    store.update(journal, snapshot_tag="snap1")
    report = recover_one(journal, store, client, backend)
    assert not report.ok and len(store.orphans()) == 1
    assert client.boxes["app-web-1"].status == "running"  # still resumed


def test_staging_mounts_read_only_and_always_unmounts(tmp_path):
    calls = []
    with staged_snapshots("app", {"tank/a": "/a/.zfs/snapshot/t"}, root=tmp_path, run=calls.append) as paths:
        assert paths == [str(tmp_path / "app" / "tank--a")]
        assert calls[0][:2] == ["mount", "--bind"] and "ro" in calls[1][2]
    assert calls[-1][0] == "umount"

    calls.clear()
    with pytest.raises(ValueError):
        with staged_snapshots("app", {"tank/a": "/s"}, root=tmp_path, run=calls.append):
            raise ValueError
    assert calls[-1][0] == "umount"


def test_staging_unmounts_what_it_mounted_when_a_later_mount_fails(tmp_path):
    calls = []

    def run(cmd):
        calls.append(cmd)
        if cmd[0] == "mount" and cmd[2].endswith("/b"):
            raise StagingError("no permission")

    with pytest.raises(StagingError, match="no permission"):
        with staged_snapshots("app", {"tank/a": "/a", "tank/b": "/b"}, root=tmp_path, run=run):
            pytest.fail("body must not run")
    assert [c[0] for c in calls].count("umount") == 1


def test_manifest_travels_in_the_snapshot_and_describes_the_stack(tmp_path):
    from dasbar.manifest import MANIFEST_NAME, build_manifest, parse_manifest

    plan, kw, events, calls, mounts, store = world(tmp_path)
    for name, box in kw["client"].boxes.items():
        box.attrs = {
            "Image": "sha256:img",
            "Config": {
                "Image": "nginx:1",
                "Env": ["PW=secret"],
                "Labels": {
                    "com.docker.compose.project.config_files": "/srv/app/compose.yml",
                    "com.docker.compose.project.working_dir": "/srv/app",
                },
            },
        }
    kw["client"].images = SimpleNamespace(
        get=lambda i: SimpleNamespace(attrs={"RepoDigests": ["nginx@sha256:abc"]})
    )
    def read_file(path):
        from dasbar.manifest import FileRecord

        return FileRecord(path=path, readable=True, sha256="x", content=f"contents of {path}")

    manifest = build_manifest(
        "app", plan, kw["client"], "grp1", tmp_path / "run", read_file=read_file
    )
    assert manifest.group_id == "grp1" and manifest.group_members == ["app", "cache"]
    assert manifest.zfs_snapshots == [f"tank/html@{plan.tag}"]
    (vol,) = manifest.volumes
    assert vol.source == "/d/html" and vol.staged_path == str(tmp_path / "run/app/tank--html")
    (c,) = manifest.containers
    assert c.image == "nginx:1" and c.repo_digests == ["nginx@sha256:abc"]
    assert c.inspect["Config"]["Env"] == ["PW=secret"]
    assert [f.path for f in manifest.compose_files] == ["/srv/app/compose.yml", "/srv/app/.env"]
    assert manifest.compose_files[0].content == "contents of /srv/app/compose.yml"
    assert parse_manifest(manifest.model_dump_json()) == manifest
    with pytest.raises(ValueError, match="schema version"):
        parse_manifest('{"schema_version": 99}')

    # and the run itself hands restic the sidecar alongside the data
    run_backup(plan, **kw)
    backups = [c for c in calls() if c["argv"][0] == "backup"]
    assert all(c["argv"][-1].endswith(MANIFEST_NAME) for c in backups)
    assert not list((tmp_path / "run").rglob(MANIFEST_NAME))  # removed afterwards


def test_a_member_without_datasets_still_records_its_manifest(tmp_path):
    # Without its own restic snapshot, a restore could not find this member of the group.
    plan, kw, events, calls, mounts, store = world(tmp_path)
    raw = [
        container("app-web-1", "app", "web", ["/d/html"], depends_on="cache"),
        container("cache-redis-1", "cache", "redis", []),
    ]
    kw["client"] = Docker(raw, events)
    plan = build_plan("app", discover_all(kw["client"]), kw["backend"], kw["config"])
    assert plan.group.members == ["app", "cache"] and not plan.blockers

    outcome = run_backup(plan, **kw)
    assert outcome.ok and set(outcome.results) == {"app", "cache"}
    (cache_call,) = [c for c in calls() if c["argv"][0] == "backup" and "stack:cache" in c["argv"]]
    assert cache_call["argv"][-1].endswith("/.manifests/cache/dasbar-manifest.json")
    assert not any(str(tmp_path / "run/cache/") in " ".join(cmd) for cmd in mounts)

import threading
from types import SimpleNamespace

import pytest

from dasbar.docker_ctl import UnpauseError, paused_stack
from dasbar.graph import build_group_ordering
from dasbar.models import ContainerInfo, ServiceDependency, StackDescriptor
from dasbar.state import (
    PHASE_PAUSING,
    PHASE_UNPAUSED,
    JournalError,
    JournalStore,
    OrphanedOperation,
)


class FakeContainer:
    def __init__(self, name, log, status="running", fail_pause=False, fail_unpause=False):
        self.name, self.log, self.status = name, log, status
        self.fail_pause, self.fail_unpause = fail_pause, fail_unpause

    def reload(self):
        pass

    def pause(self):
        if self.fail_pause:
            raise RuntimeError("boom")
        self.status = "paused"
        self.log.append(("pause", self.name))

    def unpause(self):
        if self.fail_unpause:
            raise RuntimeError("stuck")
        self.status = "running"
        self.log.append(("unpause", self.name))


class FakeClient:
    def __init__(self, containers):
        self.by_name = {c.name: c for c in containers}
        self.containers = SimpleNamespace(get=self.by_name.__getitem__)


def stack(name, services, depends_on=(), service_deps=None, stopped=()):
    return StackDescriptor(
        name=name,
        containers=[
            ContainerInfo(name=f"{name}-{s}", service=s, running=s not in stopped) for s in services
        ],
        declared_depends_on=list(depends_on),
        service_depends_on={
            svc: [ServiceDependency(service=d) for d in deps]
            for svc, deps in (service_deps or {}).items()
        },
        enabled=True,
    )


def setup(tmp_path, stacks, fail_pause=(), fail_unpause=(), statuses=None):
    stacks = {s.name: s for s in stacks}
    log = []
    containers = [
        FakeContainer(
            c.name,
            log,
            status=(statuses or {}).get(c.name, "running" if c.running else "exited"),
            fail_pause=c.name in fail_pause,
            fail_unpause=c.name in fail_unpause,
        )
        for s in stacks.values()
        for c in s.containers
    ]
    store = JournalStore(tmp_path / "state")
    journal = store.start(
        "app", stacks, [c.name for s in stacks.values() for c in s.containers if c.running]
    )
    ordering = build_group_ordering(list(stacks), stacks)
    return FakeClient(containers), ordering, stacks, store, journal, log


def position(log, action, name):
    return log.index((action, name))


def test_pause_dependents_first_and_unpause_dependencies_first(tmp_path):
    client, ordering, stacks, store, journal, log = setup(
        tmp_path,
        [
            stack("app", ["web", "db"], depends_on=["cache"], service_deps={"web": ["db"]}),
            stack("cache", ["redis"]),
            stack("sib", ["reader"]),
        ],
    )
    with paused_stack(client, ordering, stacks, store, journal) as handle:
        assert {c.status for c in client.by_name.values()} == {"paused"}
        assert handle.containers[0] == "app-web"
    pauses = lambda n: position(log, "pause", n)
    unpauses = lambda n: position(log, "unpause", n)
    assert pauses("app-web") < pauses("app-db") < pauses("cache-redis")
    assert unpauses("cache-redis") < unpauses("app-db") < unpauses("app-web")
    assert all(c.status == "running" for c in client.by_name.values())
    assert store.orphans()[0].phase == PHASE_UNPAUSED


def test_exception_in_body_still_unpauses_everything(tmp_path):
    client, ordering, stacks, store, journal, log = setup(
        tmp_path, [stack("app", ["web"], depends_on=["cache"]), stack("cache", ["redis"])]
    )
    with pytest.raises(ValueError):
        with paused_stack(client, ordering, stacks, store, journal):
            raise ValueError("snapshot failed")
    assert all(c.status == "running" for c in client.by_name.values())


def test_failed_pause_resumes_what_was_already_paused(tmp_path):
    client, ordering, stacks, store, journal, log = setup(
        tmp_path,
        [stack("app", ["web"], depends_on=["cache"]), stack("cache", ["redis"])],
        fail_pause={"cache-redis"},
    )
    with pytest.raises(RuntimeError, match="could not pause cache-redis"):
        with paused_stack(client, ordering, stacks, store, journal):
            pytest.fail("body must not run")
    assert client.by_name["app-web"].status == "running"
    assert ("unpause", "app-web") in log


def test_stopped_and_foreign_paused_containers_are_left_alone(tmp_path):
    client, ordering, stacks, store, journal, log = setup(
        tmp_path,
        [stack("app", ["web", "job", "held"], stopped={"job"})],
        statuses={"app-held": "paused"},
    )
    # a container someone else paused is not "running", so it is not ours to touch
    stacks["app"].containers[2].running = False
    with paused_stack(client, ordering, stacks, store, journal):
        pass
    assert ("pause", "app-job") not in log
    assert ("unpause", "app-held") not in log
    assert client.by_name["app-held"].status == "paused"


def test_unpause_failure_is_reported_and_keeps_the_journal_phase(tmp_path):
    client, ordering, stacks, store, journal, log = setup(
        tmp_path,
        [stack("app", ["web", "db"], service_deps={"web": ["db"]})],
        fail_unpause={"app-db"},
    )
    with pytest.raises(UnpauseError, match="app-db"):
        with paused_stack(client, ordering, stacks, store, journal):
            pass
    assert client.by_name["app-web"].status == "running"  # others still resumed
    assert store.orphans()[0].phase == PHASE_PAUSING


def test_timing_uses_the_clock(tmp_path):
    ticks = iter(range(0, 100))
    client, ordering, stacks, store, journal, log = setup(tmp_path, [stack("app", ["web"])])
    lock = threading.Lock()

    def clock():
        with lock:
            return float(next(ticks))

    with paused_stack(client, ordering, stacks, store, journal, clock=clock) as handle:
        pass
    t = handle.timing
    assert t.window == t.pause_phase + t.held + t.unpause_phase
    assert set(t.per_container) == {"app-web"}
    assert t.per_container["app-web"] > 0


def test_journal_roundtrip_and_orphan_blocks_only_its_stacks(tmp_path):
    store = JournalStore(tmp_path / "state")
    journal = store.start("app", ["app", "cache"], ["app-web"], ["tank/a"])
    # simulate a killed process: never deleted, a new store instance finds it
    found = JournalStore(tmp_path / "state").orphans()
    assert [j.run_id for j in found] == [journal.run_id]
    assert found[0].containers == ["app-web"]
    with pytest.raises(OrphanedOperation, match="dasbar recover"):
        store.ensure_clear(["cache", "other"])
    store.ensure_clear(["unrelated"])
    store.delete(journal)
    assert store.orphans() == []
    store.ensure_clear(["cache"])


def test_unreadable_journal_is_an_error_not_ignored(tmp_path):
    store = JournalStore(tmp_path)
    (tmp_path / "bad.json").write_text("{not json")
    with pytest.raises(JournalError, match="bad.json"):
        store.orphans()

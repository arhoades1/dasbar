"""Pausing and resuming a backup group's containers, in dependency order.

`paused_stack()` is the only way the tool pauses anything: it writes the
journal first and guarantees every container it touched is resumed, whatever
the body does. Orders come from `graph.Ordering`: pausing is dependents first,
resuming is dependencies first. Within a stack layer the stacks run in
parallel, within a stack each service layer runs in turn, and the containers
of a service layer run in parallel.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field

from dasbar.graph import Ordering
from dasbar.models import StackDescriptor
from dasbar.state import PHASE_PAUSING, PHASE_UNPAUSED, Journal, JournalStore

Step = list[tuple[str, list[list[str]]]]  # [(stack, [service layer, ...]), ...]


class UnpauseError(Exception):
    """Some containers could not be resumed. They are named, and the journal is kept."""

    def __init__(self, failures: Mapping[str, Exception]) -> None:
        self.failures = dict(failures)
        super().__init__(
            "could not unpause: " + "; ".join(f"{n}: {e}" for n, e in self.failures.items())
        )


@dataclass
class PauseTiming:
    """Seconds, from `time.perf_counter`. `window` is first pause start to last unpause end."""

    pause_phase: float = 0.0
    held: float = 0.0  # all paused: the body of the context manager (the snapshot)
    unpause_phase: float = 0.0
    window: float = 0.0
    per_container: dict[str, float] = field(default_factory=dict)  # paused to resumed


@dataclass
class PausedStack:
    containers: list[str]  # those actually paused, in pause order
    timing: PauseTiming = field(default_factory=PauseTiming)


def running_containers(stacks: Mapping[str, StackDescriptor], members: list[str]) -> list[str]:
    return sorted(c.name for m in members for c in stacks[m].containers if c.running)


def _container_layers(
    step: Step, stacks: Mapping[str, StackDescriptor]
) -> list[list[list[list[str]]]]:
    """Per stack in the step: its running containers by service layer (empty layers dropped)."""
    result = []
    for stack, service_layers in step:
        layers = [
            [c.name for c in stacks[stack].containers if c.running and c.service in layer]
            for layer in service_layers
        ]
        result.append([sorted(layer) for layer in layers if layer])
    return result


def _run_step(
    step: Step,
    stacks: Mapping[str, StackDescriptor],
    act: Callable[[str], None],
    failures: dict[str, Exception],
    stop_on_error: bool,
) -> None:
    """Run `act` on a step's containers, honouring the nesting described in the module doc."""

    def run_layer(pool: ThreadPoolExecutor, names: list[str]) -> bool:
        def one(name: str) -> tuple[str, Exception | None]:
            try:
                act(name)
                return name, None
            except Exception as exc:  # noqa: BLE001 - collected and reported by the caller
                return name, exc

        ok = True
        for name, exc in pool.map(one, names):
            if exc is not None:
                failures[name] = exc
                ok = False
        return ok

    def run_stack(layers: list[list[str]]) -> None:
        with ThreadPoolExecutor(max_workers=max(1, max(map(len, layers), default=1))) as pool:
            for names in layers:
                if not run_layer(pool, names) and stop_on_error:
                    return

    per_stack = _container_layers(step, stacks)
    if not per_stack:
        return
    with ThreadPoolExecutor(max_workers=len(per_stack)) as pool:
        list(pool.map(run_stack, per_stack))


@contextmanager
def paused_stack(
    client,
    ordering: Ordering,
    stacks: Mapping[str, StackDescriptor],
    store: JournalStore,
    journal: Journal,
    clock: Callable[[], float] = time.perf_counter,
) -> Iterator[PausedStack]:
    """Pause the group dependents first; resume dependencies first on the way out.

    The caller creates `journal` with `store.start(...)` and deletes it after
    the rest of the run. This context only moves it between phases. If a pause
    fails midway, everything already paused is resumed and the error is raised.
    """
    handle = PausedStack(containers=[])
    paused_at: dict[str, float] = {}
    attempted: list[str] = []  # appended from worker threads; list.append is atomic

    def pause_one(name: str) -> None:
        attempted.append(name)
        client.containers.get(name).pause()
        paused_at[name] = clock()

    def unpause_one(name: str) -> None:
        if name not in attempted:  # never ours: it may have been paused by someone else
            return
        container = client.containers.get(name)
        container.reload()
        if container.status == "paused":
            container.unpause()

    store.update(journal, phase=PHASE_PAUSING)
    started = clock()
    pause_failures: dict[str, Exception] = {}
    all_paused: float | None = None
    try:
        for step in ordering.pause_steps():
            _run_step(step, stacks, pause_one, pause_failures, stop_on_error=True)
            if pause_failures:
                break
        handle.containers = sorted(paused_at, key=paused_at.get)
        all_paused = clock()
        handle.timing.pause_phase = all_paused - started

        if pause_failures:
            name, exc = next(iter(pause_failures.items()))
            raise RuntimeError(f"could not pause {name}: {exc}") from exc
        yield handle
    finally:
        unpause_start = clock()
        if all_paused is not None:
            handle.timing.held = unpause_start - all_paused
        failures: dict[str, Exception] = {}
        resumed_at: dict[str, float] = {}

        def unpause_and_stamp(name: str) -> None:
            unpause_one(name)
            resumed_at[name] = clock()

        for step in ordering.unpause_steps():
            _run_step(step, stacks, unpause_and_stamp, failures, stop_on_error=False)
        end = clock()
        handle.timing.unpause_phase = end - unpause_start
        handle.timing.window = end - started
        handle.timing.per_container = {
            n: resumed_at[n] - paused_at[n] for n in resumed_at if n in paused_at
        }
        if failures:
            # Keep the journal as it is: `dasbar recover` must still find these.
            raise UnpauseError(failures)
        else:
            store.update(journal, phase=PHASE_UNPAUSED)


class ContainerNotReady(Exception):
    pass


def stop_in_order(
    client,
    ordering: Ordering,
    stacks: Mapping[str, StackDescriptor],
    stop_timeout: int = 10,
) -> tuple[list[str], dict[str, Exception]]:
    """Stop every running container, dependents first. Returns (stopped, failures).

    Unlike a pause, a stop lets each container shut down cleanly, so it is
    attempted for every container even after one fails.
    """
    stopped: list[str] = []
    failures: dict[str, Exception] = {}

    def stop_one(name: str) -> None:
        client.containers.get(name).stop(timeout=stop_timeout)
        stopped.append(name)

    for step in ordering.pause_steps():
        _run_step(step, stacks, stop_one, failures, stop_on_error=False)
    return stopped, failures


def wait_until_ready(
    container,
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Wait until the container is running and, if it has a healthcheck, healthy."""
    deadline = clock() + timeout
    while True:
        container.reload()
        state = container.attrs.get("State") or {}
        health = (state.get("Health") or {}).get("Status")
        if container.status in ("exited", "dead"):
            raise ContainerNotReady(f"exited with code {state.get('ExitCode', '?')}")
        if container.status == "running" and health in (None, "healthy"):
            return
        if health == "unhealthy":
            raise ContainerNotReady("healthcheck reports unhealthy")
        if clock() >= deadline:
            what = f"health {health}" if health else f"status {container.status}"
            raise ContainerNotReady(f"not ready after {timeout:.0f}s ({what})")
        sleep(1.0)


def start_in_order(
    client,
    ordering: Ordering,
    stacks: Mapping[str, StackDescriptor],
    timeout: float = 300,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[str], dict[str, Exception]]:
    """Start the containers marked running in `stacks`, dependencies first.

    Each service layer waits until its containers are ready before the next one
    starts. Inside a stack, a layer that fails stops that stack's later layers
    (their dependencies are not up); other stacks carry on. Returns
    (ready, failures); a container in neither was skipped.
    """
    ready: list[str] = []
    failures: dict[str, Exception] = {}

    def start_one(name: str) -> None:
        container = client.containers.get(name)
        container.start()
        wait_until_ready(container, timeout, clock, sleep)
        ready.append(name)

    for step in ordering.unpause_steps():
        _run_step(step, stacks, start_one, failures, stop_on_error=True)
    return ready, failures

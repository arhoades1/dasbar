"""Computes the coordinated backup group for a stack.

Two things link stacks: sharing a dataset/host path (detected by scanning every
stack on the host) and an explicit `dasbar.depends_on` container label. Membership
is the transitive closure of both.
"""

from __future__ import annotations

from collections import deque
from itertools import combinations
from typing import Callable

from dasbar.models import BackupGroup, StackDescriptor


def compute_group(
    target: str,
    stacks: dict[str, StackDescriptor],
    share_key: Callable[[str], str] = lambda source: source,
) -> BackupGroup:
    edges: dict[str, dict[str, str]] = {name: {} for name in stacks}

    def link(a: str, b: str, reason: str) -> None:
        edges[a].setdefault(b, reason)
        edges[b].setdefault(a, reason)

    owners: dict[str, set[str]] = {}
    for stack in stacks.values():
        for volume in stack.volumes:
            owners.setdefault(share_key(volume.source), set()).add(stack.name)
    for key, names in sorted(owners.items()):
        for a, b in combinations(sorted(names), 2):
            link(a, b, f"{a} and {b} share {key}")

    missing: list[tuple[str, str]] = []
    for stack in stacks.values():
        for dep in stack.declared_depends_on:
            if dep in stacks:
                link(stack.name, dep, f"{stack.name} declares dasbar.depends_on {dep}")
            else:
                missing.append((stack.name, dep))

    members = [target]
    queue = deque([target])
    while queue:
        for neighbor in sorted(edges[queue.popleft()]):
            if neighbor not in members:
                members.append(neighbor)
                queue.append(neighbor)

    member_set = set(members)
    links = sorted(
        {reason for m in members for n, reason in edges[m].items() if n in member_set}
    )
    missing_dependencies = [
        f"{name} declares dasbar.depends_on '{dep}', but no stack named '{dep}' was found"
        for name, dep in missing
        if name in member_set
    ]
    return BackupGroup(members=members, links=links, missing_dependencies=missing_dependencies)

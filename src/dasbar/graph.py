"""Dependency ordering: build a tree, then flatten it into layers.

Pass 1 orders the stacks of a backup group, pass 2 orders the services inside
each stack, with the same algorithm. Every group member is a root of the
forest, so none can be lost; each node's children are the things it depends
on, recursively, with duplicates kept. A dependency that is the node itself or
one of its ancestors is a loop and fails loudly while the tree is being built.

A node's height is 0 for a leaf and 1 + the tallest child otherwise. Every
instance of a node has an identical subtree, so every instance has the same
height. Grouping names by height gives the layers: dependencies first
(start order), reversed for pausing (dependents first). Everything inside a
layer is independent and can run in parallel.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field

from dasbar.models import StackDescriptor


class DependencyLoop(Exception):
    def __init__(self, path: Sequence[str], scope: str = "") -> None:
        self.path = list(path)
        self.scope = scope
        super().__init__(f"dependency loop{scope}: {' -> '.join(self.path)}")


@dataclass
class TreeNode:
    name: str
    children: list[TreeNode] = field(default_factory=list)


def build_forest(
    roots: Sequence[str],
    deps: Mapping[str, Sequence[str]],
    known: Collection[str] | None = None,
    scope: str = "",
) -> list[TreeNode]:
    """One tree per root. Dependencies naming a node not in `known` are skipped."""
    allowed = set(roots) if known is None else set(known)

    def build(name: str, chain: tuple[str, ...]) -> TreeNode:
        node = TreeNode(name)
        here = chain + (name,)
        for dep in deps.get(name, ()):
            if dep not in allowed:
                continue
            if dep in here:
                raise DependencyLoop(here[here.index(dep):] + (dep,), scope)
            node.children.append(build(dep, here))
        return node

    return [build(root, ()) for root in roots]


def _walk(nodes: Sequence[TreeNode]) -> Iterator[TreeNode]:
    for node in nodes:
        yield node
        yield from _walk(node.children)


def heights(forest: Sequence[TreeNode]) -> dict[str, int]:
    memo: dict[str, int] = {}

    def height(node: TreeNode) -> int:
        if node.name not in memo:
            memo[node.name] = (
                1 + max(height(c) for c in node.children) if node.children else 0
            )
        return memo[node.name]

    for node in forest:
        height(node)
    return memo


def layers(forest: Sequence[TreeNode]) -> list[list[str]]:
    """Names grouped by height, lowest first: dependencies before dependents."""
    by_height: dict[int, list[str]] = {}
    for name, h in heights(forest).items():
        by_height.setdefault(h, []).append(name)
    return [sorted(by_height[h]) for h in sorted(by_height)]


def uncovered(forest: Sequence[TreeNode], names: Collection[str]) -> list[str]:
    seen = {n.name for n in _walk(forest)}
    return sorted(set(names) - seen)


def tops(forest: Sequence[TreeNode]) -> list[TreeNode]:
    """Roots that don't already appear under another node, for display."""
    nested = {n.name for root in forest for n in _walk(root.children)}
    return [root for root in forest if root.name not in nested]


def render_tree(
    forest: Sequence[TreeNode], root: str = "dasbar", label: Callable[[str], str] = str
) -> list[str]:
    lines = [root]

    def walk(nodes: Sequence[TreeNode], prefix: str) -> None:
        for i, node in enumerate(nodes):
            last = i == len(nodes) - 1
            lines.append(f"{prefix}{'└─ ' if last else '├─ '}{label(node.name)}")
            walk(node.children, prefix + ("   " if last else "│  "))

    walk(tops(forest), "")
    return lines


def sequence(ordered_layers: Sequence[Sequence[str]]) -> str:
    """'a + b, then c': layer members run together, layers run one after another."""
    return ", then ".join(" + ".join(layer) for layer in ordered_layers)


@dataclass
class StackOrdering:
    forest: list[TreeNode]
    layers: list[list[str]]  # services, dependencies first


@dataclass
class Ordering:
    forest: list[TreeNode]
    layers: list[list[str]]  # stacks, dependencies first
    stacks: dict[str, StackOrdering]

    def unpause_steps(self) -> list[list[tuple[str, list[list[str]]]]]:
        """Stack layers, dependencies first; each stack with its service layers."""
        return [
            [(stack, self.stacks[stack].layers) for stack in layer] for layer in self.layers
        ]

    def pause_steps(self) -> list[list[tuple[str, list[list[str]]]]]:
        """The reverse: dependents first, and each stack's services reversed too."""
        return [
            [(stack, self.stacks[stack].layers[::-1]) for stack in layer]
            for layer in self.layers[::-1]
        ]


def build_group_ordering(
    members: Sequence[str], stacks: Mapping[str, StackDescriptor]
) -> Ordering:
    stack_deps = {m: stacks[m].declared_depends_on for m in members}
    forest = build_forest(members, stack_deps, scope=" between stacks")

    per_stack: dict[str, StackOrdering] = {}
    for member in members:
        stack = stacks[member]
        services = sorted({c.service for c in stack.containers})
        service_deps = {
            svc: [d.service for d in deps] for svc, deps in stack.service_depends_on.items()
        }
        service_forest = build_forest(
            services, service_deps, scope=f" among the services of {member}"
        )
        per_stack[member] = StackOrdering(service_forest, layers(service_forest))

    return Ordering(forest, layers(forest), per_stack)

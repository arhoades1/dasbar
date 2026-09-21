from types import SimpleNamespace

import pytest

from dasbar.graph import (
    DependencyLoop,
    build_forest,
    build_group_ordering,
    heights,
    layers,
    render_tree,
    sequence,
    tops,
    uncovered,
)
from dasbar.models import ContainerInfo, ServiceDependency, StackDescriptor


def names(nodes):
    return [n.name for n in nodes]


def count(forest, name):
    return sum(
        (n.name == name) + count(n.children, name) for n in forest
    )


def test_three_dependents_of_a_give_four_instances_and_two_layers():
    deps = {"x": ["a"], "y": ["a"], "z": ["a"]}
    forest = build_forest(["a", "x", "y", "z"], deps)
    assert count(forest, "a") == 4
    assert layers(forest) == [["a"], ["x", "y", "z"]]


def test_all_instances_of_a_node_share_one_height():
    deps = {"top": ["mid", "leaf"], "mid": ["leaf"]}
    forest = build_forest(["top", "mid", "leaf"], deps)
    assert heights(forest) == {"leaf": 0, "mid": 1, "top": 2}
    assert layers(forest) == [["leaf"], ["mid"], ["top"]]


def test_diamond():
    deps = {"app": ["db", "cache"], "db": ["base"], "cache": ["base"]}
    forest = build_forest(["app", "db", "cache", "base"], deps)
    assert layers(forest) == [["base"], ["cache", "db"], ["app"]]
    assert count(forest, "base") == 1 + 1 + 1 + 2  # root, under db and cache, and under app twice


def test_independent_nodes_share_the_first_layer():
    assert layers(build_forest(["b", "a", "c"], {})) == [["a", "b", "c"]]


def test_layers_are_deterministic_regardless_of_input_order():
    deps = {"x": ["a"], "y": ["a"]}
    one = layers(build_forest(["x", "y", "a"], deps))
    two = layers(build_forest(["a", "y", "x"], deps))
    assert one == two == [["a"], ["x", "y"]]


@pytest.mark.parametrize(
    "deps,path",
    [
        ({"a": ["a"]}, ["a", "a"]),
        ({"a": ["b"], "b": ["a"]}, ["a", "b", "a"]),
        ({"a": ["b"], "b": ["c"], "c": ["a"]}, ["a", "b", "c", "a"]),
    ],
)
def test_loops_fail_loudly_with_the_path(deps, path):
    with pytest.raises(DependencyLoop) as info:
        build_forest(["a", "b", "c"], deps)
    assert info.value.path == path
    assert " -> ".join(path) in str(info.value)


def test_a_loop_reached_through_other_nodes_names_only_the_cycle():
    deps = {"x": ["a"], "a": ["b"], "b": ["a"]}
    with pytest.raises(DependencyLoop) as info:
        build_forest(["x"], deps, known={"x", "a", "b"})
    assert info.value.path == ["a", "b", "a"]


def test_same_dependency_in_two_branches_is_not_a_loop():
    forest = build_forest(["a", "b", "shared"], {"a": ["shared"], "b": ["shared"]})
    assert layers(forest) == [["shared"], ["a", "b"]]


def test_unknown_dependencies_are_skipped():
    forest = build_forest(["a"], {"a": ["ghost"]})
    assert layers(forest) == [["a"]]


def test_every_root_is_covered_and_uncovered_is_reported():
    forest = build_forest(["a", "b"], {"a": ["b"]})
    assert uncovered(forest, ["a", "b"]) == []
    assert uncovered(forest, ["a", "b", "lost"]) == ["lost"]


def test_display_omits_roots_already_shown_under_a_dependent():
    forest = build_forest(["app", "cache", "sibling"], {"app": ["cache"]})
    assert names(tops(forest)) == ["app", "sibling"]
    assert render_tree(forest) == [
        "dasbar",
        "├─ app",
        "│  └─ cache",
        "└─ sibling",
    ]


def test_sequence_formatting():
    assert sequence([["web", "worker"], ["db"]]) == "web + worker, then db"
    assert sequence([["only"]]) == "only"


def stack(name, services, service_deps=None, depends_on=None):
    return StackDescriptor(
        name=name,
        containers=[
            ContainerInfo(name=f"{name}-{s}-{i}", service=s, running=True)
            for s, replicas in services.items()
            for i in range(replicas)
        ],
        declared_depends_on=depends_on or [],
        service_depends_on={
            s: [ServiceDependency(service=d) for d in ds] for s, ds in (service_deps or {}).items()
        },
    )


def test_group_ordering_nests_service_layers_inside_stack_layers():
    stacks = {
        "app": stack("app", {"web": 1, "db": 1}, {"web": ["db"]}, depends_on=["cache"]),
        "cache": stack("cache", {"redis": 1}),
        "sibling": stack("sibling", {"reader": 1}),
    }
    ordering = build_group_ordering(["app", "cache", "sibling"], stacks)

    assert ordering.layers == [["cache", "sibling"], ["app"]]
    assert ordering.stacks["app"].layers == [["db"], ["web"]]

    assert ordering.pause_steps() == [
        [("app", [["web"], ["db"]])],
        [("cache", [["redis"]]), ("sibling", [["reader"]])],
    ]
    assert ordering.unpause_steps() == [
        [("cache", [["redis"]]), ("sibling", [["reader"]])],
        [("app", [["db"], ["web"]])],
    ]


def test_replicas_of_one_service_are_one_node():
    ordering = build_group_ordering(["a"], {"a": stack("a", {"web": 3})})
    assert ordering.stacks["a"].layers == [["web"]]


def test_service_and_stack_loops_are_reported_with_their_scope():
    looping_stacks = {"a": stack("a", {"x": 1}, depends_on=["b"]), "b": stack("b", {"x": 1}, depends_on=["a"])}
    with pytest.raises(DependencyLoop, match="between stacks: a -> b -> a"):
        build_group_ordering(["a", "b"], looping_stacks)

    looping_services = {"a": stack("a", {"x": 1, "y": 1}, {"x": ["y"], "y": ["x"]})}
    with pytest.raises(DependencyLoop, match="among the services of a: x -> y -> x"):
        build_group_ordering(["a"], looping_services)


def test_dependency_on_a_service_without_containers_is_ignored():
    ordering = build_group_ordering(["a"], {"a": stack("a", {"web": 1}, {"web": ["profiled-out"]})})
    assert ordering.stacks["a"].layers == [["web"]]

"""Which features use which, from the inputs they declare."""

from collections.abc import Iterable, Mapping
from heapq import heapify, heappop, heappush

from pitstore.errors import PitstoreError
from pitstore.features.panel import FORMULAS
from pitstore.registry import REGISTRY


class FeatureCycle(PitstoreError, ValueError):
    """Features that use each other in a circle, so none of them can be worked out first."""


def graph() -> dict[str, tuple[str, ...]]:
    """Every feature with the features it uses directly, both in alphabetical order."""
    return {name: FORMULAS[name].uses if name in FORMULAS else () for name in REGISTRY.names()}


def in_order(names: Iterable[str] | None = None) -> list[str]:
    """These features, or all, and everything they use. Each comes after what it uses.

    The order is the same however the names are given.
    """
    everything = graph()
    wanted: dict[str, tuple[str, ...]] = {}
    todo = list(everything if names is None else names)
    while todo:
        name = todo.pop()
        if name not in wanted:
            REGISTRY.get(name)  # refuses an unknown name
            wanted[name] = everything[name]
            todo += wanted[name]
    return sort_graph(wanted)


def sort_graph(uses: Mapping[str, Iterable[str]]) -> list[str]:
    """The names so that each comes after what it uses, and otherwise alphabetically."""
    waiting = {name: set(used) for name, used in uses.items()}
    ready = [name for name, used in waiting.items() if not used]
    heapify(ready)
    done = []
    while ready:
        name = heappop(ready)
        done.append(name)
        del waiting[name]
        for other, used in waiting.items():
            if name in used:
                used.remove(name)
                if not used:
                    heappush(ready, other)
    if waiting:
        raise FeatureCycle(f"features use each other in a circle: {' -> '.join(_circle(waiting))}")
    return done


def _circle(waiting: Mapping[str, set[str]]) -> list[str]:
    """One circle. Everything left waits for something left, so following it must repeat."""
    path = [min(waiting)]
    while path[-1] not in path[:-1]:
        path.append(min(waiting[path[-1]]))
    return path[path.index(path[-1]) :]

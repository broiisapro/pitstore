"""How long typical questions take on a store.

    uv run python -m pitstore.bench <store>

Nothing here decides what's fast enough. It measures and says whether a target was met.
"""

import argparse
import os
import platform
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from statistics import median
from time import perf_counter

from pitstore.model import FIELDS
from pitstore.policies import new_york_day, to_utc
from pitstore.registry import REGISTRY
from pitstore.store import PitStore

ENTITIES = 500
YEARS = 20
REPEATS = 20
LAST_MOMENT = "2019-12-31T23:00:00Z"
"""When the last price of the synthetic data is known."""


@dataclass(frozen=True)
class BenchRow:
    """One question and its times in milliseconds."""

    question: str
    target_ms: float | None
    first_ms: float
    """The first time, when the files of the snapshot have to be opened."""
    median_ms: float
    worst_ms: float
    """Median and worst of the runs after the first."""

    @property
    def met(self) -> bool | None:
        """Whether the median is below the target. None without a target."""
        return None if self.target_ms is None else self.median_ms < self.target_ms


def run(
    root: str,
    *,
    universe: str = "synth_all",
    asof: str | datetime = LAST_MOMENT,
    repeats: int = REPEATS,
) -> list[BenchRow]:
    """Time questions about up to 500 members of a universe and 20 years of one of them.

    Each question starts with a newly opened `PitStore`. The names of the rows say how many
    entities and days there really were.
    """
    moment = to_utc(asof)
    entities = PitStore(root).view(moment).members(universe)[:ENTITIES]
    if not entities:
        raise ValueError(
            f"{universe} has no members at {moment}; make some with "
            f"`pitstore ingest synthetic --entities 550 --years {YEARS}` and `pitstore build`"
        )
    last = new_york_day(moment)
    first = last.replace(year=last.year - YEARS, day=min(last.day, 28))

    def section(names: Sequence[str]) -> Callable[[PitStore], object]:
        return lambda pit: pit.features(entities=entities, fields=names, asof=moment)

    def series(name: str) -> Callable[[PitStore], object]:
        return lambda pit: pit.history(entities[0], name, first, last, moment)

    days = PitStore(root).history(entities[0], "close", first, last, moment).height
    stored = [name for name in FIELDS if name not in REGISTRY.names()]
    features = REGISTRY.names()
    of_all = f"of {len(entities)} entities at one moment"
    questions = [
        (f"{len(features)} features {of_all}", 300, section(features)),
        (f"{len(stored)} stored fields {of_all}", None, section(stored)),
        (f"`close_adj` of one entity, {days} days", 100, series("close_adj")),
        (f"`close` of one entity, {days} days", None, series("close")),
    ]
    return [
        measure(name, partial(ask, PitStore(root)), target, repeats)
        for name, target, ask in questions
    ]


def measure(
    question: str,
    ask: Callable[[], object],
    target_ms: float | None = None,
    repeats: int = REPEATS,
    clock: Callable[[], float] = perf_counter,
) -> BenchRow:
    """Ask once, then `repeats` times more."""
    times = []
    for _ in range(repeats + 1):
        start = clock()
        ask()
        times.append((clock() - start) * 1000)
    first, *others = times
    return BenchRow(question, target_ms, first, median(others), max(others))


def as_markdown(rows: Sequence[BenchRow]) -> str:
    lines = ["| Question | First, ms | Median, ms | Worst, ms | Target |", "|---|---|---|---|---|"]
    for row in rows:
        verdict = "none"
        if row.target_ms is not None:
            verdict = f"below {row.target_ms:.0f}: {'met' if row.met else '**missed**'}"
        times = f"{row.first_ms:.0f} | {row.median_ms:.0f} | {row.worst_ms:.0f}"
        lines.append(f"| {row.question} | {times} | {verdict} |")
    return "\n".join(lines)


def _main() -> None:
    parser = argparse.ArgumentParser(prog="python -m pitstore.bench", description=__doc__)
    parser.add_argument("store")
    store = parser.parse_args().store
    print(as_markdown(run(store)))
    print(f"\n{platform.platform()}, {os.cpu_count()} cores, Python {platform.python_version()}")


if __name__ == "__main__":
    _main()

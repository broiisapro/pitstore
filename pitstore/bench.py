"""How long typical questions take on a store.

    uv run python -m pitstore.bench <store>
    uv run python -m pitstore.bench --scale

The second makes a large store of its own, with 1,000 companies and 25 years, and deletes it
at the end. It asks each question with and without stored features.

Nothing here decides what's fast enough. It measures and says whether a target was met.
"""

import argparse
import os
import platform
import resource
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from functools import partial
from pathlib import Path
from statistics import median
from time import perf_counter

import polars as pl

from pitstore.calendars import trading_calendar
from pitstore.features import evaluate
from pitstore.features.materialize import evaluate_stored, materialize
from pitstore.model import FIELDS
from pitstore.policies import new_york_day, to_utc
from pitstore.registry import REGISTRY
from pitstore.storage import open_storage
from pitstore.store import PitStore
from pitstore.synthetic import LAST_DAY, UNIVERSE, generate

ENTITIES = 500
YEARS = 20
REPEATS = 20
LAST_MOMENT = "2019-12-31T23:00:00Z"
"""When the last price of the synthetic data is known."""

SIGNAL = "ret_252d_skip21"
SCREEN = ("ret_252d_skip21", "vol_63d", "book_to_market")
"""What the scale test asks for on its own, and together at every month end."""
MOST_DISK = 2e9
MOST_MEMORY = 8e9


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
    config: str | Path | None = None,
) -> list[BenchRow]:
    """Time questions about up to 500 members of a universe and 20 years of one of them.

    Each question starts with a newly opened `PitStore`. The names of the rows say how many
    entities and days there really were. `config` names the settings of a store on S3.
    """
    moment = to_utc(asof)
    entities = PitStore(root, config=config).view(moment).members(universe)[:ENTITIES]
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

    days = PitStore(root, config=config).history(entities[0], "close", first, last, moment).height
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
        measure(name, partial(ask, PitStore(root, config=config)), target, repeats)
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


@dataclass(frozen=True)
class Answer:
    """One question of the scale test, calculated and read from what's stored."""

    calculated: BenchRow
    stored: BenchRow | None
    """None if nothing is ever stored for it, like a series."""

    @property
    def question(self) -> str:
        return self.calculated.question


@dataclass(frozen=True)
class ScaleReport:
    """What the scale test found."""

    entities: int
    years: int
    rows: int
    seconds: Mapping[str, float]
    """How long each step of making the store took."""
    store_bytes: int
    """Everything in the store's folder, with the stored features."""
    derived_bytes: int
    values_stored: int
    """How many features were stored, each for all entities at one moment."""
    peak_bytes: int
    """The most memory this process has used since it started."""
    answers: Sequence[Answer]

    def __str__(self) -> str:
        lines = [
            "| Question | Calculated, ms | Worst | Stored, ms | Worst |",
            "|---|---|---|---|---|",
        ]
        for answer in self.answers:
            stored = "not stored | "
            if answer.stored is not None:
                stored = f"{answer.stored.median_ms:.0f} | {answer.stored.worst_ms:.0f} "
            fresh = f"{answer.calculated.median_ms:.0f} | {answer.calculated.worst_ms:.0f}"
            lines.append(f"| {answer.question} | {fresh} | {stored}|")
        steps = ", ".join(f"{step} {seconds:.1f} s" for step, seconds in self.seconds.items())
        disk = "met" if self.store_bytes < MOST_DISK else "**missed**"
        memory = "met" if self.peak_bytes < MOST_MEMORY else "**missed**"
        return "\n".join(
            [
                *lines,
                "",
                f"{self.entities} entities, {self.years} years, "
                f"{self.rows / 1e6:.1f} million rows. {steps}.",
                f"Store: {self.store_bytes / 1e6:.0f} MB, {self.derived_bytes / 1e6:.1f} MB of it "
                f"{self.values_stored} features stored. Below 2 GB: {disk}.",
                f"Most memory used: {self.peak_bytes / 1e9:.2f} GB. Below 8 GB: {memory}.",
            ]
        )


def scale(
    *,
    entities: int = 1000,
    years: int = 25,
    seed: int = 1,
    repeats: int = 10,
    folder: str | Path | None = None,
) -> ScaleReport:
    """Make a large store, time questions with and without stored features, and delete it.

    The store is in a temporary folder, inside `folder` if that's given.
    """
    seconds: dict[str, float] = {}

    def timed[T](step: str, work: Callable[[], T]) -> T:
        start = perf_counter()
        done = work()
        seconds[step] = perf_counter() - start
        return done

    with tempfile.TemporaryDirectory(prefix="pitstore-scale-", dir=folder) as root:
        storage = open_storage(root)

        def fill() -> int:
            rows = timed("make", lambda: generate(seed, entities, years))
            timed("append", lambda: storage.append("synthetic", rows))
            return int(rows.num_rows)

        count = fill()  # a function, so that the rows don't stay in memory
        timed("build", storage.build)

        last, months = to_utc(LAST_MOMENT), month_ends(LAST_DAY.year)
        everything = REGISTRY.names()

        def store_all() -> int:
            reports = materialize(storage, everything, [last]), materialize(storage, SCREEN, months)
            return sum(len(report.calculated) for report in reports)

        values_stored = timed("store features", store_all)

        pit = PitStore(root)
        members = pit.view(last).members(UNIVERSE)

        def calculated(names: Sequence[str], moments: Sequence[datetime]) -> list[pl.DataFrame]:
            views = [pit.view(asof) for asof in moments]
            return [evaluate(names, view, view.members(UNIVERSE)) for view in views]

        def read(names: Sequence[str], moments: Sequence[datetime]) -> list[pl.DataFrame]:
            views = [pit.view(asof) for asof in moments]
            return [evaluate_stored(storage, names, view, view.members(UNIVERSE)) for view in views]

        def both(question: str, names: Sequence[str], moments: Sequence[datetime]) -> Answer:
            answers: dict[str, list[pl.DataFrame]] = {}

            def keep(way: str, ask: Callable[..., list[pl.DataFrame]]) -> None:
                answers[way] = ask(names, moments)

            answer = Answer(
                measure(question, lambda: keep("calculated", calculated), repeats=repeats),
                measure(question, lambda: keep("stored", read), repeats=repeats),
            )
            pairs = zip(answers["calculated"], answers["stored"], strict=True)
            if not all(fresh.equals(stored) for fresh, stored in pairs):
                raise AssertionError(f"the stored answer is another one: {question}")
            return answer

        def series() -> pl.DataFrame:
            first = date(LAST_DAY.year + 1 - years, 1, 1)
            return pit.history(members[0], "close_adj", first, LAST_DAY, last)

        of_all = f"of {len(members)} entities at"
        answers = [
            both(f"{len(everything)} features {of_all} one moment", everything, [last]),
            both(f"`{SIGNAL}` {of_all} one moment", [SIGNAL], [last]),
            both(
                f"{len(SCREEN)} features {of_all} each of {len(months)} month ends", SCREEN, months
            ),
            Answer(
                measure(
                    f"`close_adj` of one entity, {series().height} days", series, repeats=repeats
                ),
                None,
            ),
        ]
        return ScaleReport(
            entities=entities,
            years=years,
            rows=count,
            seconds=seconds,
            store_bytes=_size(Path(root)),
            derived_bytes=_size(Path(root, "derived")),
            values_stored=values_stored,
            peak_bytes=_most_memory(),
            answers=answers,
        )


def month_ends(year: int) -> list[datetime]:
    """The last session of each month, at a time when its closes are known."""
    last: dict[int, date] = {}
    for session in trading_calendar().between(date(year, 1, 1), date(year, 12, 31)):
        last[session.month] = session
    return [datetime.combine(day, time(23), UTC) for day in last.values()]


def _size(folder: Path) -> int:
    return sum(file.stat().st_size for file in folder.rglob("*") if file.is_file())


def _most_memory() -> int:
    most = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return most if sys.platform == "darwin" else most * 1024  # Linux counts in KiB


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
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("store", nargs="?")
    what.add_argument("--scale", action="store_true", help="make a large store and delete it")
    options = parser.parse_args()
    print(scale() if options.scale else as_markdown(run(options.store)))
    print(f"\n{platform.platform()}, {os.cpu_count()} cores, Python {platform.python_version()}")


if __name__ == "__main__":
    _main()

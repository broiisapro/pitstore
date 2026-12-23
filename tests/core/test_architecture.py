"""The architecture page: its worked example is right and what it names exists."""

import importlib
import re
from datetime import UTC, date, datetime
from math import prod
from pathlib import Path

import pyarrow as pa

from pitstore.model import SCHEMA
from pitstore.testing import MemoryView

ROOT = Path(__file__).parents[2]
PAGE = (ROOT / "docs" / "architecture.md").read_text()
MONDAY, TUESDAY, WEDNESDAY, THURSDAY = (date(2018, 6, day) for day in (4, 5, 6, 7))


def table_after(heading: str) -> list[list[str]]:
    """The cells of the first table below a heading, without its two header lines."""
    lines = PAGE.split(f"{heading}\n", 1)[1].splitlines()
    first = next(number for number, line in enumerate(lines) if line.startswith("|"))
    rows = []
    for line in lines[first + 2 :]:
        if not line.startswith("|"):
            break
        rows.append([cell.strip() for cell in line.strip("|").split("|")])
    return rows


def example(asof: datetime) -> MemoryView:
    def row(field: str, value: float, day: date, known_at: datetime) -> dict[str, object]:
        return {
            "entity_id": "AAA", "field": field, "value": value, "valid_from": day,
            "valid_to": None, "known_at": known_at, "source": "synthetic",
            "ingest_id": "000001-synthetic-00000000",
        }  # fmt: skip

    announced = datetime(2018, 6, 5, 20, 30, tzinfo=UTC)
    closes = {MONDAY: 100.0, TUESDAY: 102.0, WEDNESDAY: 50.5, THURSDAY: 51.0}
    rows = [
        row("close", close, day, datetime(day.year, day.month, day.day, 22, tzinfo=UTC))
        for day, close in closes.items()
    ]
    rows.append(row("split", 2.0, WEDNESDAY, announced))
    rows.append(row("dividend", 0.5, WEDNESDAY, announced))
    return MemoryView(pa.Table.from_pylist(rows, SCHEMA), asof)


def adjusted(view: MemoryView) -> dict[date, float]:
    """The formula on the page, step by step."""
    history = view.history(["AAA"], ["close"], MONDAY, THURSDAY)
    close = dict(zip(history["valid_from"], history["value"], strict=True))
    newest = max(close)
    actions = view.actions(["AAA"]).to_dicts()
    factors = []
    for action in actions:
        if action["kind"] == "split":
            factors.append((action["ex_date"], 1 / action["value"]))
            continue
        ratios = [
            other["value"]
            for other in actions
            if other["kind"] == "split" and other["ex_date"] == action["ex_date"]
        ]
        before = close[max(day for day in close if day < action["ex_date"])]
        factors.append((action["ex_date"], 1 - action["value"] * prod(ratios) / before))
    return {
        day: price * prod(factor for ex, factor in factors if day < ex <= newest)
        for day, price in close.items()
    }


def test_the_worked_example() -> None:
    evening = {
        "Monday": datetime(2018, 6, 4, 22, tzinfo=UTC),
        "Tuesday": datetime(2018, 6, 5, 22, tzinfo=UTC),
        "Thursday": datetime(2018, 6, 7, 22, tzinfo=UTC),
    }
    shown = table_after("### Worked example")
    assert [cells[0] for cells in shown] == ["Monday", "Tuesday", "Wednesday", "Thursday"]
    days = [MONDAY, TUESDAY, WEDNESDAY, THURSDAY]
    for column, asof in enumerate(evening.values(), start=2):
        found = adjusted(example(asof))
        for day, cells in zip(days, shown, strict=True):
            wanted = f"{found[day]:.4f}" if day in found else "unknown"
            assert cells[column] == wanted, (day, asof)


def test_every_part_exists_or_is_planned() -> None:
    parts = table_after("## Parts")
    assert len(parts) >= 10
    for names, _, state in parts:
        assert state in {"built", "planned"}
        for name in re.findall(r"`([^`]+)`", names):
            if state == "built":
                assert (ROOT / "pitstore" / name).exists(), name


def test_every_function_it_names_exists() -> None:
    found = re.findall(r"`(pitstore(?:\.\w+)+)(?:\(\))?`(?! \(planned\))", PAGE)
    assert len(found) >= 5
    for name in found:
        module, _, last = name.rpartition(".")
        if not hasattr(importlib.import_module(module), last):
            importlib.import_module(name)


def test_links_lead_somewhere() -> None:
    for source in (ROOT / "README.md", *(ROOT / "docs").glob("*.md")):
        # The README is also the page on PyPI, where a link has to be a whole address.
        page = source.read_text().replace("https://github.com/broiisapro/pitstore/blob/main/", "")
        for link in re.findall(r"\]\((?!https?:|#)([^)#]+)", page):
            assert (source.parent / link).exists(), (source.name, link)

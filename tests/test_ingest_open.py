"""`open_source`, the one way the command line gets at a source, and the list of companies."""

from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pyarrow as pa
import pytest

from pitstore.errors import PitstoreError
from pitstore.ingest import open_source
from pitstore.ingest.boc import BankOfCanada
from pitstore.ingest.sec import SecFundamentals
from pitstore.ingest.tiingo import TiingoPrices
from pitstore.ingest.universe import Universe
from pitstore.model import SOURCE_SCHEMA, validate

LIST = """\
name: us_large
made_on: 2024-05-01
caveat: made up
members_from: 2000-01-01
companies:
  - {ticker: AAA, cik: "0000000001", name: A}
  - {ticker: BRK-B, cik: "0000000002", name: B}
"""


@pytest.fixture
def companies(tmp_path: Path) -> str:
    path = tmp_path / "companies.yaml"
    path.write_text(LIST)
    return str(path)


@pytest.fixture(autouse=True)
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEC_USER_AGENT", "Jane Doe jane@example.test")
    monkeypatch.setenv("TIINGO_API_KEY", "abc")


def test_opens_every_source() -> None:
    assert isinstance(open_source("boc", start="2024-03-04", end="2024-04-05"), BankOfCanada)
    assert isinstance(open_source("sec", tickers="AAPL,MSFT, JNJ"), SecFundamentals)
    assert isinstance(open_source("tiingo", tickers="AAPL", cache="somewhere"), TiingoPrices)


@pytest.mark.parametrize(
    ("name", "options", "problem"),
    [
        ("yahoo", {}, "boc, sec, tiingo"),
        ("boc", {"tickers": "AAPL"}, "tickers"),
        ("sec", {"start": "2024-01-01"}, "start"),
        ("boc", {"start": "March"}, "March"),
        ("sec", {"tickers": " , "}, "tickers"),
        ("sec", {"tickers": "NOPE"}, "NOPE"),
        ("sec", {"universe": "nowhere.yaml"}, "nowhere.yaml"),
    ],
)
def test_a_mistake_gets_a_clear_answer(name: str, options: dict[str, str], problem: str) -> None:
    with pytest.raises(PitstoreError, match=problem):
        open_source(name, **options)


def test_the_whole_list_brings_its_members(companies: str) -> None:
    universe = Universe.load(companies)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"[]"))
    prices = TiingoPrices(
        universe.ciks, universe=universe, cache=Path(companies).parent, per_second=1000,
        transport=transport,
    )  # fmt: skip
    table = pa.Table.from_batches(prices.fetch(), SOURCE_SCHEMA)
    validate(table, schema=SOURCE_SCHEMA)
    member = {
        "field": "us_large", "value": 1.0, "valid_from": date(2000, 1, 1), "valid_to": None,
        "known_at": datetime(2000, 1, 1, 5, tzinfo=UTC), "source": "tiingo",
    }  # fmt: skip
    assert table.to_pylist() == [{"entity_id": each, **member} for each in ("AAA", "BRK-B")]
    assert prices.raw()["universe.yaml"] == LIST.encode()


def test_the_list_that_comes_with_the_package() -> None:
    universe = Universe.load()
    assert universe.name == "us_large"
    assert universe.ciks["AAPL"] == "0000320193"


@pytest.mark.parametrize(
    "change",
    [
        ("us_large", "my_list"),
        ("2000-01-01", "long ago"),
        ('"0000000001"', "1"),
        ("companies:", "people:"),
        ("ticker: AAA", "ticker: BRK-B"),
        ("name:", "name: ["),
    ],
)
def test_a_broken_list_is_refused(companies: str, change: tuple[str, str]) -> None:
    Path(companies).write_text(LIST.replace(*change, 1))
    with pytest.raises(PitstoreError, match=r"companies\.yaml"):
        Universe.load(companies)

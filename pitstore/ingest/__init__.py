"""Real data sources. Each one turns what a provider sends into rows with both clocks."""

from collections.abc import Callable
from datetime import date
from pathlib import Path

from pitstore.errors import PitstoreError
from pitstore.ingest.boc import BankOfCanada
from pitstore.ingest.sec import SecFundamentals
from pitstore.ingest.tiingo import TiingoPrices
from pitstore.ingest.universe import Universe
from pitstore.interfaces import Source

__all__ = ["InvalidOption", "open_source"]


class InvalidOption(PitstoreError, ValueError):
    """A source that doesn't exist, or an option that it can't use."""


def open_source(name: str, **options: str) -> Source:
    """The source with this name. Nothing is downloaded yet.

    boc      start, end
    sec      tickers, universe
    tiingo   tickers, universe, start, end, cache

    Days are written like 2024-03-04, `tickers` like AAPL,MSFT. `universe` is a file like
    `configs/universe_us_large.yaml`, the default. Without `tickers`, all its companies are
    read and become members of the universe. `cache` is the folder for Tiingo's answers.
    """
    if name not in _SOURCES:
        raise InvalidOption(f"there is no source {name!r}, only {', '.join(_SOURCES)}")
    make, known = _SOURCES[name]
    if unknown := sorted(set(options) - known):
        raise InvalidOption(f"{name} has no option {', '.join(unknown)}")
    try:
        return make(options)
    except PitstoreError:
        raise
    except ValueError as error:
        raise InvalidOption(str(error)) from error


def _boc(options: dict[str, str]) -> Source:
    return BankOfCanada(start=_day(options, "start"), end=_day(options, "end"))


def _sec(options: dict[str, str]) -> Source:
    universe = Universe.load(options.get("universe"))
    if (tickers := _tickers(options)) is None:
        return SecFundamentals(universe.ciks, universe=universe)
    if missing := [ticker for ticker in tickers if ticker not in universe.ciks]:
        raise InvalidOption(f"the list of companies has no SEC number for {', '.join(missing)}")
    return SecFundamentals({ticker: universe.ciks[ticker] for ticker in tickers})


def _tiingo(options: dict[str, str]) -> Source:
    tickers = _tickers(options)
    universe = Universe.load(options.get("universe")) if tickers is None else None
    return TiingoPrices(
        universe.ciks if universe else tickers or (),
        universe=universe,
        start=_day(options, "start"),
        end=_day(options, "end"),
        cache=Path(options["cache"]) if "cache" in options else None,
    )


_SOURCES: dict[str, tuple[Callable[[dict[str, str]], Source], set[str]]] = {
    "boc": (_boc, {"start", "end"}),
    "sec": (_sec, {"tickers", "universe"}),
    "tiingo": (_tiingo, {"tickers", "universe", "start", "end", "cache"}),
}


def _day(options: dict[str, str], name: str) -> date | None:
    text = options.get(name)
    try:
        return None if text is None else date.fromisoformat(text)
    except ValueError:
        raise InvalidOption(f"{name} must look like 2024-03-04, not {text!r}") from None


def _tickers(options: dict[str, str]) -> list[str] | None:
    """None when all companies are meant."""
    if "tickers" not in options:
        return None
    names = [name.strip() for name in options["tickers"].split(",")]
    tickers = list(dict.fromkeys(name for name in names if name))
    if not tickers:
        raise InvalidOption("tickers must look like AAPL,MSFT")
    return tickers

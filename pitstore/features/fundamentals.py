"""Features that compare what a company reported with what the market pays for it."""

import numpy as np
import polars as pl

from pitstore.features.formulas import formula
from pitstore.features.panel import Matrix, Panel

_MARKET_CAP = ("close", "shares_outstanding", "split")


@formula("mkt_cap", _MARKET_CAP)
def mkt_cap(panel: Panel) -> Matrix:
    """Shares times price, in the same shares. Unknown unless it's above zero.

    A share count from before a split and a price from after it don't belong together, so the
    count is multiplied by every split between its date and the newest close.
    """
    counts = panel.newest.join(panel.latest("shares_outstanding"), on="entity_id", how="left")
    ratios = (
        panel.splits.join(counts, on="entity_id", suffix="_shares")
        .filter(pl.col("ex_date") > pl.col("valid_from"), pl.col("ex_date") <= pl.col("newest"))
        .sort("entity_id", "ex_date")
        .group_by("entity_id", maintain_order=True)
        # A ratio that isn't positive is no split, and what the shares became isn't known.
        .agg(
            pl.when((pl.col("value") > 0).all())
            .then(pl.col("value").product())
            .otherwise(float("nan"))
            .alias("ratio")
        )
    )
    joined = counts.join(ratios, on="entity_id", how="left").sort("entity_id")
    shares = _column(joined["value"]) * _column(joined["ratio"].fill_null(1.0))
    caps = shares * panel.raw("close")
    return np.where(caps > 0, caps, np.nan)


@formula("book_to_market", (*_MARKET_CAP, "book_equity"))
def book_to_market(panel: Panel) -> Matrix:
    return _reported(panel, "book_equity") / mkt_cap(panel)


@formula("earnings_yield", (*_MARKET_CAP, "net_income_fy"))
def earnings_yield(panel: Panel) -> Matrix:
    return _reported(panel, "net_income_fy") / mkt_cap(panel)


def _reported(panel: Panel, field: str) -> Matrix:
    joined = panel.newest.join(panel.latest(field), on="entity_id", how="left")
    return _column(joined.sort("entity_id")["value"])


def _column(values: pl.Series) -> Matrix:
    """One value per entity as a matrix of one session. Null becomes NaN."""
    numbers: Matrix = values.fill_null(float("nan")).to_numpy()
    return numbers.reshape(-1, 1)

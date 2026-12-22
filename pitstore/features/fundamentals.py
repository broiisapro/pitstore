"""Features that compare what a company reported with what the market pays for it."""

from collections.abc import Sequence

import polars as pl

from pitstore.features.panel import one_per_entity, recent
from pitstore.interfaces import AsOfView
from pitstore.registry import feature

_MARKET_CAP = ("close", "shares_outstanding", "split")


@feature(name="mkt_cap", inputs=_MARKET_CAP)
def mkt_cap(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
    return _market_cap(view, entities)


@feature(name="book_to_market", inputs=(*_MARKET_CAP, "book_equity"))
def book_to_market(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
    return _over_market_cap(view, entities, "book_equity")


@feature(name="earnings_yield", inputs=(*_MARKET_CAP, "net_income_fy"))
def earnings_yield(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
    return _over_market_cap(view, entities, "net_income_fy")


def _over_market_cap(view: AsOfView, entities: Sequence[str], field: str) -> pl.DataFrame:
    reported = view.latest(entities, [field]).select("entity_id", pl.col("value").alias("part"))
    both = _market_cap(view, entities).join(reported, on="entity_id", how="left")
    ratio = both["part"] / both["value"]
    return one_per_entity(entities, both["entity_id"].to_list(), ratio.fill_null(float("nan")))


def _market_cap(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
    """Shares times price, in the same shares. Null unless it's above zero.

    A share count from before a split and a price from after it don't belong together, so the
    count is multiplied by every split between its date and the newest close.
    """
    panel = recent(view, entities, 0)
    if not panel.entities:
        return one_per_entity(entities, [], [])
    prices = panel.newest.with_columns(pl.Series("close", panel.raw("close")[:, -1]))
    counts = view.latest(entities, ["shares_outstanding"]).select(
        "entity_id", pl.col("value").alias("shares"), pl.col("valid_from").alias("counted")
    )
    known = prices.join(counts, on="entity_id").sort("entity_id")
    ratios = (
        view.actions(entities)
        .filter(pl.col("kind") == "split")
        .join(known, on="entity_id")
        .filter(pl.col("ex_date") > pl.col("counted"), pl.col("ex_date") <= pl.col("newest"))
        .sort("entity_id", "ex_date")
        .group_by("entity_id", maintain_order=True)
        # A ratio that isn't positive is no split, and what the shares became isn't known.
        .agg(
            pl.when((pl.col("value") > 0).all()).then(pl.col("value").product()).alias("ratio"),
        )
        .with_columns(pl.col("ratio").fill_null(float("nan")))
    )
    joined = known.join(ratios, on="entity_id", how="left").sort("entity_id")
    value = pl.col("shares") * pl.col("ratio").fill_null(1.0) * pl.col("close")
    caps = joined.select("entity_id", pl.when(value > 0).then(value).alias("value"))
    return one_per_entity(
        entities, caps["entity_id"].to_list(), caps["value"].fill_null(float("nan"))
    )

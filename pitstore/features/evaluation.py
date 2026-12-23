"""Asks for features by name."""

from collections.abc import Sequence
from datetime import date

import polars as pl

from pitstore.features.histories import HISTORIES, NoHistory
from pitstore.features.panel import FORMULAS, newest_values, recent
from pitstore.interfaces import AsOfView, as_names
from pitstore.registry import REGISTRY, DeclaredView


def evaluate(names: Sequence[str], view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
    """`entity_id` and one column for each feature: one row per different entity, sorted.

    What several features need is read and adjusted once.
    """
    wanted = as_names(entities)
    as_names(names)  # refuses a single string; the columns keep the order asked for
    features = [REGISTRY.get(name) for name in dict.fromkeys(names)]
    formulas = [FORMULAS[one.name] for one in features if one.name in FORMULAS]
    reads = recent(view, wanted, formulas) if formulas else None
    columns = [pl.Series("entity_id", wanted, pl.String())]
    for one in features:
        if reads is not None and one.name in FORMULAS:
            values = newest_values(FORMULAS[one.name], reads, wanted)
        else:
            values = one(view, wanted)
        # Both ways return the wanted entities in the same order.
        columns.append(values["value"].alias(one.name))
    return pl.DataFrame(columns)


def evaluate_history(
    name: str, view: AsOfView, entity: str, start: date, end: date
) -> pl.DataFrame:
    """`entity_id`, `session` and `value` for the sessions from `start` to `end`.

    All of it is seen from the one moment of the view, so an old value may use a price that
    was corrected since. The rows stop at the entity's newest known close.
    """
    if name not in HISTORIES:
        REGISTRY.get(name)  # an unknown name is a different mistake
        raise NoHistory(
            f"{name} depends on when reports were filed, so a series seen from one moment would "
            f"show reports before anyone had them. Ask for {name} once for each moment"
        )
    inputs, function = HISTORIES[name]
    values = function(DeclaredView(view, name, inputs), entity, start, end)
    return values.select(pl.lit(entity, pl.String()).alias("entity_id"), "session", "value")


def history_names() -> list[str]:
    """What `evaluate_history` can answer: the features with a series, and `tr_index`."""
    return sorted(HISTORIES)

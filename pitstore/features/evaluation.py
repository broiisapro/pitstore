"""Asks for features by name."""

from collections.abc import Sequence
from datetime import date

import polars as pl

from pitstore.features.histories import HISTORIES, NoHistory
from pitstore.interfaces import AsOfView
from pitstore.registry import REGISTRY, DeclaredView


def evaluate(names: Sequence[str], view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
    """`entity_id` and one column for each feature: one row per different entity, sorted."""
    _refuse_a_single_string(names, "names")
    _refuse_a_single_string(entities, "entities")
    features = [REGISTRY.get(name) for name in dict.fromkeys(names)]
    wanted = sorted(set(entities))
    columns = [pl.Series("entity_id", wanted, pl.String())]
    # Every feature returns the same entities in the same order; the registry checks it.
    columns += [feature(view, wanted)["value"].alias(feature.name) for feature in features]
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


def _refuse_a_single_string(value: Sequence[str], what: str) -> None:
    if isinstance(value, str):
        raise TypeError(f"{what} must be a list, not the single string {value!r}")

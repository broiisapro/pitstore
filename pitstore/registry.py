"""The `@feature` decorator, which holds a feature to the inputs it declares."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime

import polars as pl

from pitstore.errors import DuplicateFeature, InvalidFeature, UndeclaredInput, UnknownField
from pitstore.interfaces import AsOfView, as_names
from pitstore.model import group_of

FeatureFunction = Callable[[AsOfView, Sequence[str]], pl.DataFrame]

_NAME = re.compile(r"[a-z][a-z0-9_]*")


class DeclaredView:
    """A view that only answers questions about declared fields."""

    def __init__(self, view: AsOfView, feature: str, inputs: Sequence[str]) -> None:
        self._view = view
        self._feature = feature
        self._inputs = frozenset(inputs)

    @property
    def asof(self) -> datetime:
        return self._view.asof

    @property
    def snapshot_id(self) -> str:
        return self._view.snapshot_id

    def latest(
        self, entities: Sequence[str], fields: Sequence[str], *, lookback: int | None = None
    ) -> pl.DataFrame:
        self._require(fields)
        return self._view.latest(entities, fields, lookback=lookback)

    def history(
        self, entities: Sequence[str], fields: Sequence[str], start: date, end: date
    ) -> pl.DataFrame:
        self._require(fields)
        return self._view.history(entities, fields, start, end)

    def actions(self, entities: Sequence[str]) -> pl.DataFrame:
        """Only the declared kinds, so what a feature declares is all that can change it."""
        kinds = sorted(self._inputs & {"split", "dividend"})
        if not kinds:
            raise UndeclaredInput(f"{self._feature} reads actions but declares no split, dividend")
        return self._view.actions(entities).filter(pl.col("kind").is_in(kinds))

    def members(self, universe: str) -> list[str]:
        self._require([universe])
        return self._view.members(universe)

    def _require(self, fields: Sequence[str]) -> None:
        undeclared = sorted(set(fields) - self._inputs)
        if undeclared:
            raise UndeclaredInput(f"{self._feature} reads {', '.join(undeclared)} undeclared")


@dataclass(frozen=True)
class Feature:
    """A named calculation. Call it with a view and entities, like the function it wraps."""

    name: str
    inputs: tuple[str, ...]
    function: FeatureFunction

    def __call__(self, view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
        """`entity_id` and `value`: one row for each different entity, sorted."""
        wanted = as_names(entities)
        result = self.function(DeclaredView(view, self.name, self.inputs), entities)
        if dict(result.schema) != {"entity_id": pl.String(), "value": pl.Float64()}:
            raise InvalidFeature(f"{self.name} returned columns {dict(result.schema)}")
        result = result.sort("entity_id")
        if result["entity_id"].to_list() != wanted:
            raise InvalidFeature(f"{self.name} didn't return one row for each entity")
        if not result["value"].drop_nulls().is_finite().all():
            raise InvalidFeature(f"{self.name} returned NaN or infinity; use null for no value")
        return result


class Registry:
    """Features by name."""

    def __init__(self) -> None:
        self._features: dict[str, Feature] = {}

    def feature(self, *, name: str, inputs: Sequence[str]) -> Callable[[FeatureFunction], Feature]:
        """Register the decorated function. `inputs` are stored fields or universes,
        including those read by other features it calls."""
        if not _NAME.fullmatch(name):
            raise InvalidFeature(f"{name!r} is not a plain lower-case name")
        if not inputs:
            raise InvalidFeature(f"{name} declares no inputs")
        for field in inputs:
            group_of(field)

        def register(function: FeatureFunction) -> Feature:
            if name in self._features:
                raise DuplicateFeature(f"there already is a feature called {name}")
            made = Feature(name, tuple(inputs), function)
            self._features[name] = made
            return made

        return register

    def get(self, name: str) -> Feature:
        try:
            return self._features[name]
        except KeyError:
            raise UnknownField(f"unknown feature {name!r}") from None

    def names(self) -> list[str]:
        return sorted(self._features)


REGISTRY = Registry()
feature = REGISTRY.feature

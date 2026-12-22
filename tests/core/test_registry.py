"""Features are named once and read only what they declare."""

from collections.abc import Sequence
from datetime import UTC, date, datetime

import polars as pl
import pyarrow as pa
import pytest

from pitstore import registry
from pitstore.errors import (
    DuplicateFeature,
    InvalidFeature,
    NotAList,
    UndeclaredInput,
    UnknownField,
)
from pitstore.interfaces import AsOfView
from pitstore.model import SCHEMA
from pitstore.registry import Registry
from pitstore.testing import MemoryView
from tests.core.test_testing import Q1, Q3, at, row

ENTITIES = ["BBB", "AAA"]


@pytest.fixture
def features() -> Registry:
    return Registry()


@pytest.fixture
def view() -> AsOfView:
    rows = [
        row(Q1, at(5, 1), 10.0),
        row(Q1, at(5, 1), 4.0, field="shares_outstanding"),
        row(Q1, at(5, 1), 2.0, field="split"),
        row(Q1, at(5, 1), 0.1, field="dividend"),
        row(Q1, at(1, 1), 1.0, field="synth_all"),
    ]
    return MemoryView(pa.Table.from_pylist(rows, SCHEMA), at(6, 1))


def newest(view: AsOfView, entities: Sequence[str], field: str) -> pl.DataFrame:
    wanted = pl.DataFrame({"entity_id": list(entities)}, schema={"entity_id": pl.String})
    return wanted.join(
        view.latest(entities, [field]).select("entity_id", "value"), on="entity_id", how="left"
    )


def test_a_feature_gives_one_sorted_row_per_entity(features: Registry, view: AsOfView) -> None:
    @features.feature(name="equity", inputs=("book_equity",))
    def equity(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
        return newest(view, entities, "book_equity")

    assert equity(view, ENTITIES).rows() == [("AAA", 10.0), ("BBB", None)]
    assert features.get("equity") is equity
    assert equity.inputs == ("book_equity",)
    assert features.names() == ["equity"]


def test_one_entity_still_needs_a_list(features: Registry, view: AsOfView) -> None:
    @features.feature(name="equity", inputs=("book_equity",))
    def equity(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
        raise AssertionError("not reached")

    with pytest.raises(NotAList):
        equity(view, "AAA")


def test_undeclared_inputs_are_an_error(features: Registry, view: AsOfView) -> None:
    @features.feature(name="sneaky", inputs=("close",))
    def sneaky(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
        return newest(view, entities, "book_equity")

    with pytest.raises(UndeclaredInput, match=r"sneaky.*book_equity"):
        sneaky(view, ENTITIES)


def test_every_way_to_read_is_guarded(features: Registry, view: AsOfView) -> None:
    guarded = registry.DeclaredView(view, "test", ("close", "split"))
    assert guarded.asof == datetime(2018, 6, 1, tzinfo=UTC)
    assert guarded.snapshot_id == view.snapshot_id
    guarded.history(ENTITIES, ["close"], Q1, Q3)
    with pytest.raises(UndeclaredInput):
        guarded.history(ENTITIES, ["close", "volume"], date(2018, 1, 1), Q3)
    with pytest.raises(UndeclaredInput):
        guarded.members("synth_all")
    # Only the declared kind of action comes through.
    assert guarded.actions(ENTITIES)["kind"].to_list() == ["split"]
    with pytest.raises(UndeclaredInput):
        registry.DeclaredView(view, "test", ("close",)).actions(ENTITIES)
    assert registry.DeclaredView(view, "test", ("synth_all",)).members("synth_all") == ["AAA"]


def test_a_feature_must_declare_what_the_features_it_uses_read(
    features: Registry, view: AsOfView
) -> None:
    @features.feature(name="equity", inputs=("book_equity",))
    def equity(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
        return newest(view, entities, "book_equity")

    @features.feature(name="per_share", inputs=("shares_outstanding",))
    def per_share(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
        return equity(view, entities)

    with pytest.raises(UndeclaredInput, match="book_equity"):
        per_share(view, ENTITIES)


def test_names_are_unique_and_plain(features: Registry) -> None:
    def nothing(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
        raise NotImplementedError

    features.feature(name="one", inputs=("close",))(nothing)
    with pytest.raises(DuplicateFeature, match="one"):
        features.feature(name="one", inputs=("volume",))(nothing)
    with pytest.raises(UnknownField, match="clsoe"):
        features.feature(name="two", inputs=("clsoe",))
    with pytest.raises(InvalidFeature):
        features.feature(name="Two!", inputs=("close",))
    with pytest.raises(InvalidFeature):
        features.feature(name="two", inputs=())
    with pytest.raises(UnknownField, match="two"):
        features.get("two")


@pytest.mark.parametrize(
    "result",
    [
        pl.DataFrame({"entity_id": ["AAA"], "value": [1.0]}),
        pl.DataFrame({"entity_id": ["AAA", "AAA", "BBB"], "value": [1.0, 2.0, 3.0]}),
        pl.DataFrame({"entity_id": ["AAA", "CCC"], "value": [1.0, 2.0]}),
        pl.DataFrame({"entity_id": ["AAA", "BBB"], "value": [1, 2]}),
        pl.DataFrame({"entity_id": ["AAA", "BBB"], "other": [1.0, 2.0]}),
        pl.DataFrame({"entity_id": ["AAA", "BBB"], "value": [1.0, float("nan")]}),
    ],
    ids=["missing", "twice", "stranger", "whole numbers", "wrong column", "not a number"],
)
def test_a_wrong_result_is_refused(
    features: Registry, view: AsOfView, result: pl.DataFrame
) -> None:
    @features.feature(name="wrong", inputs=("close",))
    def wrong(view: AsOfView, entities: Sequence[str]) -> pl.DataFrame:
        return result

    with pytest.raises(InvalidFeature, match="wrong"):
        wrong(view, ENTITIES)


def test_the_shared_registry_has_the_decorator() -> None:
    assert registry.feature.__self__ is registry.REGISTRY  # type: ignore[attr-defined]

"""What becomes known after the question never changes the answer."""

from datetime import timedelta
from typing import TYPE_CHECKING

from hypothesis import given, settings
from hypothesis import strategies as st

from pitstore.features import evaluate, evaluate_history, history_names
from pitstore.registry import REGISTRY
from pitstore.testing import MemoryView
from tests.test_features import evening, row, view
from tests.test_features_random import DAYS, markets

if TYPE_CHECKING:
    from hypothesis.strategies import DrawFn

FIELDS = [
    "close", "volume", "split", "dividend", "shares_outstanding", "book_equity",
    "net_income_fy", "fx_usdcad",
]  # fmt: skip


@st.composite
def two_worlds(draw: "DrawFn") -> tuple[MemoryView, MemoryView]:
    """One moment seen twice: as it was, and with rows that became known later."""
    rows, asked = draw(markets())
    asof = evening(DAYS[asked])
    known = [one for one in rows if one["known_at"] <= asof]
    later = draw(
        st.dictionaries(
            st.tuples(st.sampled_from(FIELDS), st.sampled_from(DAYS[-70:])),
            st.tuples(st.one_of(st.none(), st.integers(1, 500)), st.integers(1, 10**7)),
            min_size=1,
            max_size=12,
        )
    )
    future = []
    for (field, day), (amount, seconds) in later.items():
        # Known later than the question, but never before the day it's about.
        known_at = max(evening(day), asof) + timedelta(seconds=seconds)
        entity = "USDCAD" if field == "fx_usdcad" else "AAA"
        if field == "net_income_fy":  # the year that ended on this day
            start = day - timedelta(days=365)
            future.append(row(field, amount, start, known_at, entity, valid_to=day))
        else:
            future.append(row(field, amount, day, known_at, entity))
    return view(asof, *known), view(asof, *known, *future)


@settings(max_examples=60, deadline=None)
@given(two_worlds())
def test_rows_known_after_asof_never_change_a_result(worlds: tuple[MemoryView, MemoryView]) -> None:
    names = REGISTRY.names()
    without, seen = worlds
    assert evaluate(names, without, ["AAA"]).equals(evaluate(names, seen, ["AAA"]))


@settings(max_examples=60, deadline=None)
@given(two_worlds())
def test_rows_known_after_asof_never_change_a_series(worlds: tuple[MemoryView, MemoryView]) -> None:
    without, seen = worlds
    span = ("AAA", DAYS[-30], DAYS[-1])
    for name in history_names():
        old = evaluate_history(name, without, *span)
        assert old.equals(evaluate_history(name, seen, *span)), name

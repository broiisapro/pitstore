"""What becomes known after the question never changes the answer."""

from datetime import timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from pitstore.features import evaluate, evaluate_history, history_names
from pitstore.registry import REGISTRY
from tests.test_features import evening, row, view
from tests.test_features_random import DAYS, Rows, markets


@settings(max_examples=60, deadline=None)
@given(markets(), st.data())
def test_rows_known_after_asof_never_change_a_result(
    market: tuple[Rows, int], data: st.DataObject
) -> None:
    rows, asked = market
    asof = evening(DAYS[asked])
    known = [one for one in rows if one["known_at"] <= asof]
    fields = ["close", "volume", "split", "dividend", "shares_outstanding", "book_equity"]
    later = data.draw(
        st.dictionaries(
            st.tuples(
                st.sampled_from([*fields, "net_income_fy", "fx_usdcad"]),
                st.sampled_from(DAYS[-70:]),
            ),
            st.tuples(st.one_of(st.none(), st.integers(1, 500)), st.integers(1, 10**7)),
            min_size=1,
            max_size=12,
        )
    )
    future = [
        row(
            field,
            amount,
            day,
            # Known later than the question, but never before the day it's about.
            max(evening(day), asof) + timedelta(seconds=seconds),
            "USDCAD" if field == "fx_usdcad" else "AAA",
        )
        for (field, day), (amount, seconds) in later.items()
    ]
    names = REGISTRY.names()
    without, seen = view(asof, *known), view(asof, *known, *future)
    assert evaluate(names, without, ["AAA"]).equals(evaluate(names, seen, ["AAA"]))
    span = ("AAA", DAYS[-30], DAYS[-1])
    for name in history_names():
        old = evaluate_history(name, without, *span)
        assert old.equals(evaluate_history(name, seen, *span)), name

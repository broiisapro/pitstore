"""Stored features: found when nothing changed, and never when something did."""

import pkgutil
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import polars as pl
import pyarrow.compute as pc
import pytest

import pitstore
from pitstore.errors import NaiveTime, NotAList, UnknownField
from pitstore.features import code, evaluate, materialize, panel
from pitstore.features.materialize import Report, Stored, evaluate_stored
from pitstore.features.materialize import materialize as store_features
from pitstore.model import SOURCE_SCHEMA
from pitstore.query import SnapshotView, view
from pitstore.registry import REGISTRY, Feature
from pitstore.storage import Store, open_storage
from pitstore.store import cross_section
from pitstore.synthetic import generate

NAMES = REGISTRY.names()
ASOF, LATER = datetime(2018, 6, 29, 22, tzinfo=UTC), datetime(2019, 1, 7, 22, tzinfo=UTC)
ROWS = generate(7, 12, 3)
ENTITIES = [f"SYN{number:06d}" for number in range(1, 13)]


@pytest.fixture
def store(tmp_path: Path) -> Store:
    """All but the last day, so that a test can add that later."""
    made = open_storage(str(tmp_path))
    made.append("synthetic", ROWS.filter(pc.less(ROWS["valid_from"], date(2019, 12, 31))))
    made.build()
    return made


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The features that were calculated, in order."""
    seen: list[str] = []

    def counting(names: Sequence[str], view: Any, entities: Sequence[str]) -> pl.DataFrame:
        seen.extend(names)
        return evaluate(names, view, entities)

    monkeypatch.setattr(materialize, "evaluate", counting)
    return seen


def edited(module: str, old: str, new: str) -> code.Sources:
    """The code as it would be after an edit to one module."""
    real = code.Sources()
    text = real.read(module)
    assert text is not None
    assert old in text
    return code.Sources(lambda name: text.replace(old, new) if name == module else real.read(name))


def look(store: Store, asof: datetime = ASOF) -> SnapshotView:
    return SnapshotView(store, store.resolve(None), asof)


def bits(frame: pl.DataFrame) -> list[tuple[str | None, ...]]:
    """Every value written so that two are only the same if all their bits are."""
    return [
        tuple(one.hex() if isinstance(one, float) else one for one in row)
        for row in frame.iter_rows()
    ]


def test_stored_and_fresh_are_the_same_bytes(store: Store, calls: list[str]) -> None:
    moments = [ASOF, LATER, datetime(2017, 1, 3, 12, tzinfo=UTC), datetime(2016, 1, 1, tzinfo=UTC)]
    store_features(store, NAMES, moments)
    calls.clear()
    for asof in moments:
        view = look(store, asof)
        for entities in (ENTITIES, ENTITIES[3:5], ["SYN000009"], []):
            stored = evaluate_stored(store, NAMES, view, entities)
            fresh = evaluate(NAMES, view, entities)
            assert stored.schema == fresh.schema
            assert bits(stored) == bits(fresh)
    assert calls == []
    assert evaluate(NAMES, look(store), ENTITIES).null_count().row(0) == (0,) * (len(NAMES) + 1)


def test_nothing_changed_so_nothing_is_calculated(store: Store, calls: list[str]) -> None:
    first = store_features(store, ["ret_21d", "mkt_cap"], [LATER, ASOF])
    every = tuple(Stored(name, asof) for asof in (ASOF, LATER) for name in ("ret_21d", "mkt_cap"))
    assert first == Report(store.resolve(None), every, ())
    calls.clear()
    # The same moments, one of them written in another time zone and one of them twice.
    again = store_features(
        store, ["ret_21d", "mkt_cap"], ["2018-06-29T18:00:00-04:00", ASOF, LATER]
    )
    assert again == Report(store.resolve(None), (), every)
    assert str(again).endswith("calculated 0, already there 4")
    assert calls == []


def test_only_what_is_missing_is_calculated(store: Store, calls: list[str]) -> None:
    store_features(store, ["ret_21d"], [ASOF])
    calls.clear()
    report = store_features(store, ["ret_21d", "vol_63d"], [ASOF])
    assert calls == ["vol_63d"]
    assert report.calculated == (Stored("vol_63d", ASOF),)
    calls.clear()
    wanted = ["mkt_cap", "vol_63d", "ret_21d"]
    answer = evaluate_stored(store, wanted, look(store), ENTITIES)
    assert calls == ["mkt_cap"]
    assert answer.columns == ["entity_id", *wanted]
    assert bits(answer) == bits(evaluate(wanted, look(store), ENTITIES))


def test_changed_code_is_calculated_again(
    store: Store, calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store_features(store, NAMES, [ASOF])
    real = code.Sources()
    changed = edited("pitstore.features.fundamentals", "caps > 0", "caps > 1")
    monkeypatch.setattr(code, "_LOADED", changed)
    calls.clear()
    report = store_features(store, NAMES, [ASOF])
    valued = ["book_to_market", "earnings_yield", "mkt_cap"]
    assert sorted(calls) == valued
    assert sorted(one.feature for one in report.calculated) == valued
    # Going back finds the values from before.
    monkeypatch.setattr(code, "_LOADED", real)
    calls.clear()
    assert store_features(store, NAMES, [ASOF]).calculated == ()
    assert calls == []


def test_a_changed_query_is_calculated_again(
    store: Store, calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The oldest row in place of the newest, in the source and in the query that runs."""
    store_features(store, NAMES, [ASOF])
    old = evaluate_stored(store, ["mkt_cap"], look(store), ENTITIES)
    newest, oldest = "ORDER BY valid_from DESC, known_at", "ORDER BY valid_from ASC, known_at"
    assert newest in view.NEWEST_PER_FIELD
    monkeypatch.setattr(view, "_LATEST", view._LATEST.replace(newest, oldest))
    monkeypatch.setattr(code, "_LOADED", edited("pitstore.query.view", newest, oldest))
    calls.clear()
    new = evaluate_stored(store, ["mkt_cap"], look(store), ENTITIES)
    assert calls == ["mkt_cap"]
    assert bits(new) == bits(evaluate(["mkt_cap"], look(store), ENTITIES))
    assert bits(new) != bits(old)
    assert len(store_features(store, NAMES, [ASOF]).calculated) == len(NAMES)


@pytest.mark.parametrize(
    ("module", "old", "new"),
    [
        ("pitstore.query.view", "RECENT_DAYS = 370", "RECENT_DAYS = 3"),
        ("pitstore.query", "import Datasets, SnapshotView", "import SnapshotView, Datasets"),
        ("pitstore.registry", 'result.sort("entity_id")', "result"),
        ("pitstore.policies", '"America/New_York"', '"America/Toronto"'),
        ("pitstore.model", '"net_income_fy", "net_income_q"', '"net_income_fy"'),
        ("pitstore.interfaces", "sorted(", "list("),
        ("pitstore.storage.store", 'startswith("data/")', 'startswith("data")'),
        ("pitstore.features.materialize", "pc.unique(", "pc.drop_null("),
    ],
)
def test_code_between_the_store_and_a_feature_is_in_every_key(
    module: str, old: str, new: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = {name: materialize.derived_key(name, "a" * 64, ASOF) for name in NAMES}
    monkeypatch.setattr(code, "_LOADED", edited(module, old, new))
    after = {name: materialize.derived_key(name, "a" * 64, ASOF) for name in NAMES}
    assert all(before[name] != after[name] for name in NAMES)


def test_comments_and_other_code_are_in_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    before = materialize.derived_key("ret_1d", "a" * 64, ASOF)
    for module, old, new in [
        ("pitstore.query.view", '"""One snapshot as', '"""A snapshot as'),
        ("pitstore.query.view", '"""The one row that', '"""The row that'),
        ("pitstore.query.view", "# A cursor has", "# Each cursor has"),
        ("pitstore.query.lineage", "_PER_DAY = ", "_PER_DAY = _OTHER = "),
        ("pitstore.cli", '"tickers", "start"', '"start", "tickers"'),
    ]:
        monkeypatch.setattr(code, "_LOADED", edited(module, old, new))
        assert materialize.derived_key("ret_1d", "a" * 64, ASOF) == before


def test_no_module_that_features_use_is_left_out() -> None:
    """Whatever features import from pitstore is in the key, by one of its two parts."""
    sources = code.Sources()
    reading = set(code.reading_code(sources))
    modules = {one.name for one in pkgutil.walk_packages(pitstore.__path__, "pitstore.")}
    by_feature = {one for one in modules if code._covered(one)}
    assert {"pitstore.calendars", "pitstore.features.prices"} <= by_feature
    used = {used for one in by_feature for used in code.imported_modules(one, sources)}
    assert used
    assert used <= by_feature | reading


def test_a_new_file_next_to_the_query_is_found() -> None:
    real = code.Sources()
    extra = {
        "pitstore.query.sql": "from pitstore.query import more",
        "pitstore.query.more": "A = 1",
    }

    def read(module: str) -> str | None:
        text = extra.get(module) or real.read(module)
        if module == "pitstore.query.view":
            assert text is not None
            # Inside a function, and under a name that's already taken in the module.
            text += "\n\ndef late():\n    from pitstore.query.sql import A as pl\n    return pl\n"
        return text

    found = code.reading_code(code.Sources(read))
    assert set(extra) <= set(found)
    assert set(found) - set(extra) == set(code.reading_code(real))


def test_changed_input_is_calculated_again(store: Store, calls: list[str]) -> None:
    before = store.resolve(None)
    store_features(store, ["close_adj", "fx_usdcad"], [ASOF])
    old = evaluate_stored(store, ["close_adj"], look(store), ENTITIES)
    # A correction that was known by then, but reached the store later.
    is_it = pc.and_(
        pc.equal(ROWS["valid_from"], date(2018, 6, 29)),
        pc.and_(pc.equal(ROWS["entity_id"], "SYN000001"), pc.equal(ROWS["field"], "close")),
    )
    [row] = ROWS.filter(is_it).to_pylist()
    row |= {"value": 1234.5, "known_at": ASOF}
    store.append("synthetic", SOURCE_SCHEMA.empty_table().from_pylist([row], SOURCE_SCHEMA))
    store.build()
    calls.clear()
    new = evaluate_stored(store, ["close_adj"], look(store), ENTITIES)
    assert calls == ["close_adj"]
    assert new["close_adj"][0] == 1234.5
    report = store_features(store, ["close_adj", "fx_usdcad"], [ASOF])
    assert len(report.calculated) == 2
    # The old snapshot still has its own values.
    calls.clear()
    view = SnapshotView(store, before, ASOF)
    assert bits(evaluate_stored(store, ["close_adj"], view, ENTITIES)) == bits(old)
    assert store_features(store, ["close_adj"], [ASOF], snapshot=before[:8]).calculated == ()
    assert calls == []


@pytest.mark.parametrize("part", sorted(materialize._MADE_WITH))
def test_another_version_is_calculated_again(
    part: str, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_features(store, ["ret_1d"], [ASOF])
    monkeypatch.setitem(materialize._MADE_WITH, part, "another")
    assert len(store_features(store, ["ret_1d"], [ASOF]).calculated) == 1


def test_the_versions_of_every_library_that_calculates_are_in_the_key() -> None:
    libraries = {"duckdb", "exchange_calendars", "numpy", "pitstore", "polars", "pyarrow"}
    assert set(materialize._MADE_WITH) == libraries | {"machine"}


def test_another_moment_is_another_value(store: Store, calls: list[str]) -> None:
    store_features(store, ["close_adj"], [ASOF])
    calls.clear()
    evaluate_stored(store, ["close_adj"], look(store, ASOF.replace(microsecond=1)), ENTITIES)
    assert calls == ["close_adj"]


def test_a_view_that_hides_something_never_gets_stored_values(store: Store) -> None:
    """`lookback` keeps the snapshot and the moment and changes the answer."""
    asof = datetime(2020, 3, 2, 22, tzinfo=UTC)  # two months after the last price
    store_features(store, ["close_adj"], [asof])
    seen: list[Any] = []

    def spy(names: Sequence[str], view: Any, entities: Sequence[str]) -> pl.DataFrame:
        seen.append(view)
        return evaluate_stored(store, names, view, entities)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("pitstore.store.evaluate", spy)
        plain = cross_section(look(store, asof), ["close_adj"], entities=ENTITIES)
        recent = cross_section(look(store, asof), ["close_adj"], entities=ENTITIES, lookback=30)
    assert len(seen) == 2
    assert plain["close_adj"].null_count() == 0
    assert recent["close_adj"].null_count() == len(ENTITIES)


def test_an_entity_the_snapshot_has_never_heard_of(store: Store) -> None:
    store_features(store, NAMES, [ASOF])
    entities = ["AAA", "SYN000003", "ZZZ"]
    answer = evaluate_stored(store, NAMES, look(store), entities)
    assert bits(answer) == bits(evaluate(NAMES, look(store), entities))
    assert answer["fx_usdcad"].null_count() == 0
    assert answer["close_adj"].is_null().to_list() == [True, False, True]


def test_every_entity_is_stored(store: Store) -> None:
    store_features(store, ["close_adj"], [ASOF])
    key = materialize.derived_key("close_adj", store.resolve(None), ASOF)
    table = store.get_derived("close_adj", key)
    assert table is not None
    assert table["entity_id"].to_pylist() == sorted(set(ROWS["entity_id"].to_pylist()))


def test_stopping_halfway_keeps_what_was_done(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stops(names: Sequence[str], view: Any, entities: Sequence[str]) -> pl.DataFrame:
        if view.asof == LATER:
            raise KeyboardInterrupt
        return evaluate(names, view, entities)

    with monkeypatch.context() as patch:
        patch.setattr(materialize, "evaluate", stops)
        with pytest.raises(KeyboardInterrupt):
            store_features(store, ["ret_1d"], [LATER, ASOF])
    report = store_features(store, ["ret_1d"], [LATER, ASOF])
    assert report.already_there == (Stored("ret_1d", ASOF),)
    assert report.calculated == (Stored("ret_1d", LATER),)


def test_mistakes_are_refused_before_anything_is_written(store: Store, tmp_path: Path) -> None:
    view = look(store)
    with pytest.raises(UnknownField, match="ret_21"):
        store_features(store, ["ret_1d", "ret_21"], [ASOF])
    with pytest.raises(UnknownField):
        evaluate_stored(store, ["tr_index"], view, ENTITIES)
    with pytest.raises(NotAList):
        store_features(store, "ret_1d", [ASOF])
    with pytest.raises(NotAList, match="2018-06-29"):
        store_features(store, ["ret_1d"], "2018-06-29T22:00:00Z")
    with pytest.raises(NotAList):
        evaluate_stored(store, "ret_1d", view, ENTITIES)
    with pytest.raises(NaiveTime):
        store_features(store, ["ret_1d"], [ASOF, "2018-06-29T22:00:00"])
    assert not (tmp_path / "derived").exists()


def test_a_key_holds_all_of_it() -> None:
    made = {
        materialize.derived_key(name, snapshot, asof)
        for name in NAMES
        for snapshot in ("a" * 64, "b" * 64)
        for asof in (ASOF, LATER)
    }
    assert len(made) == 4 * len(NAMES)
    assert all(re.fullmatch(r"[0-9a-f]{64}", key) for key in made)


def test_a_feature_without_a_formula_can_be_stored(store: Store) -> None:
    assert isinstance(REGISTRY.get("fx_usdcad"), Feature)
    assert "fx_usdcad" not in panel.FORMULAS
    assert len(store_features(store, ["fx_usdcad"], [ASOF]).calculated) == 1
